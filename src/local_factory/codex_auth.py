"""ChatGPT subscription access through the official, pinned Codex runtime.

Codex owns sign-in, credential persistence, and token refresh. This module never
reads credentials and never calls a ChatGPT backend endpoint itself. Each SDK
process uses the factory's own profile, not a developer's existing Codex home.
"""

from __future__ import annotations

import os
import queue
import subprocess
import threading
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any, TypeVar

from codex_cli_bin import bundled_codex_path
from openai_codex.client import CodexClient, CodexConfig
from openai_codex.generated.v2_all import ConfigReadResponse, GetAccountResponse, ModelListResponse

from .agents import WorkerError, _safe_error


_CONTROL_TIMEOUT_SECONDS = 45.0
_LOGIN_COMMAND = "factory login --provider codex"
_EXTERNAL_AUTH_ENV = (
    "OPENAI_API_KEY", "CODEX_API_KEY", "CODEX_ACCESS_TOKEN", "OPENAI_ACCESS_TOKEN",
    "CHATGPT_ACCESS_TOKEN", "CHATGPT_TOKEN", "OPENAI_BASE_URL", "OPENAI_API_BASE",
    "CODEX_BASE_URL", "CODEX_API_BASE_URL", "CHATGPT_BASE_URL", "CODEX_OSS_BASE_URL",
)

# The 0.163 CLI registers native apply_patch when execution environments exist.
# The worker additionally passes environments=[] on BOTH thread and turn start.
# stable_environment_tools must stay false or native tools would be advertised
# even with no environments. Keep this list in step with the pinned runtime.
DISABLED_FEATURES = (
    "shell_tool", "shell_snapshot", "stable_environment_tools", "view_image",
    "browser_use", "browser_use_external", "browser_use_full_cdp_access",
    "computer_use", "code_mode", "image_generation",
    "apps", "plugins", "remote_plugin", "hooks", "goals", "multi_agent",
    "skill_search", "skill_mcp_dependency_install", "worktrees",
    "workspace_dependencies", "tool_suggest", "sleep_tool", "daemon_auto_start",
    "memories", "auth_elicitation", "unbounded_connection_retries",
)
_BASE_OVERRIDES = (
    'forced_login_method="chatgpt"',
    'cli_auth_credentials_store="file"',
    'model_provider="openai"',
    'approval_policy="on-request"',
    'approvals_reviewer="user"',
    'sandbox_mode="read-only"',
    'web_search="disabled"',
    'history.persistence="none"',
    "project_doc_max_bytes=0",
    "include_environment_context=false",
    "include_apps_instructions=false",
    "skills.include_instructions=false",
    "skills.bundled.enabled=false",
    "tools.experimental_request_user_input.enabled=false",
    "tools.update_plan.enabled=false",
    "notify=[]",
    # Some pinned model catalogs wrap dynamic tools in functions.exec even
    # with code_mode=false. The host dispatches those calls to our bounded
    # callback; it does not attach a native execution environment.
    "features.code_mode_host=true",
    *(f"features.{feature}=false" for feature in DISABLED_FEATURES),
)
_OPTIONAL_OVERRIDES = {
    "model_reasoning_effort", "model_reasoning_summary", "model_verbosity", "service_tier",
    "suppress_unstable_features_warning",
}
T = TypeVar("T")


def _deny_external_auth_environment() -> None:
    present = [name for name in _EXTERNAL_AUTH_ENV if os.environ.get(name, "").strip()]
    if present:
        raise WorkerError(
            "The ChatGPT subscription provider cannot use external tokens, API keys, or "
            "endpoint overrides. Remove these variables from the factory process: "
            + ", ".join(present) + f". Then use {_LOGIN_COMMAND}."
        )


def _profile_home() -> Path:
    default = Path(os.environ.get("FACTORY_DATA_DIR", "factory-data")) / "codex"
    profile = Path(os.environ.get("FACTORY_CODEX_HOME", str(default))).expanduser().absolute()
    for candidate in (profile, *profile.parents):
        if candidate.is_symlink():
            raise WorkerError("FACTORY_CODEX_HOME cannot contain a symlink.")
    # Normalize '..' before comparing identities. This never opens credentials.
    profile = profile.resolve()
    forbidden = {Path.home().resolve(), (Path.home() / ".codex").resolve(), Path(profile.anchor)}
    if os.environ.get("CODEX_HOME"):
        forbidden.add(Path(os.environ["CODEX_HOME"]).expanduser().resolve())
    if profile in forbidden:
        raise WorkerError("FACTORY_CODEX_HOME must be a dedicated factory directory, "
                          "separate from an existing Codex profile.")
    profile.mkdir(mode=0o700, parents=True, exist_ok=True)
    if not profile.is_dir():
        raise WorkerError("FACTORY_CODEX_HOME must be a directory.")
    profile.chmod(0o700)
    return profile


