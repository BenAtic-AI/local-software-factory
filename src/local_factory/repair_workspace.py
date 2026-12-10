"""Explicit, caller-authorized repair of an existing factory feature branch.

Persist compute_reconciliation's receipt before apply_reconciliation. Neither
operation moves a ref; partially applied or subsequently edited candidates are
never reset on retry. The caller owns human authorization, policy revalidation
before finalization, approval, and the pending-publication journal. No API calls
or remote-head adoption occur here. Use one controller per worktree.
"""

from __future__ import annotations

from pathlib import Path
import re
import stat
import subprocess

from . import github_workspace as github, workspace
from .github_api import validate_branch, validate_repository
from .workspace import CandidateChangedError, WorkspaceError


_MARKERS = r"^(<<<<<<< |>>>>>>> )"


def _branch(run_id: str) -> str:
    return validate_branch("factory/" + run_id if isinstance(run_id, str) else "")


def _root(repo: Path) -> Path:
    repo = github._root(repo)
    # Replacement objects can falsify both ancestry and the tree being inspected.
    if github._local_git(repo, "for-each-ref", "--format=%(refname)", "refs/replace/"):
        raise WorkspaceError("Repair does not accept Git replacement objects.")
    return repo


def _object(repo: Path, oid: str, kind: str) -> str:
    oid = github._sha(oid)
    if github._local_git(repo, "cat-file", "-t", oid) != kind:
        raise WorkspaceError(f"Repair requires an exact {kind} object.")
    return oid


def _head(repo: Path, branch: str) -> str:
    if github._local_git(repo, "symbolic-ref", "--short", "HEAD") != branch:
        raise WorkspaceError("Repair requires the original run's factory branch.")
    return github._sha(github._local_git(repo, "rev-parse", "HEAD"))


def _previous(repo: Path, branch: str, previous: str) -> None:
    if _head(repo, branch) != previous:
        raise WorkspaceError("Repair HEAD changed; external commits cannot be adopted.")


def _policy(repo: Path, previous: str, config: dict) -> None:
    workspace.validate_config(config)
    if config.get("policy_storage") != "controller" or config.get("demo") is not False:
        raise WorkspaceError("Repair requires the retained controller policy.")
    github._safe_path(repo / ".factory" / "project.json")
    workspace.assert_policy_unchanged(repo, previous, config)


def _path(repo: Path, name: str) -> None:
    parts = name.split("/")
    if (not name or "\\" in name or any(ord(c) < 32 for c in name)
            or any(not part or part in {".", ".."} or ":" in part
                   or part.endswith((".", " "))
                   or part.casefold() in {".git", ".factory"}
                   or re.fullmatch(r".*~[0-9]+", part)
                   or re.fullmatch(r"(?i)(con|prn|aux|nul|com[1-9]|lpt[1-9])(\..*)?", part)
                   for part in parts)):
        raise WorkspaceError("Repair tree contains an unsafe or reserved path.")
    github._safe_path(repo / name)


def _safe_tree(repo: Path, tree: str) -> list[tuple[str, str]]:
    tree = _object(repo, tree, "tree")
    github.assert_no_factory_paths(repo, tree)
    files = []
    for entry in github._local_git(repo, "ls-tree", "-r", "-t", "-z", tree).split("\0"):
        if not entry:
            continue
        try:
            metadata, name = entry.split("\t", 1)
            mode, kind, oid = metadata.split()
        except ValueError:
            raise WorkspaceError("Malformed repair tree entry.") from None
        _path(repo, name)
        github._sha(oid)
        if (mode, kind) == ("040000", "tree"):
            continue
        if (mode, kind) not in {("100644", "blob"), ("100755", "blob")}:
            raise WorkspaceError("Repair does not materialize symbolic links or submodules.")
        files.append((name, oid))
    return files


