from __future__ import annotations

import json
from pathlib import Path
import subprocess
import tempfile
import unittest

from local_factory.workspace import (
    WorkspaceError, assert_policy_unchanged, candidate_tree, create_workspace,
    diff_text, finalize, load_config, setup_repo,
)


def git(repo: Path, *args: str) -> str:
    return subprocess.check_output(["git", *args], cwd=repo, text=True).strip()


class WorkspaceContractTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.repo = Path(self.temp.name) / "project"
        self.config = setup_repo(self.repo, "# Specification\nNormalize customer email.", demo=True)

    def workspace(self, run_id="run-001"):
        info = create_workspace(self.repo, run_id)
        return Path(info["worktree_path"]), info

    def test_setup_commits_context_and_keeps_runtime_state_untracked(self):
        self.assertEqual(load_config(self.repo), self.config)
        self.assertEqual(git(self.repo, "status", "--porcelain"), "")
        runtime = self.repo / ".factory" / "state"
        runtime.mkdir()
        (runtime / "checkpoints.sqlite").write_bytes(b"local-only")
        self.assertEqual(git(self.repo, "status", "--porcelain"), "")
        tracked = git(self.repo, "ls-files")
        self.assertIn(".factory/project.json", tracked)
        self.assertIn("docs/project/spec.md", tracked)
        self.assertNotIn("checkpoints.sqlite", tracked)

    def test_setup_never_overwrites_existing_content(self):
        protected = Path(self.temp.name) / "existing"
        protected.mkdir()
        (protected / "important.txt").write_text("keep me")
        with self.assertRaises(WorkspaceError):
            setup_repo(protected, "New spec")
        self.assertEqual((protected / "important.txt").read_text(), "keep me")
        self.assertFalse((protected / ".git").exists())

    def test_worktree_is_isolated_and_includes_new_files_in_review(self):
        base = git(self.repo, "rev-parse", "HEAD")
        worktree, info = self.workspace()
        (worktree / "new_feature.py").write_text("ANSWER = 42\n")
        (worktree / "README.md").unlink()
        diff = diff_text(worktree, info["base_commit"])
        self.assertIn("new_feature.py", diff)
        self.assertIn("deleted file mode", diff)
        self.assertFalse((self.repo / "new_feature.py").exists())
        self.assertTrue((self.repo / "README.md").exists())
        self.assertEqual(git(self.repo, "rev-parse", "HEAD"), base)

    def test_dirty_repository_cannot_start_a_run(self):
        (self.repo / "README.md").write_text("uncommitted change")
        with self.assertRaisesRegex(WorkspaceError, "pending repository changes"):
            self.workspace()

    def test_parent_repository_and_unsafe_ids_are_rejected(self):
        with self.assertRaisesRegex(WorkspaceError, "repository root"):
            create_workspace(self.repo / "docs", "run-001")
        with self.assertRaises(WorkspaceError):
            create_workspace(self.repo, "../../outside")

    def test_policy_change_cannot_pass_the_run_gate(self):
        worktree, info = self.workspace()
        assert_policy_unchanged(worktree, info["base_commit"])
        path = worktree / ".factory" / "project.json"
        config = json.loads(path.read_text())
        config["commands"] = []
        path.write_text(json.dumps(config))
        with self.assertRaisesRegex(WorkspaceError, "changed .factory/project.json"):
            assert_policy_unchanged(worktree, info["base_commit"])

    def test_stale_approval_cannot_create_a_commit(self):
        worktree, _ = self.workspace()
        (worktree / "feature.py").write_text("value = 1\n")
        approved = candidate_tree(worktree)
        head = git(worktree, "rev-parse", "HEAD")
        (worktree / "feature.py").write_text("value = 2\n")
        with self.assertRaisesRegex(WorkspaceError, "changed after review"):
            finalize(worktree, approved, "run-001", "Add a feature")
        self.assertEqual(git(worktree, "rev-parse", "HEAD"), head)

    def test_finalization_is_exact_idempotent_and_does_not_merge(self):
        original_head = git(self.repo, "rev-parse", "HEAD")
        worktree, _ = self.workspace()
        (worktree / "feature.py").write_text("value = 1\n")
        approved = candidate_tree(worktree)
        first = finalize(worktree, approved, "run-001", "Add a feature")
        second = finalize(worktree, approved, "run-001", "Add a feature")
        self.assertEqual(first, second)
        self.assertEqual(git(worktree, "rev-parse", "HEAD^{tree}"), approved)
        self.assertEqual(git(worktree, "rev-list", "--count", "HEAD"), "2")
        self.assertEqual(git(self.repo, "rev-parse", "HEAD"), original_head)
        self.assertIn("Factory-Run: run-001", git(worktree, "show", "-s", "--format=%B", first))

    def test_unchanged_workspace_is_not_a_completed_implementation(self):
        worktree, _ = self.workspace()
        approved = candidate_tree(worktree)
        with self.assertRaisesRegex(WorkspaceError, "no changes"):
            finalize(worktree, approved, "run-001", "Claim completion without work")


if __name__ == "__main__":
    unittest.main()
