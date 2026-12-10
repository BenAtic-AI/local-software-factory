"""GitHub-bound controller metadata and feature-only workspaces.

Remote operations use fixed canonical URLs and bounded, noninteractive transport.
This is a trusted-local-code prototype, not an execution sandbox. Failed clones
or worktree preparation are left for inspection, never destructively cleaned up.
"""

from __future__ import annotations

import base64
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess

from .github_api import GitHubClient, read_token, validate_branch, validate_repository
from . import workspace
from .workspace import WorkspaceError


_SPEC = "docs/project/factory-spec.md"
_GUIDANCE = """# Factory controller guidance

Read `docs/project/factory-spec.md` before implementing the work item.
Keep changes scoped, add meaningful tests, and record delivered behavior and
limitations in `docs/features/implementation.md` before review.
The controller owns evaluation, review, approval and completion. Do not change
`.factory/` policy or runtime state, Git metadata, or publish/merge branches.
Ask for clarification when requirements cannot be resolved from supplied context.
"""


def config_digest(config: dict) -> str:
    """Hash every configuration field, using canonical UTF-8 JSON."""
    return hashlib.sha256(json.dumps(config, sort_keys=True, separators=(",", ":"),
                                     ensure_ascii=False, allow_nan=False).encode("utf-8")).hexdigest()


def _sha(value: str) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[a-fA-F0-9]{40}", value):
        raise WorkspaceError("Expected a 40-hex Git commit identifier.")
    return value.lower()


def _safe_path(path: Path) -> Path:
    path = Path(path).expanduser().absolute()
    for part in (path, *path.parents):
        if part.is_symlink() or getattr(part, "is_junction", lambda: False)():
            raise WorkspaceError("Controller paths must not contain symbolic links or junctions.")
    return path


def _empty_destination(repo: Path) -> Path:
    repo = _safe_path(repo)
    if repo.exists() and (not repo.is_dir() or any(repo.iterdir())):
        raise WorkspaceError("Binding requires a new or empty directory; existing files are preserved.")
    return repo


def _transport_environment() -> dict[str, str]:
    # No inherited Git routing, tracing, credentials, config injection or TLS bypass.
    env = {k: v for k, v in os.environ.items()
           if not k.upper().startswith(("GIT_", "GCM_"))
           and k.upper() not in {"HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY",
                                 "CURL_CA_BUNDLE", "SSL_CERT_FILE", "SSL_CERT_DIR"}}
    env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_SYSTEM=os.devnull,
               GIT_CONFIG_GLOBAL=os.devnull, GIT_TERMINAL_PROMPT="0",
               GIT_ATTR_NOSYSTEM="1", GIT_ALLOW_PROTOCOL="https", GIT_PROTOCOL_FROM_USER="0")
    settings = [
        ("core.hooksPath", os.devnull), ("core.fsmonitor", "false"), ("core.askPass", ""),
        ("credential.helper", ""), ("credential.interactive", "false"),
        ("http.followRedirects", "false"), ("http.sslVerify", "true"), ("http.proxy", ""),
        ("http.extraHeader", ""), ("protocol.allow", "never"), ("protocol.https.allow", "always"),
        ("submodule.recurse", "false"), ("fetch.recurseSubmodules", "false"),
        ("push.recurseSubmodules", "no"), ("push.followTags", "false"), ("push.gpgSign", "false"),
    ]
    env["GIT_CONFIG_COUNT"] = str(len(settings))
    for i, (key, value) in enumerate(settings):
        env[f"GIT_CONFIG_KEY_{i}"] = key
        env[f"GIT_CONFIG_VALUE_{i}"] = value
    return env


def _command(repo: Path, args: tuple[str, ...], env: dict[str, str]) -> str:
    try:
        result = subprocess.run(["git", *args], cwd=repo, env=env, text=True,
                                encoding="utf-8", errors="replace", capture_output=True,
                                timeout=120, check=False)
    except (OSError, subprocess.TimeoutExpired):
        raise WorkspaceError("Git transport unavailable or timed out; observe remote state before retrying.") from None
    if result.returncode:
        # Never expose argv, output, stderr, or exceptions carrying authentication.
        raise WorkspaceError("Git transport failed; verify access and remote state before retrying.")
    return result.stdout.strip()