def _no_untracked(repo: Path, files: list[tuple[str, str]]) -> None:
    """Preserve harmless ignored regular files, never overwrite untracked data.

    Compare against tracked FILES, not directories: caches may share a directory
    with source files. Exact and ancestor/descendant collisions are casefolded.
    Ignored links, nonregular objects and unsafe paths fail closed.
    """
    github._safe_path(repo / ".factory")
    materialized = {name.casefold() for name, _ in files}
    for ignored in (False, True):
        # The tag preserves leading whitespace through _local_git's strip().
        options = ("--ignored",) if ignored else ()
        names = github._local_git(repo, "ls-files", "--others", *options, "--exclude-standard", "-t", "-z")
        for entry in filter(None, names.split("\0")):
            if not entry.startswith("? "):
                raise WorkspaceError("Malformed untracked repair path.")
            name = entry[2:]
            folded = name.casefold()
            if any(folded == tracked or folded.startswith(tracked + "/")
                   or tracked.startswith(folded + "/") for tracked in materialized):
                raise WorkspaceError("Untracked path collides with a materialized repair file.")
            controller = name.startswith(".factory/")
            if not ignored and not controller:
                raise WorkspaceError("Repair requires no nonignored untracked files outside controller state.")
            if controller:
                _path(repo / ".factory", name[len(".factory/"):])
            else:
                _path(repo, name)
            try:
                regular = stat.S_ISREG((repo / name).lstat().st_mode)
            except OSError:
                raise WorkspaceError("Cannot inspect an untracked repair path.") from None
            if not regular:
                raise WorkspaceError("Untracked repair artifacts must be regular files.")


def _index_tree(repo: Path) -> str:
    if github._local_git(repo, "ls-files", "--unmerged", "-z"):
        raise WorkspaceError("Resolve unmerged index entries before repairing.")
    # Do not let assume-unchanged / skip-worktree hide modifications or modes.
    flags = github._local_git(repo, "ls-files", "-v", "-z")
    if any(entry and not entry.startswith("H ") for entry in flags.split("\0")):
        raise WorkspaceError("Repair requires ordinary tracked index entries.")
    return _object(repo, github._local_git(repo, "write-tree"), "tree")


def _exact_worktree(repo: Path, tree: str, planned_tree: str | None = None) -> None:
    files = _safe_tree(repo, tree)
    planned = _safe_tree(repo, planned_tree) if planned_tree is not None and planned_tree != tree else []
    _no_untracked(repo, files + planned)
    if github._local_git(repo, "diff-files", "--no-ext-diff", "--no-textconv",
                         "--ignore-submodules=none", "--raw", "--"):
        raise CandidateChangedError("Repair worktree differs from its index.")
    # Read-only hashing also catches stale index stat caches. No filters execute.
    # Deliberately fail closed on line-ending/filter-transformed checkouts.
    for name, oid in files:
        if github._local_git(repo, "hash-object", "--no-filters", "--", name) != oid:
            raise CandidateChangedError("Repair worktree bytes differ from its index.")


def _parents(repo: Path, previous: str, target: str) -> list[str]:
    if previous == target:
        return [previous]
    base = github._sha(github._local_git(repo, "merge-base", previous, target))
    return [previous] if base == target else [previous, target]


def repair_parents(previous_commit: str, target_sha: str, repo: Path) -> list[str]:
    """Return ordered parents; an already incorporated target needs no second parent."""
    repo = _root(repo)
    previous = _object(repo, previous_commit, "commit")
    target = _object(repo, target_sha, "commit")
    return _parents(repo, previous, target)


def _result(repo: Path, *args: str) -> tuple[int, str]:
    """The two plumbing commands here have meaningful exit status 1."""
    try:
        result = subprocess.run(["git", *args], cwd=repo,
                                env=github._transport_environment(), text=True,
                                encoding="utf-8", errors="replace", capture_output=True,
                                timeout=120, check=False)
    except (OSError, subprocess.TimeoutExpired):
        raise WorkspaceError("Repair Git operation unavailable or timed out.") from None
    if result.returncode not in (0, 1):
        raise WorkspaceError("Repair Git operation failed; inspect local state before retrying.")
    return result.returncode, result.stdout


