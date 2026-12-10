"""Metadata-only repair contracts. Every Git/subprocess/transport call is mocked."""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from local_factory import github_workspace as github, repair_workspace as repair, workspace
from local_factory.github_api import GitHubError
from local_factory.workspace import CandidateChangedError, WorkspaceError


PREVIOUS = "a" * 40
TARGET = "b" * 40
COMMIT = "c" * 40
BASE = "d" * 40
OLD_TREE = "1" * 40
TARGET_TREE = "2" * 40
TREE = "3" * 40
OTHER_TREE = "4" * 40
BLOB = "5" * 40
RUN = "012345abcdef"
CYCLE = "0123456789abcdef" * 2
BRANCH = "factory/" + RUN
REF = "refs/heads/" + BRANCH


class RepairWorkspaceTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.repo = Path(directory.name).resolve()
        self.config = workspace.default_config()
        self.config.update(policy_storage="controller", demo=False)
        (self.repo / ".factory").mkdir()
        self.policy = self.repo / ".factory/project.json"
        self.policy.write_text(json.dumps(self.config), encoding="utf-8")
        self.head, self.branch, self.index = PREVIOUS, BRANCH, OLD_TREE
        self.base = BASE
        self.replacements = ""
        self.status = self.unmerged = self.diff = ""
        self.others = "? .factory/project.json\0"
        self.ignored = ""
        self.flags = "H src/file.txt\0"
        self.names = {}
        self.index_names = "src/file.txt\0"
        self.trees = {oid: f"100644 blob {BLOB}\tsrc/file.txt\0"
                      for oid in (OLD_TREE, TARGET_TREE, TREE, OTHER_TREE)}
        self.commit_trees = {PREVIOUS: OLD_TREE, TARGET: TARGET_TREE, COMMIT: TREE}
        self.object_types = {oid: "commit" for oid in (PREVIOUS, TARGET, COMMIT, BASE)}
        self.object_types.update({oid: "tree" for oid in self.trees})
        self.actual_blob = BLOB
        self.parents = [PREVIOUS, TARGET]
        self.message = (f"Factory repair: Task\n\nFactory-Run: {RUN}\n"
                        f"Factory-Repair: {CYCLE}\nFactory-Tree: {TREE}\n")
        self.merge_status, self.merge_output = 0, TREE + "\n"
        self.marker_status = {True: 1, False: 1}
        self.process = self.mock("local_factory.repair_workspace.subprocess.run", side_effect=self.process_call)
        self.git = self.mock("local_factory.github_workspace._local_git", side_effect=self.local_git)
        self.commit_git = self.mock("local_factory.workspace._git", side_effect=self.commit_call)
        self.remote = self.mock("local_factory.github_workspace._remote",
                                side_effect=AssertionError("No transport permitted in this test"))
        self.client = self.mock("local_factory.github_workspace.GitHubClient",
                                side_effect=AssertionError("No API permitted"))
        self.token = self.mock("local_factory.github_workspace.read_token",
                               side_effect=AssertionError("No credential access permitted"))

    def mock(self, target, **kwargs):
        context = patch(target, **kwargs)
        result = context.start()
        self.addCleanup(context.stop)
        return result

    def local_git(self, repo, *args):
        self.assertEqual(repo, self.repo)
        if args == ("rev-parse", "--show-toplevel"):
            return str(repo)
        if args == ("for-each-ref", "--format=%(refname)", "refs/replace/"):
            return self.replacements
        if args == ("symbolic-ref", "--short", "HEAD"):
            return self.branch
        if args == ("rev-parse", "HEAD"):
            return self.head
        if args[0] == "cat-file":
            self.assertEqual(args[1], "-t")
            return self.object_types[args[2]]
        if args[0] == "rev-parse" and args[1].endswith("^{tree}"):
            return self.commit_trees[args[1][:-7]]
        if args[0] == "ls-tree":
            if "--name-only" in args:
                return self.names.get(args[-1], "src/file.txt\0")
            self.assertEqual(args[:-1], ("ls-tree", "-r", "-t", "-z"))
            return self.trees[args[-1]]
        if args == ("ls-files", "--cached", "-z"):
            return self.index_names
        if args == ("ls-files", "--others", "--exclude-standard", "-t", "-z"):
            return self.others
        if args == ("ls-files", "--others", "--ignored", "--exclude-standard", "-t", "-z"):
            return self.ignored
        if args == ("ls-files", "--unmerged", "-z"):
            return self.unmerged
        if args == ("ls-files", "-v", "-z"):
            return self.flags
        if args == ("status", "--porcelain=v1", "--untracked-files=all"):
            return self.status
        if args == ("write-tree",):
            return self.index
        if args == ("diff-files", "--no-ext-diff", "--no-textconv", "--ignore-submodules=none", "--raw", "--"):
            return self.diff
        if args == ("hash-object", "--no-filters", "--", "src/file.txt"):
            return self.actual_blob
        if args[0] == "merge-base":
            return self.base
        if args == ("read-tree", "--reset", "-u", TREE):
            self.index = TREE
            return ""
        if args[0] == "show":
            self.assertEqual(args[-1], self.head)
            return {"--format=%T": self.commit_trees[self.head],
                    "--format=%P": " ".join(self.parents), "--format=%B": self.message}[args[2]]
        if args == ("update-ref", "--no-deref", REF, COMMIT, PREVIOUS):
            self.head = COMMIT
            return ""
        raise AssertionError(f"Unexpected local Git call: {args}")

    def process_call(self, argv, **kwargs):
        self.assertEqual(kwargs["cwd"], self.repo)
        self.assertEqual(argv[0], "git")
        self.assertGreater(kwargs["timeout"], 0)
        self.assertFalse(kwargs["check"])
        if argv[1] == "merge-tree":
            self.assertEqual(argv[2:], ["--write-tree", "--messages", PREVIOUS, TARGET])
            return SimpleNamespace(returncode=self.merge_status, stdout=self.merge_output, stderr="private")
        if argv[1] == "grep":
            return SimpleNamespace(returncode=self.marker_status["--cached" in argv], stdout="", stderr="private")
        raise AssertionError(f"Unexpected subprocess: {argv}")

    def commit_call(self, repo, *args, **kwargs):
        self.assertEqual(repo, self.repo)
        self.assertIn("commit-tree", args)
        self.assertIn("env", kwargs)
        self.assertIn("input_text", kwargs)
        return COMMIT

    def compute(self):
        return repair.compute_reconciliation(self.repo, RUN, PREVIOUS, TARGET, self.config)

    def apply(self, previous_tree=OLD_TREE):
        return repair.apply_reconciliation(self.repo, RUN, PREVIOUS, TREE, previous_tree, self.config)

    def finalize(self, tree=TREE, target=TARGET, cycle=CYCLE):
        return repair.finalize_repair(self.repo, tree, RUN, cycle, "Repair\n task", PREVIOUS, target)

    def assert_no_writes(self):
        self.assertFalse(any(call.args[1] in {"read-tree", "update-ref", "add", "reset", "merge", "commit"}
                             for call in self.git.call_args_list))
        self.commit_git.assert_not_called()
        self.remote.assert_not_called()

    def test_compute_returns_journal_metadata_without_modifying_files_or_head(self):
        result = self.compute()
        self.assertEqual(result, {"tree": TREE, "conflicts": [], "previous_tree": OLD_TREE,
                                  "previous_commit": PREVIOUS, "target_sha": TARGET,
                                  "parents": [PREVIOUS, TARGET]})
        self.assertEqual(self.index, OLD_TREE)
        self.assertEqual(self.head, PREVIOUS)
        self.assert_no_writes()
        self.assertEqual(json.loads(self.policy.read_text()), self.config)

    def test_conflicted_tree_can_be_applied_without_unmerged_index(self):
        self.merge_status = 1
        self.merge_output = TREE + "\n\nCONFLICT (content): src/file.txt\n"
        result = repair.prepare_repair(self.repo, RUN, PREVIOUS, TARGET, self.config)
        self.assertEqual(result["conflicts"], ["CONFLICT (content): src/file.txt"])
        self.assertEqual(self.index, TREE)
        self.assertEqual(self.head, PREVIOUS)
        self.git.assert_any_call(self.repo, "read-tree", "--reset", "-u", TREE)
        self.commit_git.assert_not_called()

    def test_conflict_diagnostics_are_bounded(self):
        self.merge_status = 1
        self.merge_output = TREE + "\n" + ("x" * 1100 + "\n") * 250
        conflicts = self.compute()["conflicts"]
        self.assertEqual(len(conflicts), 200)
        self.assertTrue(all(len(line) == 1000 for line in conflicts))

    def test_malformed_merge_and_failure_status_never_apply(self):
        for status, output in ((2, TREE), (128, "private"), (0, "HEAD\n"),
                               (1, TREE + "\n"), (0, TREE + "\n" + "x" * 1_048_576)):
            with self.subTest(status=status, length=len(output)):
                self.merge_status, self.merge_output = status, output
                with self.assertRaises(WorkspaceError):
                    self.compute()
        self.assert_no_writes()

    def test_timeouts_and_os_errors_are_sanitized(self):
        for error in (OSError("secret"), subprocess.TimeoutExpired(["git", "secret"], 120)):
            with self.subTest(error=type(error).__name__):
                self.process.side_effect = error
                with self.assertRaises(WorkspaceError) as caught:
                    self.compute()
                self.assertNotIn("secret", str(caught.exception))
        self.assert_no_writes()

    def test_ancestor_and_equal_targets_keep_previous_tree_and_one_parent(self):
        self.base = TARGET
        result = self.compute()
        self.assertEqual(result["tree"], OLD_TREE)
        self.assertEqual(result["parents"], [PREVIOUS])
        self.assertEqual(repair.repair_parents(PREVIOUS, PREVIOUS, self.repo), [PREVIOUS])
        self.process.assert_not_called()

    def test_branch_head_and_clean_workspace_are_required(self):
        for field, value in (("branch", "main"), ("branch", "factory/aaaaaaaaaaaa"),
                             ("head", COMMIT), ("status", " M src/file.txt"),
                             ("status", "?? new.txt"), ("index", OTHER_TREE),
                             ("others", "? ignored.txt\0"), ("others", "?  .factory/file\0")):
            original = getattr(self, field)
            with self.subTest(field=field, value=value):
                setattr(self, field, value)
                with self.assertRaises(WorkspaceError):
                    self.compute()
                setattr(self, field, original)
        self.process.assert_not_called()
        self.assert_no_writes()

    def test_invalid_ids_fail_before_git(self):
        for run, previous, target in (("main", PREVIOUS, TARGET), ("../escape", PREVIOUS, TARGET),
                                      (RUN, "HEAD", TARGET), (RUN, PREVIOUS, "b" * 64)):
            with self.subTest(run=run, previous=previous, target=target):
                with self.assertRaises((WorkspaceError, GitHubError)):
                    repair.compute_reconciliation(self.repo, run, previous, target, self.config)
        self.git.assert_not_called()

    def test_root_and_symlink_parents_are_checked(self):
        for selected in (self.repo, self.repo / ".factory", self.repo / "src"):
            with self.subTest(path=selected), patch.object(Path, "is_symlink", autospec=True,
                                                         side_effect=lambda path: path == selected):
                with self.assertRaisesRegex(WorkspaceError, "symbolic links"):
                    self.compute()
        with patch.object(github, "_local_git", return_value=str(self.repo / "other")):
            with self.assertRaisesRegex(WorkspaceError, "root"):
                self.compute()
        self.assert_no_writes()

    def test_changed_controller_policy_blocks_compute_and_apply(self):
        self.policy.write_text(json.dumps({**self.config, "max_attempts": 19}), encoding="utf-8")
        for operation in (self.compute, self.apply):
            with self.subTest(operation=operation.__name__), self.assertRaisesRegex(WorkspaceError, "policy"):
                operation()
        self.assert_no_writes()

    def test_reserved_paths_in_each_commit_index_or_merged_tree_are_rejected(self):
        for oid in (PREVIOUS, TARGET, TREE):
            with self.subTest(oid=oid):
                self.names[oid] = ".FaCtOrY/project.json\0"
                with self.assertRaisesRegex(WorkspaceError, "reserved"):
                    self.compute()
                self.names.clear()
        self.index_names = ".factory/checkpoints.sqlite\0"
        with self.assertRaisesRegex(WorkspaceError, "reserved"):
            self.compute()
        self.assert_no_writes()

    def test_unsafe_modes_and_paths_are_rejected_before_apply(self):
        cases = [("120000", "blob", "link"), ("160000", "commit", "module")]
        cases += [("100644", "blob", name) for name in
                  (".factory/state", "docs/.git/config", "../escape", "/absolute", "C:/escape",
                   "dir\\file", ".FACTORY./state", "git~1/config", "NUL.txt", "trailing ")]
        for mode, kind, name in cases:
            with self.subTest(mode=mode, name=name):
                self.trees[TREE] = f"{mode} {kind} {BLOB}\t{name}\0"
                with self.assertRaises(WorkspaceError):
                    self.apply()
        self.assert_no_writes()

    def test_apply_is_idempotent_and_never_resets_an_already_applied_tree(self):
        self.apply()
        self.apply()
        writes = [call for call in self.git.call_args_list if call.args[1] == "read-tree"]
        self.assertEqual(len(writes), 1)
        self.assertEqual(self.head, PREVIOUS)
        self.commit_git.assert_not_called()

    def ignored_artifact(self, name="src/__pycache__/file.cpython-313.pyc"):
        path = self.repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"inert compileall artifact")
        self.ignored += f"? {name}\0"
        return path

    def test_ignored_caches_survive_compute_apply_retry_and_finalize(self):
        artifact = self.ignored_artifact()
        # Directory entries are not file obstructions: source and caches coexist.
        for tree in self.trees:
            self.trees[tree] = f"040000 tree {OTHER_TREE}\tsrc\0" + self.trees[tree]
        receipt = self.compute()
        self.assertEqual(receipt["tree"], TREE)
        self.assert_no_writes()
        self.apply()
        self.apply()
        # Evaluation can create more ignored files after the candidate is applied.
        later = self.ignored_artifact("src/__pycache__/checks.cpython-313.pyc")
        self.assertEqual(self.finalize(), COMMIT)
        for path in (artifact, later):
            self.assertEqual(path.read_bytes(), b"inert compileall artifact")
        self.assertEqual(sum(call.args[1] == "read-tree" for call in self.git.call_args_list), 1)

    def test_ignored_collisions_check_merge_output_and_planned_apply_tree(self):
        artifact = self.ignored_artifact()
        incoming = ("src/__pycache__/file.cpython-313.pyc",
                    "SRC/__PYCACHE__/FILE.CPYTHON-313.PYC",
                    "src/__pycache__", "SRC/__PYCACHE__",
                    "src/__pycache__/file.cpython-313.pyc/child.txt",
                    "SRC/__PYCACHE__/FILE.CPYTHON-313.PYC/child.txt")
        for name in incoming:
            with self.subTest(name=name):
                self.trees[TREE] = f"100644 blob {BLOB}\t{name}\0"
                calls_before = self.process.call_count
                with self.assertRaisesRegex(WorkspaceError, "collides"):
                    self.compute()
                # The artifact doesn't obstruct the old tree, only merge output.
                self.assertEqual(self.process.call_count, calls_before + 1)
                with self.assertRaisesRegex(WorkspaceError, "collides"):
                    self.apply()
                self.assertEqual(self.index, OLD_TREE)
                self.assertEqual(artifact.read_bytes(), b"inert compileall artifact")
        self.assert_no_writes()

    def test_apply_rechecks_ignored_artifacts_created_after_compute(self):
        name = "src/__pycache__/new.cpython-313.pyc"
        self.trees[TREE] += f"100644 blob {BLOB}\t{name}\0"
        self.assertEqual(self.compute()["tree"], TREE)
        artifact = self.ignored_artifact(name)
        with self.assertRaisesRegex(WorkspaceError, "collides"):
            self.apply()
        self.assertEqual(artifact.read_bytes(), b"inert compileall artifact")
        self.assert_no_writes()

    def test_ignored_files_can_share_incoming_directory_and_filename_prefix(self):
        self.ignored_artifact()
        self.trees[TREE] += (f"040000 tree {OTHER_TREE}\tsrc/__pycache__\0"
                             f"100644 blob {BLOB}\tsrc/__pycache__/file.cpython-313.pyc.source\0")
        self.assertEqual(self.compute()["tree"], TREE)
        self.apply()
        self.assertEqual(self.index, TREE)

    def test_nonignored_cache_remains_blocked_at_every_phase(self):
        artifact = self.ignored_artifact()
        self.others += self.ignored
        self.ignored = ""
        for operation in (self.compute, self.apply):
            with self.subTest(operation=operation.__name__), self.assertRaisesRegex(WorkspaceError, "nonignored"):
                operation()
        self.index = TREE
        with self.assertRaisesRegex(WorkspaceError, "nonignored"):
            self.finalize()
        self.assertTrue(artifact.is_file())
        self.assert_no_writes()

    def test_ignored_symlinks_and_symlink_parents_are_rejected(self):
        artifact = self.ignored_artifact()
        for selected in (artifact, artifact.parent):
            with self.subTest(path=selected), patch.object(Path, "is_symlink", autospec=True,
                                                         side_effect=lambda path: path == selected):
                for operation in (self.compute, self.apply):
                    with self.assertRaisesRegex(WorkspaceError, "symbolic links"):
                        operation()
                self.index = TREE
                with self.assertRaisesRegex(WorkspaceError, "symbolic links"):
                    self.finalize()
                self.index = OLD_TREE
        self.assert_no_writes()

    def test_ignored_unsafe_missing_and_nonregular_paths_are_rejected(self):
        (self.repo / "ignored-directory").mkdir()
        for name in ("../outside", "dir\\file", ".git/cache", "NUL.txt", "trailing ",
                     "missing.pyc", "ignored-directory"):
            self.ignored = f"? {name}\0"
            for operation in (self.compute, self.apply):
                with self.subTest(name=name, operation=operation.__name__), self.assertRaises(WorkspaceError):
                    operation()
        self.assert_no_writes()

    def test_apply_refuses_changed_receipt_partial_application_and_worker_edits(self):
        with self.assertRaisesRegex(WorkspaceError, "previous tree"):
            self.apply(previous_tree=OTHER_TREE)
        for index in (OLD_TREE, TREE):
            self.index = index
            for field, value in (("diff", "modified"), ("actual_blob", "6" * 40),
                                 ("unmerged", "stage 1 entry"), ("flags", "S src/file.txt\0"),
                                 ("flags", "h src/file.txt\0"), ("others", "? worker.txt\0")):
                original = getattr(self, field)
                with self.subTest(index=index, field=field):
                    setattr(self, field, value)
                    with self.assertRaises(WorkspaceError):
                        self.apply()
                    setattr(self, field, original)
        self.index = OTHER_TREE
        with self.assertRaises(CandidateChangedError):
            self.apply()
        self.assert_no_writes()

    def test_finalize_creates_ordered_parents_trailers_and_feature_ref_cas_only(self):
        self.index = TREE
        self.assertEqual(self.finalize(), COMMIT)
        call = self.commit_git.call_args
        self.assertEqual(call.args[-6:], ("commit-tree", TREE, "-p", PREVIOUS, "-p", TARGET))
        self.assertEqual(call.kwargs["input_text"], self.message.replace("Task", "Repair task"))
        self.git.assert_any_call(self.repo, "update-ref", "--no-deref", REF, COMMIT, PREVIOUS)
        self.assertFalse(any(call.args[1] in {"log", "reset", "add", "merge", "read-tree"}
                             for call in self.git.call_args_list))
        self.remote.assert_not_called()

    def test_finalize_retry_requires_exact_head_cycle_tree_and_ordered_parents(self):
        self.index, self.head = TREE, COMMIT
        self.assertEqual(self.finalize(), COMMIT)
        self.assert_no_writes()
        for field, value in (("message", self.message.replace(CYCLE, "f" * 32)),
                             ("message", self.message.replace(RUN, "aaaaaaaaaaaa")),
                             ("message", self.message.replace(TREE, OTHER_TREE)),
                             ("message", self.message + "Factory-Repair: " + CYCLE + "\n"),
                             ("parents", [TARGET, PREVIOUS]), ("parents", [PREVIOUS])):
            original = getattr(self, field)
            with self.subTest(field=field, value=value):
                setattr(self, field, value)
                with self.assertRaisesRegex(WorkspaceError, "receipt"):
                    self.finalize()
                setattr(self, field, original)
        self.commit_trees[COMMIT] = OTHER_TREE
        with self.assertRaisesRegex(WorkspaceError, "receipt"):
            self.finalize()
        self.assert_no_writes()
        self.assertFalse(any(call.args[1] == "log" for call in self.git.call_args_list))

    def test_finalize_blocks_index_edits_worktree_edits_and_noop(self):
        with self.assertRaises(CandidateChangedError):
            self.finalize()
        self.index, self.diff = TREE, "modified"
        with self.assertRaises(CandidateChangedError):
            self.finalize()
        self.index, self.diff, self.base = OLD_TREE, "", TARGET
        with self.assertRaisesRegex(WorkspaceError, "no changes"):
            self.finalize(tree=OLD_TREE)
        self.assert_no_writes()

    def test_same_tree_with_new_target_still_records_merge_parent(self):
        self.assertEqual(self.finalize(tree=OLD_TREE), COMMIT)
        self.assertEqual(self.commit_git.call_args.args[-4:], ("-p", PREVIOUS, "-p", TARGET))

    def test_ancestor_target_with_changed_tree_creates_single_parent(self):
        self.index, self.base = TREE, TARGET
        self.finalize()
        args = self.commit_git.call_args.args
        self.assertEqual(args.count("-p"), 1)
        self.assertEqual(args[-2:], ("-p", PREVIOUS))

    def test_invalid_cycle_and_non_feature_finalize_fail_without_writes(self):
        for cycle in ("bad", "a" * 31, "A" * 32, None):
            with self.subTest(cycle=cycle), self.assertRaises(WorkspaceError):
                self.finalize(cycle=cycle)
        self.git.assert_not_called()
        self.branch = "main"
        with self.assertRaisesRegex(WorkspaceError, "factory branch"):
            self.finalize()
        self.assert_no_writes()

    def test_conflict_guard_checks_index_and_worktree_and_ignores_plain_separators(self):
        repair.assert_resolved(self.repo)
        calls = [call.args[0] for call in self.process.call_args_list]
        self.assertEqual(len(calls), 2)
        self.assertIn("--cached", calls[0])
        self.assertNotIn("--cached", calls[1])
        for argv in calls:
            self.assertIn(r"^(<<<<<<< |>>>>>>> )", argv)
            self.assertIn("-I", argv)
            self.assertNotIn("=======", " ".join(argv))
        for cached in (True, False):
            with self.subTest(cached=cached):
                self.marker_status[cached] = 0
                with self.assertRaisesRegex(WorkspaceError, "markers"):
                    repair.assert_resolved(self.repo)
                self.marker_status[cached] = 1
        self.unmerged = "unmerged"
        with self.assertRaisesRegex(WorkspaceError, "unmerged"):
            repair.assert_resolved(self.repo)

    def test_finalize_integrates_marker_guard_and_grep_errors_fail_closed(self):
        self.index = TREE
        for status in (0, 2, 128):
            with self.subTest(status=status):
                self.marker_status[True] = status
                with self.assertRaises(WorkspaceError):
                    self.finalize()
        self.assert_no_writes()

    def test_cas_failure_never_resets_or_retries(self):
        self.index = TREE
        original = self.local_git

        def fail_cas(repo, *args):
            if args[0] == "update-ref":
                raise WorkspaceError("CAS failed")
            return original(repo, *args)

        self.git.side_effect = fail_cas
        with self.assertRaisesRegex(WorkspaceError, "CAS"):
            self.finalize()
        self.assertEqual(self.commit_git.call_count, 1)
        self.assertEqual(sum(call.args[1] == "update-ref" for call in self.git.call_args_list), 1)
        self.assertEqual(self.head, PREVIOUS)

    def test_branch_switch_after_commit_creation_never_updates_main(self):
        self.index = TREE

        def switch(repo, *args, **kwargs):
            self.branch = "main"
            return COMMIT

        self.commit_git.side_effect = switch
        with self.assertRaisesRegex(WorkspaceError, "factory branch"):
            self.finalize()
        self.assertFalse(any(call.args[1] == "update-ref" for call in self.git.call_args_list))

    def test_merge_and_commit_subprocess_environment_is_sanitized(self):
        inherited = {"GIT_DIR": "wrong", "GIT_INDEX_FILE": "wrong",
                     "GIT_CONFIG_COUNT": "999", "GIT_TRACE": "private"}
        with patch.object(github, "os", SimpleNamespace(environ=inherited, devnull=os.devnull)):
            self.compute()
            self.index = TREE
            self.finalize()
        for call in (self.process.call_args_list[0], self.commit_git.call_args):
            env = call.kwargs["env"]
            self.assertNotIn("GIT_DIR", env)
            self.assertNotIn("GIT_INDEX_FILE", env)
            self.assertNotIn("GIT_TRACE", env)
            settings = {env[f"GIT_CONFIG_KEY_{i}"]: env[f"GIT_CONFIG_VALUE_{i}"]
                        for i in range(int(env["GIT_CONFIG_COUNT"]))}
            self.assertEqual(settings["core.hooksPath"], os.devnull)
            self.assertEqual(settings["core.fsmonitor"], "false")

    def test_replacement_objects_cannot_falsify_tree_or_ancestry_checks(self):
        self.replacements = "refs/replace/" + PREVIOUS
        for operation in (self.compute, self.apply, self.finalize, self.publish):
            with self.subTest(operation=operation.__name__), self.assertRaisesRegex(WorkspaceError, "replacement"):
                operation()
        self.assert_no_writes()

    def publish(self, commit=COMMIT, expected=PREVIOUS, branch=BRANCH):
        return repair.update_published_branch(self.repo, "owner/product", branch, commit, expected)

    def test_publication_requires_strict_fast_forward_and_exact_lease(self):
        self.base = PREVIOUS
        self.remote.side_effect = None
        self.remote.return_value = f"To https://github.com/owner/product.git\n \t{COMMIT}:{REF}\ta..c\nDone"
        self.publish()
        args = self.remote.call_args.args[1]
        self.assertEqual(args[-3:], ("--", "https://github.com/owner/product.git", f"{COMMIT}:{REF}"))
        self.assertIn(f"--force-with-lease={REF}:{PREVIOUS}", args)
        self.assertNotIn("--force", args)
        self.assertNotIn("refs/heads/main", " ".join(args))
        self.assertEqual(self.remote.call_count, 1)
        self.commit_git.assert_not_called()

    def test_publication_accepts_transport_stripped_fast_forward_status(self):
        self.base = PREVIOUS
        self.remote.side_effect = None
        self.remote.return_value = f" \t{COMMIT}:{REF}\ta..c\n".strip()
        self.publish()

    def test_publication_refuses_non_ff_noop_reserved_paths_and_invalid_input(self):
        for commit, expected, branch in ((COMMIT, PREVIOUS, BRANCH), (PREVIOUS, PREVIOUS, BRANCH),
                                         (COMMIT, PREVIOUS, "main"), ("HEAD", PREVIOUS, BRANCH)):
            with self.subTest(commit=commit, expected=expected, branch=branch):
                with self.assertRaises((WorkspaceError, GitHubError)):
                    self.publish(commit, expected, branch)
        self.base = PREVIOUS
        self.names[COMMIT] = ".factory/project.json\0"
        with self.assertRaisesRegex(WorkspaceError, "reserved"):
            self.publish()
        self.remote.assert_not_called()

    def test_publication_rejects_other_statuses_wrong_ref_and_multiple_updates(self):
        self.base = PREVIOUS
        self.remote.side_effect = None
        lines = [f"{flag}\t{COMMIT}:{REF}\tsummary" for flag in ("=", "*", "+", "!", "-")]
        lines += [f" \t{COMMIT}:refs/heads/main\tsummary", f" \t{TARGET}:{REF}\tsummary", "",
                  f" \t{COMMIT}:{REF}\tsummary\n \t{COMMIT}:{REF}\tsummary"]
        for output in lines:
            with self.subTest(output=output):
                self.remote.return_value = output
                with self.assertRaisesRegex(WorkspaceError, "not confirmed"):
                    self.publish()
        self.assertEqual(self.remote.call_count, len(lines))


if __name__ == "__main__":
    unittest.main()
