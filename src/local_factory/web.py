"""Authenticated JSON API and static React application for the local workflow.

The web layer owns transport and scheduling. It never changes graph state
directly, runs shell commands, or accepts GitHub credentials from the browser.
"""

from __future__ import annotations

import base64
import binascii
import importlib
import json
import os
import re
import secrets
import threading
import uuid
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import asynccontextmanager
from pathlib import Path, PurePosixPath
from typing import Any
from urllib.parse import urlsplit

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse
from starlette.concurrency import run_in_threadpool
from starlette.exceptions import HTTPException as StarletteHTTPException

from . import __version__
from .run_view import build_run_view
from .delivery import DIRECT_INTEGRATION_BLOCKED, delivery_state


MAX_JSON_BYTES = 256 * 1024
SLUG = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,62}[a-z0-9])?\Z")
RUN_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,79}\Z")
CREDENTIAL = re.compile(r"(?:github_pat_|gh[pousr]_)[A-Za-z0-9_]{16,}|\bsk-[A-Za-z0-9_-]{16,}\b|\beyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\b")
DEMO_TASK = (
    "Implement normalize_email(value) in customer_email.py. Strip surrounding "
    "whitespace and lowercase a nonempty email. Raise ValueError for None or an "
    "empty value, and TypeError for other non-string values. Pass the acceptance "
    "tests and document the behavior in docs/features/implementation.md."
)
CONTENT_SECURITY_POLICY = (
    "default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; "
    "img-src 'self' data:; font-src 'self'; form-action 'self'; "
    "base-uri 'none'; frame-ancestors 'none'; object-src 'none'"
)


def _safe_error(error: BaseException | str) -> str:
    message = str(error).strip() or "The operation could not be completed."
    return CREDENTIAL.sub("[credential redacted]", message)[:2000]