def _audit_config(repo: Path, env: dict[str, str]) -> None:
    keys = _command(repo, ("config", "--local", "--no-includes", "--null", "--name-only", "--list"), env)
    for key in keys.split("\0"):
        key = key.lower()
        if (key.startswith(("include.", "includeif.", "url.", "http.", "https.", "credential."))
                # A remote can itself be named like a URL. Permit only ordinary
                # clone metadata, never custom remotes or remote transport knobs.
                or (key.startswith("remote.") and key not in {
                    "remote.origin.url", "remote.origin.fetch", "remote.origin.tagopt"})
                or key in {"extensions.worktreeconfig", "core.gitproxy", "core.sshcommand"}):
            raise WorkspaceError("Unsafe local Git transport configuration; includes and URL rewrites are not permitted.")


def _remote(repo: Path, args: tuple[str, ...], *, clone: bool = False) -> str:
    env = _transport_environment()
    if clone:
        # The clone runs in its empty destination, without discovering a parent repo.
        env["GIT_CEILING_DIRECTORIES"] = str(repo.parent)
    else:
        _audit_config(repo, env)
    # Credentials exist only in the child environment, never its argv or URL.
    header = base64.b64encode(("x-access-token:" + read_token()).encode("ascii")).decode("ascii")
    index = int(env["GIT_CONFIG_COUNT"])
    env[f"GIT_CONFIG_KEY_{index}"] = "http.https://github.com/.extraheader"
    env[f"GIT_CONFIG_VALUE_{index}"] = "Authorization: Basic " + header
    env["GIT_CONFIG_COUNT"] = str(index + 1)
    return _command(repo, args, env)


def _local_git(repo: Path, *args: str) -> str:
    try:
        return workspace._git(repo, *args, env=_transport_environment())
    except WorkspaceError:
        raise WorkspaceError("Local Git verification failed; inspect the repository before retrying.") from None


def _root(repo: Path) -> Path:
    repo = _safe_path(repo)
    if not repo.is_dir() or Path(_local_git(repo, "rev-parse", "--show-toplevel")).resolve() != repo.resolve():
        raise WorkspaceError("Pass the existing repository root, not a subdirectory.")
    return repo.resolve()


def clone_repository(repo: Path, repository: str) -> None:
    """Clone main into a new location, without templates, hooks or submodules."""
    repository = validate_repository(repository)
    repo = _empty_destination(repo)
    repo.mkdir(parents=True, exist_ok=True)
    _remote(repo, ("clone", "--branch", "main", "--single-branch", "--no-tags",
                         "--no-recurse-submodules", "--template=", "--",
                         f"https://github.com/{repository}.git", str(repo)), clone=True)


def fetch_main(repo: Path, repository: str) -> str:
    """Fetch only main into FETCH_HEAD; never move the local main branch."""
    repository = validate_repository(repository)
    repo = _safe_path(repo)
    _remote(repo, ("fetch", "--no-tags", "--no-recurse-submodules", "--no-auto-maintenance",
                   "--no-prune", "--no-prune-tags", "--refmap=",
                   "--", f"https://github.com/{repository}.git", "refs/heads/main"))
    return _sha(_local_git(repo, "rev-parse", "--verify", "FETCH_HEAD^{commit}"))


def publish_branch(repo: Path, repository: str, branch: str, commit: str) -> None:
    """Create a remote feature ref at exactly commit, never update published history.

    The empty expected value in force-with-lease is a create-only compare-and-swap:
    an existing ref cannot be updated. An up-to-date result is also rejected below.
    No automatic retry.
    Publication approval/identity checks belong to the calling publication service.
    """
    repository = validate_repository(repository)
    branch = validate_branch(branch)
    commit = _sha(commit)
    repo = _safe_path(repo)
    if _local_git(repo, "cat-file", "-t", commit) != "commit":
        raise WorkspaceError("Publication requires an exact commit object.")
    assert_no_factory_paths(repo, commit)
    ref = "refs/heads/" + branch
    output = _remote(repo, ("push", "--porcelain", "--no-verify", "--no-follow-tags", "--recurse-submodules=no",
                   f"--force-with-lease={ref}:", "--", f"https://github.com/{repository}.git",
                   f"{commit}:{ref}"))
    if not any(line.startswith("*\t") and line.split("\t")[1] == f"{commit}:{ref}"
               for line in output.splitlines()):
        raise WorkspaceError("Feature branch was not newly created; observe remote state before retrying.")