def compute_reconciliation(worktree: Path, run_id: str, previous_commit: str,
                           target_sha: str, config: dict) -> dict:
    """Compute a journalable tree without staging files or changing files/HEAD."""
    branch = _branch(run_id)
    previous, target = github._sha(previous_commit), github._sha(target_sha)
    repo = _root(worktree)
    _object(repo, previous, "commit")
    _object(repo, target, "commit")
    _previous(repo, branch, previous)
    _policy(repo, previous, config)
    for commit in (previous, target):
        github.assert_no_factory_paths(repo, commit)
    previous_tree = github._sha(github._local_git(repo, "rev-parse", previous + "^{tree}"))
    _safe_tree(repo, previous_tree)
    target_tree = github._sha(github._local_git(repo, "rev-parse", target + "^{tree}"))
    _safe_tree(repo, target_tree)
    if github._local_git(repo, "status", "--porcelain=v1", "--untracked-files=all"):
        raise WorkspaceError("Repair requires a clean tracked and untracked workspace.")
    if _index_tree(repo) != previous_tree:
        raise WorkspaceError("Repair index differs from the previous commit.")
    _exact_worktree(repo, previous_tree)
    parents = _parents(repo, previous, target)
    tree, conflicts = previous_tree, []
    if len(parents) == 2:
        status, output = _result(repo, "merge-tree", "--write-tree", "--messages", previous, target)
        if len(output) > 1_048_576:
            raise WorkspaceError("Repair merge diagnostics exceed the safe limit.")
        first, _, rest = output.partition("\n")
        tree = github._sha(first.strip())
        if status == 1:
            conflicts = [line[:1000] for line in rest.splitlines() if line.strip()][:200]
            if not conflicts:
                raise WorkspaceError("Conflicted merge returned no diagnostics.")
    _no_untracked(repo, _safe_tree(repo, tree))
    return {"tree": tree, "conflicts": conflicts, "previous_tree": previous_tree,
            "previous_commit": previous, "target_sha": target, "parents": parents}


def apply_reconciliation(worktree: Path, run_id: str, previous_commit: str,
                         tree: str, previous_tree: str, config: dict) -> None:
    """Apply a persisted receipt, or accept its exact already-applied state only."""
    branch = _branch(run_id)
    previous, tree, previous_tree = map(github._sha, (previous_commit, tree, previous_tree))
    repo = _root(worktree)
    _object(repo, previous, "commit")
    _previous(repo, branch, previous)
    _policy(repo, previous, config)
    if github._local_git(repo, "rev-parse", previous + "^{tree}") != previous_tree:
        raise WorkspaceError("Repair receipt has a different previous tree.")
    _safe_tree(repo, previous_tree)
    _safe_tree(repo, tree)
    current = _index_tree(repo)
    if current not in (previous_tree, tree):
        raise CandidateChangedError("Unexpected repair index; preserve edits and inspect the journal.")
    _exact_worktree(repo, current, planned_tree=tree)
    _previous(repo, branch, previous)
    if current != tree:
        github._local_git(repo, "read-tree", "--reset", "-u", tree)


def prepare_repair(worktree: Path, run_id: str, previous_commit: str,
                   target_sha: str, config: dict) -> dict:
    """Convenience wrapper; crash-safe controllers should use the split interface."""
    receipt = compute_reconciliation(worktree, run_id, previous_commit, target_sha, config)
    apply_reconciliation(worktree, run_id, previous_commit, receipt["tree"], receipt["previous_tree"], config)
    return receipt


def assert_resolved(worktree: Path) -> None:
    """Check staged and working tracked text; separator-only lines are not markers."""
    repo = _root(worktree)
    if github._local_git(repo, "ls-files", "--unmerged", "-z"):
        raise WorkspaceError("Repair still has unmerged index entries.")
    for options in (("--cached",), ()):
        status, _ = _result(repo, "grep", *options, "-n", "-I", "-E", _MARKERS, "--")
        if status == 0:
            raise WorkspaceError("Repair still contains unresolved conflict markers.")


def _receipt_matches(repo: Path, head: str, tree: str, parents: list[str],
                     run_id: str, cycle_id: str) -> bool:
    if github._local_git(repo, "show", "-s", "--format=%T", head) != tree:
        return False
    if github._local_git(repo, "show", "-s", "--format=%P", head).split() != parents:
        return False
    message = github._local_git(repo, "show", "-s", "--format=%B", head)
    trailers = message.strip().split("\n\n")[-1].splitlines()
    return trailers == [f"Factory-Run: {run_id}", f"Factory-Repair: {cycle_id}", f"Factory-Tree: {tree}"]


