"""A narrow Pydantic AI model boundary around one authenticated SDK stage.

The SDK session owns authentication, model selection, history, and its tool loop.
Pydantic AI validates only the completed stage result and may request one JSON
repair. This adapter is intentionally not a raw, general-purpose model provider.
"""

from __future__ import annotations

import asyncio
import json
import math
import re
import time
from collections.abc import Callable
from typing import Any

from pydantic_ai.messages import (
    ModelMessage,
    ModelRequest,
    ModelResponse,
    RetryFeedbackPart,
    TextPart,
    UserPromptPart,
)
from pydantic_ai.models import Model, ModelRequestParameters
from pydantic_ai.profiles import ModelProfile
from pydantic_ai.settings import ModelSettings
from pydantic_ai.usage import RequestUsage


MAX_RESPONSE_CHARS = 200000
Guard = Callable[[], None]


def _bounded_content(response: Any, provider_label: str = "Copilot") -> str:
    content = getattr(getattr(response, "data", None), "content", None)
    if not isinstance(content, str):
        raise ValueError(f"{provider_label} did not return text for the typed stage result.")
    if len(content) > MAX_RESPONSE_CHARS:
        raise ValueError(f"{provider_label}'s stage result exceeds the 200,000-character limit.")
    text = content.strip()
    # Only unwrap a complete, explicitly JSON or unlabelled Markdown code block.
    # Preserve surrounding prose or unknown language fences. Pydantic AI owns
    # the subsequent native-output parsing and validation of the entire result.
    fenced = re.fullmatch(r"```(?:json)?[ \t]*\r?\n(.*?)\r?\n?```", text, re.DOTALL | re.IGNORECASE)
    return fenced.group(1).strip() if fenced else text