def _public_value(value: Any) -> Any:
    """Keep token-shaped data out of browser responses, including nested errors."""
    if isinstance(value, str):
        return CREDENTIAL.sub("[credential redacted]", value)
    if isinstance(value, dict):
        return {key: _public_value(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_public_value(item) for item in value]
    return value


def _public_config(config: dict[str, Any]) -> dict[str, Any]:
    # Only documented project settings are UI data. Future connection/auth
    # settings must not become public by accident.
    fields = {key: config[key] for key in (
        "schema_version", "workflow_version", "profile", "demo", "max_attempts",
        "max_tool_rounds", "commands", "context_paths",
    ) if key in config}
    model = config.get("model", {})
    fields["model"] = {key: model[key] for key in ("name", "timeout_seconds") if key in model}
    fields["model"]["provider"] = model.get("provider", "copilot")
    return _public_value(fields)


def _public_project(item: dict[str, Any]) -> dict[str, Any]:
    return {
        "slug": item["slug"], "path": str(item.get("path", "")),
        "config": _public_config(item.get("config", {})),
        **({"github": _public_binding(item["github"])} if item.get("github") else {}),
    }


def _public_binding(binding: dict[str, Any]) -> dict[str, Any]:
    return _public_value({key: binding[key] for key in (
        "provider", "repository", "repository_id", "url", "target_branch", "verified_target", "verified_at",
    ) if key in binding})


def _public_state(state: dict[str, Any]) -> dict[str, Any]:
    public = _public_value(state)
    public["delivery"] = _public_value(delivery_state(state))
    if state.get("github"):
        public["github"] = _public_binding(state["github"])
    public.pop("activity", None)
    public.pop("activity_truncated", None)
    public["config"] = _public_config(state.get("config", {}))
    if public.get("error"):
        public["error"] = _safe_error(public["error"])
    if public.get("metadata", {}).get("error"):
        public["metadata"]["error"] = _safe_error(public["metadata"]["error"])
    return public


def _password_file(data_root: Path, supplied: str | None) -> str:
    if supplied is not None:
        if not supplied:
            raise ValueError("The local interface password cannot be empty.")
        return supplied
    configured = os.environ.get("FACTORY_PASSWORD")
    if configured:
        return configured
    path = data_root / "ui-password"
    if path.is_symlink():
        raise ValueError("The local interface password file must not be a symbolic link.")
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        password = path.read_text(encoding="utf-8").strip()
        if not password:
            raise ValueError("The local interface password file is empty.")
        path.chmod(0o600)
        return password
    password = secrets.token_urlsafe(24)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(password + "\n")
    return password


def _origin_key(value: str) -> tuple[str, str, int | None]:
    try:
        parts = urlsplit(value)
        if parts.scheme not in {"http", "https"} or not parts.hostname or parts.username or parts.password:
            raise ValueError("Invalid origin")
        port = parts.port or (443 if parts.scheme == "https" else 80)
        return parts.scheme, parts.hostname.lower(), port
    except ValueError as exc:
        raise HTTPException(403, "The request origin is not allowed.") from exc


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate JSON fields are not allowed.")
        result[key] = value
    return result


async def _json_fields(request: Request, allowed: set[str], *, allow_empty: bool = False) -> dict[str, str]:
    """Bound the body while receiving it; Content-Length is only an early check."""
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > MAX_JSON_BYTES:
            raise HTTPException(413, "The request is too large. Keep the specification below 200 KB.")
        body.extend(chunk)
    if allow_empty and not body:
        return {}
    if request.headers.get("content-type", "").split(";", 1)[0].strip().lower() != "application/json":
        raise HTTPException(415, "Send this action as application/json.")
    try:
        fields = json.loads(body.decode("utf-8"), object_pairs_hook=_unique_object)
    except (UnicodeError, ValueError, RecursionError) as exc:
        raise HTTPException(400, "The request must contain a valid JSON object with unique fields.") from exc
    if not isinstance(fields, dict) or set(fields) - allowed:
        raise HTTPException(400, "The request contains unsupported fields.")
    if any(not isinstance(value, str) for value in fields.values()):
        raise HTTPException(400, "All request fields must be strings.")
    return {key: value.strip() for key, value in fields.items()}


def create_app(
    data_root: Path | None = None, *, service_module: Any = None,
    password: str | None = None, static_dir: Path | None = None,
) -> FastAPI:
    """Create the local app. Service/static injection is for tests or embedding."""
    root = (data_root or Path(os.environ.get("FACTORY_DATA_DIR", "factory-data"))).expanduser().resolve()
    root.mkdir(parents=True, exist_ok=True)
    projects_dir = root / "projects"
    projects_dir.mkdir(exist_ok=True)
    if projects_dir.is_symlink():
        raise ValueError("The projects directory must not be a symbolic link.")
    static = (static_dir or Path(__file__).with_name("static")).resolve()
    local_password = _password_file(root, password)
    svc = service_module or importlib.import_module("local_factory.service")
    executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="factory-run")
    guard = threading.Lock()
    active: dict[tuple[str, str], Future[Any]] = {}
    background_errors: dict[tuple[str, str], str] = {}

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        yield
        executor.shutdown(wait=False, cancel_futures=False)

    app = FastAPI(title="Local Software Factory", docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)
    app.state.data_root = root
    app.state.password_path = root / "ui-password"
    app.state.executor = executor
    app.state.active_runs = active

    def error_response(request: Request, status: int, detail: str, *, headers=None):
        if request.url.path.startswith("/api/"):
            return JSONResponse({"detail": detail}, status_code=status, headers=headers)
        return PlainTextResponse(detail, status_code=status, headers=headers)

    @app.middleware("http")
    async def local_access(request: Request, call_next):
        authenticated = False
        authorization = request.headers.get("authorization", "")
        try:
            scheme, encoded = authorization.split(" ", 1)
            if scheme.lower() == "basic":
                decoded = base64.b64decode(encoded, validate=True).decode("utf-8")
                username, provided = decoded.split(":", 1)
                authenticated = secrets.compare_digest(username.encode(), b"factory") & secrets.compare_digest(provided.encode(), local_password.encode())
        except (ValueError, UnicodeError, binascii.Error):
            pass
        response = None
        if not authenticated:
            response = error_response(request, 401, "Sign in as factory with your local interface password.",
                                      headers={"WWW-Authenticate": 'Basic realm="Local Software Factory", charset="UTF-8"'})
        elif request.method in {"POST", "PUT", "PATCH", "DELETE"}:
            try:
                length = int(request.headers.get("content-length", "0"))
                if length < 0:
                    raise ValueError("Negative content length")
                if length > MAX_JSON_BYTES:
                    response = error_response(request, 413, "The request is too large.")
            except ValueError:
                response = error_response(request, 400, "Invalid content length.")
            origin = request.headers.get("origin")
            try:
                if request.headers.get("sec-fetch-site") == "cross-site" or (origin and _origin_key(origin) != _origin_key(str(request.url))):
                    response = error_response(request, 403, "The request origin is not allowed.")
            except HTTPException:
                response = error_response(request, 403, "The request origin is not allowed.")
        if response is None:
            response = await call_next(request)
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "same-origin"
        response.headers["Content-Security-Policy"] = CONTENT_SECURITY_POLICY
        return response

    @app.exception_handler(StarletteHTTPException)
    async def explain_error(request: Request, error: StarletteHTTPException):
        return error_response(request, error.status_code, _safe_error(error.detail), headers=error.headers)

    def project(slug: str) -> tuple[Path, dict[str, Any]]:
        if not SLUG.fullmatch(slug):
            raise HTTPException(404, "Project not found.")
        repo = projects_dir / slug
        if repo.is_symlink() or not repo.is_dir():
            raise HTTPException(404, "Project not found.")
        try:
            entries = svc.list_projects(root)
        except Exception as exc:
            raise HTTPException(400, _safe_error(exc)) from exc
        for item in entries:
            if item.get("slug") == slug:
                return repo, item
        raise HTTPException(404, "Project not found.")

    def run_state(slug: str, run_id: str) -> tuple[Path, dict[str, Any]]:
        repo, _ = project(slug)
        if not RUN_ID.fullmatch(run_id):
            raise HTTPException(404, "Run not found.")
        try:
            state = svc.get_run(repo, run_id)
        except (FileNotFoundError, KeyError) as exc:
            raise HTTPException(404, "Run not found.") from exc
        except ValueError as exc:
            if str(exc) in {"Run not found.", "Invalid run ID."}:
                raise HTTPException(404, "Run not found.") from exc
            raise HTTPException(400, _safe_error(exc)) from exc
        except Exception as exc:
            raise HTTPException(400, _safe_error(exc)) from exc
        return repo, state

    def is_active(slug: str, run_id: str, state: dict[str, Any]) -> bool:
        with guard:
            future = active.get((slug, run_id))
            return bool(state.get("active")) or (future is not None and not future.done())

    def background_error(slug: str, run_id: str) -> str:
        with guard:
            return background_errors.get((slug, run_id), "")

    def allowed_actions(slug: str, run_id: str, state: dict[str, Any]) -> list[str]:
        if is_active(slug, run_id, state):
            return []
        status = state.get("status", "created")
        kinds = {item.get("kind") for item in state.get("interrupts", [])}
        if status == "needs_context" or "clarification" in kinds:
            return ["answer", "reject"]
        if status == "awaiting_review" or "review" in kinds:
            return ["approve", "changes", "replan", "reject", "recheck"]
        if "blocked" in kinds:
            return ["changes", "replan", "reject"]
        if status == "completed":
            return []
        if status != "rejected" and (
            state.get("retryable") or state.get("error") or background_error(slug, run_id)
            or (state.get("pending") and not kinds)
        ):
            return ["resume"]
        return []

    def schedule(repo: Path, slug: str, run_id: str, response: dict[str, Any] | None = None):
        key = (slug, run_id)

        def work():
            try:
                return svc.execute_run(repo, run_id, response)
            except Exception as exc:
                with guard:
                    background_errors[key] = _safe_error(exc)
                return None

        def finished(future: Future[Any]):
            with guard:
                if active.get(key) is future:
                    active.pop(key, None)

        with guard:
            previous = active.get(key)
            if previous is not None and not previous.done():
                raise HTTPException(409, "This run is already working. Wait for its current step to finish.")
            background_errors.pop(key, None)
            try:
                future = executor.submit(work)
            except RuntimeError as exc:
                raise HTTPException(503, "The local worker is shutting down. Start the application again to resume.") from exc
            active[key] = future
        future.add_done_callback(finished)

    def listed_runs(repo: Path, slug: str) -> list[dict[str, Any]]:
        try:
            runs = svc.list_runs(repo)
        except Exception as exc:
            raise HTTPException(400, _safe_error(exc)) from exc
        public = []
        for state in runs:
            run_id = str(state.get("run_id", ""))
            if RUN_ID.fullmatch(run_id):
                item = _public_state(state)
                item["active"] = is_active(slug, run_id, state)
                public.append(item)
        return public

    @app.get("/api/bootstrap")
    def bootstrap():
        return {
            "version": __version__,
            "profiles": [{"id": "dotnet", "label": ".NET service"}, {"id": "python", "label": "Python project"}],
            "default_profile": "dotnet", "demo_task": DEMO_TASK,
            "providers": [
                {"id": "copilot", "label": "GitHub Copilot",
                 "description": "Use the GitHub account with your Copilot subscription."},
                {"id": "codex", "label": "ChatGPT subscription (Codex)",
                 "description": "Use Codex through your eligible ChatGPT account."},
            ],
            "default_provider": "copilot",
        }

    @app.get("/api/projects")
    def list_projects():
        try:
            entries = svc.list_projects(root)
        except Exception as exc:
            raise HTTPException(400, _safe_error(exc)) from exc
        projects = []
        for item in entries:
            slug = str(item.get("slug", ""))
            repo = projects_dir / slug
            if not SLUG.fullmatch(slug) or repo.is_symlink() or not repo.is_dir():
                continue
            runs = listed_runs(repo, slug)
            projects.append({
                **_public_project(item), "run_count": len(runs),
                "awaiting_input": sum(run.get("status") in {"awaiting_review", "needs_context", "blocked"} and not run.get("active") for run in runs),
                "active_count": sum(bool(run.get("active")) for run in runs),
            })
        return {"projects": projects}

    @app.post("/api/projects", status_code=201)
    async def create_project(request: Request):
        fields = await _json_fields(request, {"slug", "spec", "profile", "model", "provider", "github_repository"})
        slug, spec = fields.get("slug", ""), fields.get("spec", "")
        profile, model = fields.get("profile", "dotnet"), fields.get("model", "")
        provider = fields.get("provider", "copilot")
        github_repository = fields.get("github_repository", "")
        from .github_api import validate_repository
        try:
            validate_repository(github_repository)
        except ValueError as exc:
            raise HTTPException(400, _safe_error(exc)) from exc
        if not SLUG.fullmatch(slug):
            raise HTTPException(400, "Use a repository name of 1–64 lowercase letters, numbers, or interior hyphens.")
        if profile not in {"python", "dotnet"}:
            raise HTTPException(400, "Choose a supported project profile.")
        if provider not in {"copilot", "codex"}:
            raise HTTPException(400, "Choose GitHub Copilot or ChatGPT subscription (Codex).")
        if not spec or len(spec) > 200000 or len(model) > 120:
            raise HTTPException(400, "Provide a specification below 200,000 characters and a model ID below 120 characters.")
        repo = projects_dir / slug
        if repo.exists() or repo.is_symlink():
            raise HTTPException(409, "A project with that name already exists. Choose another name.")
        try:
            await run_in_threadpool(svc.setup_project, repo, spec, profile=profile, model=model, demo=False,
                                    provider=provider, github_repository=github_repository)
        except Exception as exc:
            raise HTTPException(400, _safe_error(exc)) from exc
        _, info = await run_in_threadpool(project, slug)
        return {"project": _public_project(info), "url": f"/projects/{slug}"}

    @app.post("/api/demo", status_code=202)
    async def create_demo(request: Request):
        await _json_fields(request, set(), allow_empty=True)
        slug = f"demo-{uuid.uuid4().hex[:8]}"
        repo = projects_dir / slug
        try:
            await run_in_threadpool(svc.setup_project, repo, DEMO_TASK, profile="python", demo=True)
            run_id = await run_in_threadpool(svc.start_run, repo, DEMO_TASK, worker="demo")
        except Exception as exc:
            raise HTTPException(400, _safe_error(exc)) from exc
        schedule(repo, slug, run_id)
        return {"slug": slug, "run_id": run_id, "url": f"/projects/{slug}/runs/{run_id}"}

    @app.get("/api/projects/{slug}")
    def project_detail(slug: str):
        repo, info = project(slug)
        return {"project": _public_project(info), "runs": listed_runs(repo, slug)}

    @app.post("/api/projects/{slug}/runs", status_code=202)
    async def start_work(slug: str, request: Request):
        fields = await _json_fields(request, {"task"})
        task = fields.get("task", "")
        if not task or len(task) > 30000:
            raise HTTPException(400, "Describe a work item using 1–30,000 characters.")
        repo, _ = await run_in_threadpool(project, slug)
        try:
            run_id = await run_in_threadpool(svc.start_run, repo, task)
        except Exception as exc:
            raise HTTPException(400, _safe_error(exc)) from exc
        schedule(repo, slug, run_id)
        return {"run_id": run_id, "url": f"/projects/{slug}/runs/{run_id}"}

    @app.get("/api/projects/{slug}/runs/{run_id}")
    def run_detail(slug: str, run_id: str):
        _, state = run_state(slug, run_id)
        working = is_active(slug, run_id, state)
        public = _public_state(state)
        public["active"] = working
        error = background_error(slug, run_id) or state.get("error", "")
        allowed = allowed_actions(slug, run_id, state)
        view = build_run_view(state, project_slug=slug, active=working, allowed_actions=allowed, error=error)
        if not view["review"]["approvalAllowed"]:
            allowed = [action for action in allowed if action != "approve"]
        return {
            "state": public, "active": working,
            "error": _safe_error(error) if error else None,
            "allowed_actions": allowed,
            "view": _public_value(view),
        }

    @app.post("/api/projects/{slug}/runs/{run_id}/actions", status_code=202)
    async def run_action(slug: str, run_id: str, request: Request):
        fields = await _json_fields(request, {"action", "text", "candidate_tree", "repair_id"})
        if fields.get("action") == "integrate":
            raise HTTPException(409, DIRECT_INTEGRATION_BLOCKED)
        repo, state = await run_in_threadpool(run_state, slug, run_id)
        if is_active(slug, run_id, state):
            raise HTTPException(409, "This run is already working. Wait for its current step to finish.")
        action, feedback = fields.get("action", ""), fields.get("text", "")
        if state.get("repair") and fields.get("repair_id") != state["repair"]["id"]:
            raise HTTPException(409, "This decision belongs to a different repair round. Refresh and review the current round.")
        if action not in allowed_actions(slug, run_id, state):
            raise HTTPException(409, "That action is not available in the current stage. Reload the run to see its latest state.")
        if action in {"answer", "changes", "replan"} and (not feedback or len(feedback) > 30000):
            raise HTTPException(400, "Provide feedback using 1–30,000 characters.")
        if action == "approve" or (action in {"changes", "replan", "recheck", "reject"} and "candidate_tree" in fields):
            candidate = str(state.get("candidate_tree", ""))
            if (action == "approve" and not candidate) or not secrets.compare_digest(fields.get("candidate_tree", "").encode(), candidate.encode()):
                raise HTTPException(409, "The candidate changed since this review was opened. Refresh the run and review the current version.")
        if action == "approve":
            view = build_run_view(
                state, project_slug=slug, active=False,
                allowed_actions=allowed_actions(slug, run_id, state),
                error=background_error(slug, run_id) or state.get("error", ""),
            )
            if not view["review"]["approvalAllowed"]:
                raise HTTPException(409, view["review"]["decisionReason"])
        result = {"run_id": run_id, "url": f"/projects/{slug}/runs/{run_id}"}
        response = None if action == "resume" else {"action": action}
        if response is not None and feedback:
            response["text"] = feedback
        if response is not None and state.get("repair"):
            response["repair_id"] = fields["repair_id"]
        if response is not None and "candidate_tree" in fields and action in {"approve", "changes", "replan", "recheck", "reject"}:
            response["candidate_tree"] = fields["candidate_tree"]
        schedule(repo, slug, run_id, response)
        return result

    @app.post("/api/projects/{slug}/runs/{run_id}/publication/{operation}")
    async def publication_action(slug: str, run_id: str, operation: str, request: Request):
        if operation not in {"prepare", "publish", "refresh"}:
            raise HTTPException(404, "Publication operation not found.")
        fields = await _json_fields(request, {"authorization_id"} if operation == "publish" else set())
        repo, state = await run_in_threadpool(run_state, slug, run_id)
        if is_active(slug, run_id, state):
            raise HTTPException(409, "Wait for the active run to finish before publication actions.")
        if operation == "publish" and not re.fullmatch(r"[a-f0-9]{32}", fields.get("authorization_id", "")):
            raise HTTPException(400, "Explicit publication authorization must identify the prepared proposal.")
        try:
            if operation == "prepare":
                receipt = await run_in_threadpool(svc.prepare_publication, repo, run_id)
            elif operation == "publish":
                receipt = await run_in_threadpool(svc.publish_run, repo, run_id, fields["authorization_id"])
            else:
                receipt = await run_in_threadpool(svc.refresh_publication, repo, run_id)
        except Exception as exc:
            raise HTTPException(409, _safe_error(exc)) from exc
        return {"publication": _public_value(receipt)}

    @app.post("/api/projects/{slug}/runs/{run_id}/repair", status_code=202)
    async def return_to_development(slug: str, run_id: str, request: Request):
        fields = await _json_fields(request, {"text", "expected_commit", "expected_pr_number", "return_to"})
        text = fields.get("text", "")
        return_to = fields.get("return_to", "develop")
        if return_to not in {"analyze", "develop"}:
            raise HTTPException(400, "Choose Analyze or Develop as the repair entry stage.")
        if (not text or len(text) > 50000 or not re.fullmatch(r"[a-f0-9]{40}", fields.get("expected_commit", ""))
                or not re.fullmatch(r"[1-9][0-9]{0,9}", fields.get("expected_pr_number", ""))):
            raise HTTPException(400, "Provide repair direction and the exact completed commit and PR number.")
        repo, state = await run_in_threadpool(run_state, slug, run_id)
        if is_active(slug, run_id, state):
            raise HTTPException(409, "Wait for the active feature operation before starting repair.")
        try:
            await run_in_threadpool(svc.start_repair, repo, run_id, text,
                                    fields["expected_commit"], int(fields["expected_pr_number"]), return_to)
        except Exception as exc:
            raise HTTPException(409, _safe_error(exc)) from exc
        schedule(repo, slug, run_id)
        return {"run_id": run_id, "url": f"/projects/{slug}/runs/{run_id}"}

    @app.get("/assets/{asset_path:path}")
    def frontend_asset(asset_path: str):
        parts = PurePosixPath(asset_path).parts
        if not parts or any(part in {".", ".."} for part in parts) or "\\" in asset_path:
            raise HTTPException(404, "Asset not found.")
        directory = static / "assets"
        candidate = directory.joinpath(*parts)
        if not candidate.resolve().is_relative_to(directory.resolve()) or not candidate.is_file():
            raise HTTPException(404, "Asset not found.")
        if directory.is_symlink() or any(directory.joinpath(*parts[:index]).is_symlink() for index in range(1, len(parts) + 1)):
            raise HTTPException(404, "Asset not found.")
        return FileResponse(candidate)

    def frontend():
        index = static / "index.html"
        if not index.is_file() or index.is_symlink():
            return PlainTextResponse(
                "The TypeScript frontend has not been built. Run npm ci && npm run build in frontend/, "
                "or rebuild the Docker image with docker compose up --build -d.", status_code=503,
            )
        return FileResponse(index, media_type="text/html")

    @app.get("/")
    @app.get("/projects/new")
    def frontend_root():
        return frontend()

    @app.get("/projects/{slug}")
    def frontend_project(slug: str):
        project(slug)
        return frontend()

    @app.get("/projects/{slug}/runs/{run_id}")
    def frontend_run(slug: str, run_id: str):
        run_state(slug, run_id)
        return frontend()

    return app
