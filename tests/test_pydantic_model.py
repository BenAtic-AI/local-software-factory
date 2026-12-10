"""Real Pydantic AI execution around an isolated fake Copilot SDK session."""

from __future__ import annotations

import asyncio
import json
import os
import time
import unittest
from types import SimpleNamespace

from pydantic import BaseModel, ConfigDict
from pydantic_ai import Agent, NativeOutput
from pydantic_ai.exceptions import UnexpectedModelBehavior, UserError
from pydantic_ai.messages import ModelRequest, ModelResponse, RetryFeedbackPart, RetryInfo, TextPart, UserPromptPart
from pydantic_ai.models import ModelRequestParameters
from pydantic_ai.output import OutputObjectDefinition

from local_factory.pydantic_model import CopilotStageModel, MAX_RESPONSE_CHARS, _bounded_content
from local_factory.contracts import ReviewResult


os.environ.setdefault("PYDANTIC_AI_NO_BANNER", "1")


class Result(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    summary: str
    passed: bool


VALID = {"summary": "The actual checks passed.", "passed": True}


class Session:
    def __init__(self, *results, on_send=None):
        self.results = list(results)
        self.calls = []
        self.on_send = on_send

    async def send_and_wait(self, prompt, *, response_schema, timeout):
        self.calls.append({"prompt": prompt, "schema": response_schema, "timeout": timeout})
        if self.on_send:
            await self.on_send(len(self.calls))
        result = self.results.pop(0)
        if isinstance(result, BaseException):
            raise result
        return SimpleNamespace(data=SimpleNamespace(content=json.dumps(result) if isinstance(result, dict) else result))


def native_parameters():
    return ModelRequestParameters(
        output_mode="native", output_object=OutputObjectDefinition(json_schema=Result.model_json_schema())
    )


class PydanticStageTests(unittest.IsolatedAsyncioTestCase):
    def model(self, session, **kwargs):
        return CopilotStageModel(session, deadline=time.monotonic() + 10, **kwargs)

    async def run_agent(self, model, prompt="Implement the unique initial requirement.", **kwargs):
        return await Agent(model, output_type=NativeOutput(Result), retries=1, **kwargs).run(prompt)

    async def test_real_agent_validates_native_schema_and_reports_unmeasured_usage(self):
        session = Session(VALID)
        model = self.model(session, model_name="company-selected-model")
        result = await self.run_agent(model)
        self.assertEqual(result.output, Result(**VALID))
        self.assertEqual(session.calls[0]["schema"]["required"], ["summary", "passed"])
        self.assertFalse(session.calls[0]["schema"]["additionalProperties"])
        self.assertEqual(model.model_name, "company-selected-model")
        self.assertEqual(result.usage.unmeasured_requests, 1)
        self.assertEqual(result.usage.input_tokens, 0)
        self.assertEqual(result.usage.output_tokens, 0)
        self.assertEqual(model.request_count, 1)

    async def test_copilot_review_keeps_legacy_defaults_and_non_strict_wire_schema(self):
        session = Session({"summary": "Reviewed.", "passed": True, "findings": []})
        result = await Agent(self.model(session), output_type=NativeOutput(ReviewResult)).run("Review.")
        self.assertEqual([], result.output.acceptance)
        schema = session.calls[0]["schema"]
        self.assertNotIn("acceptance", schema["required"])
        assessment = schema["$defs"]["AcceptanceAssessment"]
        for name in ("references", "gaps", "manual_verification"):
            self.assertNotIn(name, assessment["required"])

    async def test_invalid_output_repairs_once_without_replaying_prompt_or_files(self):
        events = []
        writes_allowed = [True]

        async def on_send(number):
            events.append(f"send-{number}")
            if number == 2:
                self.assertFalse(writes_allowed[0])

        def freeze():
            writes_allowed[0] = False
            events.append("freeze")

        session = Session("not JSON", VALID, on_send=on_send)
        model = self.model(session, before_request=lambda: events.append("before"),
                           before_repair=freeze, after_request=lambda: events.append("after"))
        result = await self.run_agent(model)
        self.assertTrue(result.output.passed)
        self.assertEqual(events, ["before", "send-1", "after", "before", "freeze", "send-2", "after"])
        repair = session.calls[1]["prompt"]
        self.assertIn("validation", repair)
        self.assertNotIn("unique initial requirement", repair)
        self.assertIn("Do not repeat file operations", repair)
        self.assertLess(session.calls[1]["timeout"], session.calls[0]["timeout"])
        self.assertEqual(result.usage.unmeasured_requests, 2)

    async def test_typed_validation_rejects_string_boolean_and_extra_fields(self):
        for invalid in ({"summary": "bad", "passed": "true"}, {**VALID, "approval": True}):
            with self.subTest(invalid=invalid):
                session = Session(invalid, VALID)
                result = await self.run_agent(self.model(session))
                self.assertTrue(result.output.passed)
                self.assertEqual(len(session.calls), 2)

    async def test_two_invalid_outputs_exhaust_real_agent_repair_budget(self):
        session = Session("bad", "still bad", VALID)
        with self.assertRaises(UnexpectedModelBehavior):
            await self.run_agent(self.model(session))
        self.assertEqual(len(session.calls), 2)

    async def test_internal_cap_stops_an_accidentally_larger_agent_retry_budget(self):
        session = Session("bad", "still bad", VALID)
        model = self.model(session)
        with self.assertRaisesRegex(ValueError, "only one structured-output repair"):
            await Agent(model, output_type=NativeOutput(Result), retries=4).run("A bounded task")
        self.assertEqual(len(session.calls), 2)

    async def test_only_complete_json_fences_are_unwrapped(self):
        session = Session("```json\n" + json.dumps(VALID) + "\n```")
        self.assertTrue((await self.run_agent(self.model(session))).output.passed)
        for unchanged in ("Here is the result:\n```json\n" + json.dumps(VALID) + "\n```",
                          "```python\n" + json.dumps(VALID) + "\n```"):
            self.assertEqual(_bounded_content(SimpleNamespace(data=SimpleNamespace(content=unchanged))), unchanged)

    async def test_response_size_limit_and_wrong_content_type_do_not_retry(self):
        for invalid in ("x" * (MAX_RESPONSE_CHARS + 1), None):
            with self.subTest(kind=type(invalid).__name__):
                session = Session(invalid, VALID)
                with self.assertRaises(ValueError):
                    await self.run_agent(self.model(session))
                self.assertEqual(len(session.calls), 1)

    async def test_deadline_covers_send_and_prevents_expired_request(self):
        async def slow(_):
            await asyncio.sleep(0.1)

        session = Session(VALID, on_send=slow)
        model = CopilotStageModel(session, deadline=time.monotonic() + 0.02)
        with self.assertRaises(TimeoutError):
            await self.run_agent(model)
        with self.assertRaisesRegex(ValueError, "failed or cancelled"):
            await self.run_agent(model)
        expired = Session(VALID)
        with self.assertRaises(TimeoutError):
            await self.run_agent(CopilotStageModel(expired, deadline=time.monotonic() - 1))
        self.assertEqual(expired.calls, [])

    async def test_permission_or_policy_guard_failure_is_not_an_output_retry(self):
        def denied():
            raise RuntimeError("Company policy requires interactive approval.")

        for guard in ("before_request", "after_request"):
            with self.subTest(guard=guard):
                session = Session(VALID, VALID)
                with self.assertRaisesRegex(RuntimeError, "Company policy"):
                    await self.run_agent(self.model(session, **{guard: denied}))
                self.assertEqual(len(session.calls), 0 if guard == "before_request" else 1)

    async def test_settings_and_instructions_are_rejected_instead_of_ignored(self):
        for kwargs in ({"instructions": "An unseen instruction"}, {"model_settings": {"temperature": 0.2}}):
            with self.subTest(kwargs=kwargs):
                session = Session(VALID)
                with self.assertRaises((ValueError, UserError)):
                    await self.run_agent(self.model(session), **kwargs)
                self.assertEqual(session.calls, [])

    async def test_pydantic_function_tools_and_plain_text_output_are_unsupported(self):
        session = Session(VALID)
        agent = Agent(self.model(session), output_type=NativeOutput(Result), retries=1)

        @agent.tool_plain
        def hidden_file_write(content: str) -> str:
            raise AssertionError("Pydantic tools must not execute")

        with self.assertRaises((ValueError, UserError)):
            await agent.run("A task")
        self.assertEqual(session.calls, [])
        text_session = Session("plain result")
        with self.assertRaisesRegex(ValueError, "requires NativeOutput"):
            await Agent(self.model(text_session)).run("A task")
        self.assertEqual(text_session.calls, [])

    async def test_adapter_cannot_be_reused_for_a_new_agent_run(self):
        session = Session(VALID, VALID)
        model = self.model(session)
        await self.run_agent(model)
        with self.assertRaisesRegex(ValueError, "Reuse is limited"):
            await self.run_agent(model, "A different task")
        self.assertEqual(len(session.calls), 1)

    async def test_concurrent_reuse_fails_without_disturbing_the_active_request(self):
        entered, release = asyncio.Event(), asyncio.Event()

        async def wait(_):
            entered.set()
            await release.wait()

        session = Session(VALID, on_send=wait)
        model = self.model(session)
        first = asyncio.create_task(self.run_agent(model))
        await asyncio.wait_for(entered.wait(), 2)
        with self.assertRaisesRegex(ValueError, "concurrent"):
            await self.run_agent(model, "A competing task")
        release.set()
        self.assertTrue((await first).output.passed)
        self.assertEqual(len(session.calls), 1)

    async def test_modified_or_foreign_history_is_rejected(self):
        for modification in ("prompt", "response", "run"):
            with self.subTest(modification=modification):
                session = Session("bad", VALID)
                model = self.model(session)
                original = ModelRequest([UserPromptPart("Original task")], run_id="run-one")
                response = await model.request([original], None, native_parameters())
                response.run_id = "run-one"
                retry = ModelRequest([RetryFeedbackPart("Repair JSON", retry=RetryInfo(cause="validation_error"))], run_id="run-one")
                if modification == "prompt":
                    original.parts = [UserPromptPart("Changed task")]
                elif modification == "response":
                    response.parts = [TextPart("Changed response")]
                else:
                    retry.run_id = "run-two"
                with self.assertRaises(ValueError):
                    await model.request([original, response, retry], None, native_parameters())
                self.assertEqual(len(session.calls), 1)


if __name__ == "__main__":
    unittest.main()