def _deny_approval(method: str, _params: dict | None) -> dict:
    if method in ("item/commandExecution/requestApproval", "item/fileChange/requestApproval"):
        return {"decision": "decline"}
    if method == "item/permissions/requestApproval":
        return {"permissions": {}, "scope": "turn"}
    if method == "mcpServer/elicitation/request":
        return {"action": "decline", "content": None}
    if method == "item/tool/requestUserInput":
        return {"answers": {}}
    # A control-only client should receive no model tool or external-auth request.
    # Raising closes its RPC reader instead of accidentally granting a capability.
    raise WorkerError("Codex requested an unsupported approval during authentication.")


def make_client(
    cwd: Path | str | None = None,
    approval_handler: Callable[[str, dict | None], dict] | None = None,
    *,
    config_overrides: Iterable[str] = (),
) -> CodexClient:
    """Create an unstarted official client with factory-owned authentication.

    Callers must initialize, validate_runtime_config, and check account/read before
    starting a model turn. Optional overrides are presentation/reasoning settings;
    they cannot weaken the enforced authentication or tool policy.
    """
    _deny_external_auth_environment()
    extra = tuple(config_overrides)
    if any(not isinstance(value, str) or value.partition("=")[0].strip()
           not in _OPTIONAL_OVERRIDES for value in extra):
        raise WorkerError("This Codex configuration override is not allowed by the factory.")
    profile = _profile_home()
    working = Path(cwd) if cwd is not None else profile / "runtime"
    if cwd is None:
        working.mkdir(mode=0o700, exist_ok=True)
    if working.is_symlink() or not working.is_dir():
        raise WorkerError("Codex requires an existing, non-symlink runtime directory.")
    config = CodexConfig(
        cwd=str(working.resolve()),
        env={"CODEX_HOME": str(profile)},
        config_overrides=extra + _BASE_OVERRIDES,
        client_name="local_software_factory",
        client_title="Local Software Factory",
        experimental_api=True,
    )
    # The upstream low-level client's default handler accepts native approvals.
    # Never construct it without an explicit factory-owned handler.
    return CodexClient(config, approval_handler=approval_handler or _deny_approval)


def validate_runtime_config(client: CodexClient) -> None:
    """Reject incompatible effective configuration before a model thread exists.

    Empty TOML tables merge, so mcp_servers={} cannot disable configured servers.
    Inspect the runtime's own effective configuration and fail closed instead.
    Enterprise requirements remain enforced by Codex; no policy files are edited.
    """
    response = client.request("config/read", {"includeLayers": False}, response_model=ConfigReadResponse)
    config = response.config.model_dump(mode="json", by_alias=True)
    expected = {
        "model_provider": "openai", "forced_login_method": "chatgpt",
        "cli_auth_credentials_store": "file", "sandbox_mode": "read-only",
        "approval_policy": "on-request", "approvals_reviewer": "user",
        "web_search": "disabled", "project_doc_max_bytes": 0,
    }
    invalid = [name for name, value in expected.items() if config.get(name) != value]
    features = config.get("features") or {}
    if features.get("code_mode_host") is not True:
        invalid.append("features.code_mode_host")
    invalid.extend(f"features.{name}" for name in DISABLED_FEATURES if features.get(name) is not False)
    servers = config.get("mcp_servers") or {}
    if not isinstance(servers, dict) or any(
        not isinstance(server, dict) or server.get("enabled", True) is not False
        for server in servers.values()
    ):
        invalid.append("mcp_servers (enabled servers)")
    if config.get("openai_base_url"):
        invalid.append("openai_base_url")
    if config.get("chatgpt_base_url", "").rstrip("/") != "https://chatgpt.com/backend-api":
        invalid.append("chatgpt_base_url")
    for name in ("model_instructions_file", "experimental_compact_prompt_file", "model_catalog_json"):
        if config.get(name):
            invalid.append(name)
    if config.get("notify"):
        invalid.append("notify")
    if invalid:
        raise WorkerError(
            "Codex configuration is incompatible with the factory's scoped subscription worker: "
            + ", ".join(invalid)
            + ". Use a dedicated factory profile; keep company requirements in place."
        )