def finalize_repair(worktree: Path, approved_tree: str, run_id: str, cycle_id: str,
                    task: str, previous_commit: str, target_sha: str) -> str:
    """Commit only the approved index; never stage, reset, search history or adopt HEAD.

    The caller must revalidate its retained policy and approval immediately before
    this call. A retry recognizes only HEAD's exact cycle/tree/ordered-parent receipt.
    """
    branch = _branch(run_id)
    if not isinstance(cycle_id, str) or not re.fullmatch(r"[a-f0-9]{32}", cycle_id):
        raise WorkspaceError("Repair cycle must be 32 lowercase hexadecimal characters.")
    if not isinstance(task, str) or "\x00" in task:
        raise WorkspaceError("Repair task must be text without NUL characters.")
    tree, previous, target = map(github._sha, (approved_tree, previous_commit, target_sha))
    repo = _root(worktree)
    _object(repo, previous, "commit")
    _object(repo, target, "commit")
    head = _head(repo, branch)
    for commit in (previous, target):
        github.assert_no_factory_paths(repo, commit)
    parents = _parents(repo, previous, target)
    _safe_tree(repo, tree)
    if _index_tree(repo) != tree:
        raise CandidateChangedError("Repair candidate changed after approval.")
    _exact_worktree(repo, tree)
    assert_resolved(repo)
    if len(parents) == 1 and github._local_git(repo, "rev-parse", previous + "^{tree}") == tree:
        raise WorkspaceError("Repair has no changes and the target is already incorporated.")
    if head != previous:
        if _receipt_matches(repo, head, tree, parents, run_id, cycle_id):
            _previous(repo, branch, head)
            return head
        raise WorkspaceError("Repair HEAD is not this cycle's exact finalization receipt.")
    title = " ".join(task.split())[:160] or "Repair work item"
    message = (f"Factory repair: {title}\n\nFactory-Run: {run_id}\n"
               f"Factory-Repair: {cycle_id}\nFactory-Tree: {tree}\n")
    args = ["-c", "user.name=Local Software Factory", "-c", "user.email=factory@localhost",
            "-c", "commit.gpgSign=false", "commit-tree", tree]
    for parent in parents:
        args.extend(("-p", parent))
    try:
        commit = github._sha(workspace._git(repo, *args, input_text=message,
                                            env=github._transport_environment()))
    except WorkspaceError:
        raise WorkspaceError("Repair commit creation failed; inspect local state before retrying.") from None
    _previous(repo, branch, previous)
    # Name the ref so even a concurrent symbolic-HEAD switch cannot update main.
    github._local_git(repo, "update-ref", "--no-deref", "refs/heads/" + branch, commit, previous)
    return commit


def update_published_branch(repo: Path, repository: str, branch: str,
                            commit: str, expected_head: str) -> None:
    """Update one existing feature ref. Lease is CAS, never permission to rewrite.

    Strict ancestry is proved locally first. The caller must persist its pending
    publication journal before this call and observe remote state after ambiguity.
    """
    repository, branch = validate_repository(repository), validate_branch(branch)
    commit, expected = github._sha(commit), github._sha(expected_head)
    repo = _root(repo)
    _object(repo, commit, "commit")
    _object(repo, expected, "commit")
    if commit == expected or github._local_git(repo, "merge-base", expected, commit) != expected:
        raise WorkspaceError("Publication repair requires a strict fast-forward from the expected head.")
    github.assert_no_factory_paths(repo, expected)
    github.assert_no_factory_paths(repo, commit)
    ref = "refs/heads/" + branch
    refspec = f"{commit}:{ref}"
    output = github._remote(repo, ("push", "--porcelain", "--no-verify", "--no-follow-tags",
                                  "--recurse-submodules=no", f"--force-with-lease={ref}:{expected}",
                                  "--", f"https://github.com/{repository}.git", refspec))
    # _remote strips outer whitespace, including BOTH the space status and tab
    # when the fast-forward status is the first line (without a "To" header).
    if output.startswith(refspec + "\t"):
        output = " \t" + output
    statuses = [line.split("\t") for line in output.splitlines() if "\t" in line]
    if len(statuses) != 1 or len(statuses[0]) != 3 or statuses[0][:2] != [" ", refspec]:
        raise WorkspaceError("Feature branch update was not confirmed; observe remote state before retrying.")