def assert_no_factory_paths(repo: Path, base_commit: str) -> None:
    """Ignored files are not authority: reject reserved paths in tree AND index."""
    base_commit = _sha(base_commit)
    for names in (_local_git(repo, "ls-tree", "-r", "-t", "--name-only", "-z", base_commit),
                  _local_git(repo, "ls-files", "--cached", "-z")):
        if any(name.split("/", 1)[0].casefold() == ".factory" for name in names.split("\0") if name):
            raise WorkspaceError("Tracked .factory paths collide with reserved controller state.")


def _identity(binding: dict, repository: str) -> dict:
    if not isinstance(binding, dict):
        raise WorkspaceError("Malformed GitHub repository binding.")
    name = validate_repository(binding.get("repository"))
    if (name.casefold() != repository.casefold() or binding.get("provider") != "github"
            or binding.get("target_branch") != "main" or type(binding.get("repository_id")) is not int
            or binding["repository_id"] <= 0 or binding.get("url") != "https://github.com/" + name):
        raise WorkspaceError("Malformed or mismatched GitHub repository identity.")
    return binding


def load_binding(repo: Path) -> dict | None:
    path = _safe_path(Path(repo) / ".factory" / "github.json")
    if not path.exists():
        return None
    try:
        binding = json.loads(path.read_text(encoding="utf-8"))
        _identity(binding, binding.get("repository", "") if isinstance(binding, dict) else "")
        for key in ("policy_digest", "spec_digest"):
            if not isinstance(binding.get(key), str) or not re.fullmatch(r"[a-f0-9]{64}", binding[key]):
                raise WorkspaceError("Malformed GitHub binding digest.")
        return binding
    except (OSError, ValueError):
        raise WorkspaceError("Cannot read a valid GitHub repository binding.") from None


def _read_spec(repo: Path, binding: dict) -> str:
    path = _safe_path(repo / ".factory" / "spec.md")
    try:
        raw = path.read_bytes()
        spec = raw.decode("utf-8")
    except (OSError, UnicodeError):
        raise WorkspaceError("The retained factory specification is unavailable.") from None
    if not spec.strip() or hashlib.sha256(raw).hexdigest() != binding["spec_digest"]:
        raise WorkspaceError("The retained factory specification changed.")
    return spec


def _check_context(repo: Path, spec: str) -> None:
    for relative in ("docs", "docs/project"):
        path = _safe_path(repo / relative)
        if path.exists() and not path.is_dir():
            raise WorkspaceError("Factory specification directory collides with an existing file.")
    for relative in ("AGENTS.md", _SPEC, "docs/project/spec.md"):
        path = _safe_path(repo / relative)
        if path.exists() and not path.is_file():
            raise WorkspaceError("Factory context collides with a non-file path.")
    path = repo / _SPEC
    if path.exists() and path.read_bytes() != spec.encode("utf-8"):
        raise WorkspaceError("Existing factory-spec.md differs from the supplied specification; it will not be overwritten.")


def _check_context_tree(repo: Path, commit: str) -> None:
    # Git may materialize symlinks as regular text files on Windows. Check modes,
    # not just filesystem links; submodules cannot serve as controller context.
    protected = {"docs": {"040000"}, "docs/project": {"040000"},
                 "agents.md": {"100644", "100755"}, _SPEC: {"100644", "100755"},
                 "docs/project/spec.md": {"100644", "100755"}}
    for entry in _local_git(repo, "ls-tree", "-r", "-t", "-z", commit).split("\0"):
        if not entry:
            continue
        metadata, name = entry.split("\t", 1)
        name = name.casefold()
        if name in protected and metadata.split()[0] not in protected[name]:
            raise WorkspaceError("Tracked context path is a symbolic link, submodule or incompatible object.")


def _exclude_controller(repo: Path) -> None:
    git_dir = _safe_path(repo / ".git")
    if not git_dir.is_dir():
        raise WorkspaceError("Binding requires a standalone clone, not a linked worktree.")
    path = _safe_path(git_dir / "info" / "exclude")
    path.parent.mkdir(parents=True, exist_ok=True)
    content = path.read_bytes() if path.exists() else b""
    if b"/.factory/" not in content.splitlines():
        path.write_bytes(content + (b"\n" if content and not content.endswith(b"\n") else b"") + b"/.factory/\n")


def _write_json(path: Path, value: dict) -> None:
    path = _safe_path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, indent=2, ensure_ascii=False, allow_nan=False) + "\n", encoding="utf-8")