class SessionStageModel(Model):
    """Adapt one live SDK session to ``Agent(..., NativeOutput(Result))``.

    Create a fresh instance for every analyze/develop/review stage. ``deadline``
    is an absolute ``time.monotonic()`` deadline shared by initial output and its
    one allowed repair. Guards are synchronous; SDK lifecycle and abort belong
    to the caller. Model configuration and instructions belong to that caller's
    SDK session, so this adapter rejects additional Pydantic tools/settings or
    instructions rather than silently ignoring them.
    """

    # We render framework feedback explicitly into the existing SDK session.
    # Keeping the typed part avoids confusing a repair with another human prompt.
    _renders_retry_feedback = True
    _announces_system_voice = False

    def __init__(
        self,
        session: Any,
        *,
        deadline: float,
        model_name: str | None = None,
        provider_name: str = "sdk-stage",
        provider_label: str = "Model",
        before_request: Guard | None = None,
        before_repair: Guard | None = None,
        after_request: Guard | None = None,
        on_output: Callable[[Any], None] | None = None,
    ) -> None:
        self._provider_label = provider_label
        self._provider_name = provider_name
        if isinstance(deadline, bool) or not isinstance(deadline, (int, float)) or not math.isfinite(deadline):
            raise ValueError(f"The {self._provider_label} stage needs a finite monotonic deadline.")
        if not callable(getattr(session, "send_and_wait", None)):
            raise TypeError(f"The {self._provider_label} stage needs a live SDK session.")
        super().__init__(profile=ModelProfile(supports_json_schema_output=True, supports_tools=False))
        self._session = session
        self._deadline = float(deadline)
        self._model_name = model_name or f"{provider_name}-account-default"
        self._before_request = before_request
        self._before_repair = before_repair
        self._after_request = after_request
        self._on_output = on_output
        self._busy = False
        self._failed = False
        self._request_count = 0
        self._run_id: str | None = None
        self._initial_prompt: str | None = None
        self._last_content: str | None = None
        self._schema_identity: str | None = None

    @property
    def model_name(self) -> str:
        return self._model_name

    @property
    def system(self) -> str:
        return self._provider_name

    @property
    def request_count(self) -> int:
        """SDK stage sends, not the number of internal model inference calls."""
        return self._request_count

    def _prompt(self, messages: list[ModelMessage]) -> tuple[str, bool]:
        if self._request_count >= 2:
            raise ValueError(f"A {self._provider_label} stage permits only one structured-output repair.")
        if not messages or any(getattr(message, "instructions", None) for message in messages):
            raise ValueError("Pydantic instructions/history are not supported by this stage adapter.")
        first = messages[0]
        if not isinstance(first, ModelRequest) or len(first.parts) != 1:
            raise ValueError(f"The {self._provider_label} stage requires one initial text prompt.")
        user = first.parts[0]
        if not isinstance(user, UserPromptPart) or not isinstance(user.content, str) or not user.content.strip():
            raise ValueError(f"The {self._provider_label} stage requires one initial text prompt.")
        if not isinstance(first.run_id, str) or not first.run_id:
            raise ValueError(f"A Pydantic agent run ID is required for the {self._provider_label} stage.")

        if self._request_count == 0:
            if len(messages) != 1:
                raise ValueError(f"A new {self._provider_label} stage cannot accept previous conversation history.")
            self._run_id = first.run_id
            self._initial_prompt = user.content
            return user.content, False

        if len(messages) != 3 or user.content != self._initial_prompt:
            raise ValueError(f"Reuse is limited to output repair in the original {self._provider_label} stage.")
        if any(message.run_id != self._run_id for message in messages):
            raise ValueError(f"A {self._provider_label} stage cannot be reused across Pydantic agent runs.")
        response, latest = messages[1:]
        if (not isinstance(response, ModelResponse) or len(response.parts) != 1
                or not isinstance(response.parts[0], TextPart)
                or response.parts[0].content != self._last_content):
            raise ValueError(f"The repair history does not match this {self._provider_label} stage's response.")
        if (not isinstance(latest, ModelRequest) or len(latest.parts) != 1
                or not isinstance(latest.parts[0], RetryFeedbackPart)):
            raise ValueError(f"The next {self._provider_label} stage request must be structured-output feedback.")
        feedback = latest.parts[0]
        if feedback.retry.cause not in {"validation_error", "model_retry", "no_output"}:
            raise ValueError("Unsupported structured-output repair feedback.")
        return (
            "The application could not validate your completed stage result. "
            "Return only a corrected JSON object matching the supplied schema. "
            "Do not repeat file operations or implementation work. Correct only the result.\n\n"
            + feedback.model_response(),
            True,
        )

    async def request(
        self,
        messages: list[ModelMessage],
        model_settings: ModelSettings | None,
        model_request_parameters: ModelRequestParameters,
    ) -> ModelResponse:
        if self._busy:
            raise ValueError(f"A {self._provider_label} stage cannot handle concurrent model requests.")
        if self._failed:
            raise ValueError(f"Create a fresh {self._provider_label} stage after a failed or cancelled request.")
        self._busy = True
        try:
            if model_settings:
                raise ValueError("Configure model settings on the SDK session, not the Pydantic stage adapter.")
            if (model_request_parameters.function_tools or model_request_parameters.native_tools
                    or model_request_parameters.output_tools):
                raise ValueError(f"Pydantic tools are disabled; the {self._provider_label} SDK owns this stage's tools.")
            if model_request_parameters.instruction_parts:
                raise ValueError("Configure instructions on the SDK session, not the Pydantic stage adapter.")
            settings, params = self.prepare_request(model_settings, model_request_parameters)
            if settings or params.instruction_parts:
                raise ValueError("Additional model settings or instructions are unsupported by this stage adapter.")
            if params.output_mode != "native" or params.output_object is None or params.allow_image_output:
                raise ValueError(f"The {self._provider_label} stage requires NativeOutput with one structured result schema.")
            schema = params.output_object.json_schema
            identity = json.dumps(schema, sort_keys=True, separators=(",", ":"))
            if self._schema_identity is not None and identity != self._schema_identity:
                raise ValueError(f"A {self._provider_label} stage cannot change its result schema during repair.")
            prompt, repair = self._prompt(messages)
            if self._deadline <= time.monotonic():
                raise TimeoutError(f"The {self._provider_label} stage deadline has expired.")
            if self._before_request:
                self._before_request()
            if repair and self._before_repair:
                self._before_repair()
            remaining = self._deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError(f"The {self._provider_label} stage deadline has expired.")
            self._schema_identity = identity
            self._request_count += 1
            response = await asyncio.wait_for(
                self._session.send_and_wait(prompt, response_schema=schema, timeout=remaining),
                timeout=remaining,
            )
            if self._on_output:
                self._on_output(getattr(getattr(response, "data", None), "content", None))
            if self._after_request:
                self._after_request()
            content = _bounded_content(response, self._provider_label)
            self._last_content = content
            return ModelResponse(
                parts=[TextPart(content)],
                usage=RequestUsage(unmeasured_requests=1),
                model_name=self.model_name,
                provider_name=self.system,
            )
        except BaseException:
            self._failed = True
            raise
        finally:
            self._busy = False


class CopilotStageModel(SessionStageModel):
    """The established Copilot adapter with its existing constructor contract."""

    def __init__(
        self, session: Any, *, deadline: float,
        model_name: str | None = "copilot-account-default",
        before_request: Guard | None = None,
        before_repair: Guard | None = None,
        after_request: Guard | None = None,
        on_output: Callable[[Any], None] | None = None,
    ) -> None:
        super().__init__(
            session, deadline=deadline,
            model_name=model_name or "copilot-account-default",
            provider_name="github-copilot-sdk", provider_label="Copilot",
            before_request=before_request, before_repair=before_repair,
            after_request=after_request, on_output=on_output,
        )