def require_chatgpt_account(response: GetAccountResponse | dict) -> dict:
    """Normalize the runtime's public account metadata; reject any fallback mode."""
    parsed = GetAccountResponse.model_validate(response)
    account = parsed.account.root if parsed.account is not None else None
    if account is None:
        raise WorkerError(f"ChatGPT is not signed in. Run {_LOGIN_COMMAND} in the factory container.")
    if account.type != "chatgpt" or not parsed.requires_openai_auth:
        raise WorkerError("The selected Codex account is not ChatGPT subscription authentication. "
                          f"Run {_LOGIN_COMMAND}; API key and external-provider fallback are disabled.")
    return {
        "authenticated": True,
        "login": account.email or "",
        "auth_type": "chatgpt",
        "plan_type": account.plan_type.value,
        "message": "Signed in with ChatGPT through Codex. Model access depends on this account's "
                   "Codex entitlement and workspace policy.",
    }


def _control_request(operation: Callable[[CodexClient], T]) -> T:
    """Bound SDK control calls whose upstream RPC waiter has no timeout."""
    client = make_client()
    result: queue.Queue[tuple[bool, Any]] = queue.Queue(maxsize=1)
    cancelled = threading.Event()

    def run() -> None:
        outcome: tuple[bool, Any] = (False, WorkerError("Codex control request was cancelled."))
        try:
            client.start()
            if cancelled.is_set():
                return
            client.initialize()
            if cancelled.is_set():
                return
            validate_runtime_config(client)
            if cancelled.is_set():
                return
            outcome = (True, operation(client))
        except Exception as exc:
            outcome = (False, exc)
        finally:
            try:
                client.close()
            except Exception as exc:
                outcome = (False, exc)
            # A successful return means cleanup has completed, not just started.
            if not cancelled.is_set():
                result.put(outcome)

    thread = threading.Thread(target=run, daemon=True, name="factory-codex-control")
    thread.start()
    try:
        success, value = result.get(timeout=_CONTROL_TIMEOUT_SECONDS)
    except queue.Empty as exc:
        cancelled.set()
        # close terminates the subprocess and releases outstanding SDK RPC waiters.
        client.close()
        raise WorkerError("Codex did not respond within 45 seconds; its control process was stopped.") from exc
    if success:
        return value
    raise value


def auth_status() -> dict:
    try:
        return _control_request(lambda client: require_chatgpt_account(
            client.account_read({"refreshToken": False})))
    except Exception as exc:
        return {"authenticated": False, "login": "", "auth_type": "", "plan_type": "",
                "message": "ChatGPT authentication could not be checked: " + _safe_error(exc)}


def list_models() -> list[dict]:
    def read(client: CodexClient) -> list[dict]:
        require_chatgpt_account(client.account_read({"refreshToken": False}))
        models: dict[str, dict] = {}
        cursor: str | None = None
        seen: set[str] = set()
        for _ in range(20):
            params: dict[str, Any] = {"includeHidden": False, "limit": 100}
            if cursor is not None:
                params["cursor"] = cursor
            page = client.request("model/list", params, response_model=ModelListResponse)
            for item in page.data:
                if not item.hidden:
                    models[item.model] = {"id": item.model, "name": item.display_name}
            cursor = page.next_cursor
            if cursor is None:
                return list(models.values())
            if cursor in seen:
                raise WorkerError("Codex returned a repeated model catalog cursor.")
            seen.add(cursor)
        raise WorkerError("Codex model catalog exceeded the bounded page limit.")

    try:
        return _control_request(read)
    except Exception as exc:
        raise WorkerError("Could not list ChatGPT/Codex models: " + _safe_error(exc)) from exc


def login() -> int:
    """Run Codex's supported device flow; Codex alone persists its credentials."""
    # Check effective auth/endpoint policy before starting the device flow.
    _control_request(lambda _client: None)
    client = make_client()
    executable = bundled_codex_path()
    if not executable.is_file():
        raise WorkerError("The pinned Codex runtime is missing. Rebuild the supplied Docker image.")
    command = [str(executable)]
    for value in client.config.config_overrides:
        command.extend(["--config", value])
    command.extend(["login", "--device-auth"])
    environment = os.environ.copy()
    environment.update(client.config.env or {})
    return subprocess.call(command, cwd=client.config.cwd, env=environment, shell=False)