def bind_repository(repo: Path, repository: str, spec: str, profile: str = "python",
                    model: str = "", provider: str = "copilot") -> dict:
    repo = _empty_destination(repo)
    repository = validate_repository(repository)
    if not isinstance(spec, str) or not spec.strip() or "\x00" in spec:
        raise WorkspaceError("A nonempty text project specification is required.")
    config = workspace.default_config(profile, model=model, provider=provider)
    config.update(policy_storage="controller", context_paths=["AGENTS.md", _SPEC])
    client = GitHubClient(repository)
    binding = dict(_identity(client.repository_info(), repository))
    expected = _sha(client.target_sha())  # Missing remote main must fail before clone.
    clone_repository(repo, binding["repository"])
    repo = _root(repo)
    head = _sha(_local_git(repo, "rev-parse", "HEAD"))
    if head != expected or head != _sha(client.target_sha()):
        raise WorkspaceError("GitHub main changed during clone; binding was not saved.")
    assert_no_factory_paths(repo, head)
    _check_context_tree(repo, head)
    _check_context(repo, spec)
    if (repo / "docs/project/spec.md").is_file():
        config["context_paths"].append("docs/project/spec.md")
    workspace.validate_config(config)
    binding.update(policy_digest=config_digest(config), spec_digest=hashlib.sha256(spec.encode("utf-8")).hexdigest())
    _exclude_controller(repo)
    _write_json(repo / ".factory" / "project.json", config)
    _safe_path(repo / ".factory" / "spec.md").write_bytes(spec.encode("utf-8"))
    _write_json(repo / ".factory" / "github.json", binding)
    return {"path": str(repo), "slug": repo.name, "config": config, "github": binding}


def create_bound_workspace(repo: Path, run_id: str, config: dict) -> dict:
    branch = validate_branch("factory/" + run_id if isinstance(run_id, str) else "")
    repo = _root(repo)
    binding = load_binding(repo)
    if binding is None:
        raise WorkspaceError("Repository has no GitHub binding.")
    workspace.validate_config(config)
    policy_path = _safe_path(repo / ".factory" / "project.json")
    try:
        retained_config = json.loads(policy_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raise WorkspaceError("The retained controller policy is unreadable.") from None
    if (config.get("policy_storage") != "controller" or config.get("demo") is not False
            or config_digest(config) != binding["policy_digest"]
            or config_digest(retained_config) != binding["policy_digest"]):
        raise WorkspaceError("Run configuration differs from the retained controller policy.")
    if _local_git(repo, "status", "--porcelain=v1", "--untracked-files=all"):
        raise WorkspaceError("Save pending repository changes before starting a bound run.")
    spec = _read_spec(repo, binding)
    target = _safe_path(repo / ".factory" / "worktrees" / run_id)
    if target.exists():
        raise WorkspaceError("This run already has a workspace; resume it instead.")
    client = GitHubClient(binding["repository"])
    identity = _identity(client.repository_info(), binding["repository"])
    if identity["repository_id"] != binding["repository_id"]:
        raise WorkspaceError("GitHub repository identity changed; refusing to use this binding.")
    expected = _sha(client.target_sha())
    base = fetch_main(repo, binding["repository"])
    if base != expected:
        raise WorkspaceError("Fetched main differs from GitHub's verified target; no workspace was created.")
    assert_no_factory_paths(repo, base)
    _check_context_tree(repo, base)
    _exclude_controller(repo)
    target.parent.mkdir(parents=True, exist_ok=True)
    _local_git(repo, "-c", f"core.hooksPath={os.devnull}", "-c", "submodule.recurse=false",
                   "worktree", "add", "-b", branch, str(target), base)
    _safe_path(target)
    _check_context(target, spec)
    # Never load policy from the candidate. Copy only the retained controller snapshot.
    _write_json(target / ".factory" / "project.json", config)
    spec_path = target / _SPEC
    if not spec_path.exists():
        spec_path.parent.mkdir(parents=True, exist_ok=True)
        spec_path.write_bytes(spec.encode("utf-8"))
    if not (target / "AGENTS.md").exists():
        (target / "AGENTS.md").write_text(_GUIDANCE, encoding="utf-8")
    return {"worktree_path": str(target), "branch": branch, "base_commit": base,
            "github": {**binding, "verified_target": base,
                       "verified_at": datetime.now(timezone.utc).isoformat()}}
