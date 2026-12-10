"""Metadata-only contract tests: all Git, HTTP and graph workspace calls are mocked."""

from __future__ import annotations

import base64
import copy
import hashlib
import json
import os
from pathlib import Path
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from local_factory import WORKFLOW_VERSION, github_workspace as github, workspace
from local_factory.github_api import GitHubError
from local_factory.workspace import WorkspaceError


SHA = "a" * 40
ADVANCED = "b" * 40
RUN = "012345abcdef"
REPOSITORY = "owner/product"
SPEC = "# Factory specification\nKeep the existing product.\n"
INFO = {"provider": "github", "repository": REPOSITORY, "repository_id": 42,
        "url": "https://github.com/owner/product", "target_branch": "main"}


class GitHubWorkspaceTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.repo = Path(directory.name).resolve() / "product"
        self.process = self.mock("local_factory.github_workspace.subprocess.run",
                                 side_effect=AssertionError("No real subprocess is permitted"))
        self.client = self.mock("local_factory.github_workspace.GitHubClient").return_value
        self.client.repository_info.return_value = dict(INFO)
        self.client.target_sha.return_value = SHA
        self.git = self.mock("local_factory.workspace._git", side_effect=self.local_git)
        self.clone = self.mock("local_factory.github_workspace.clone_repository", side_effect=self.clone_metadata)
        self.fetch = self.mock("local_factory.github_workspace.fetch_main", return_value=SHA)
        self.tracked = ""
        self.index = ""
        self.tree_modes = ""
        self.dirty = ""
        self.worktree_files = {}
        self.clone_files = {}

    def mock(self, target, **kwargs):
        replacement = patch(target, **kwargs)
        result = replacement.start()
        self.addCleanup(replacement.stop)
        return result

    def write_files(self, root, files):
        for relative, content in files.items():
            path = root / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(content.encode("utf-8"))

    def clone_metadata(self, repo, repository):
        # Not a Git repository: just inert metadata for the filesystem contract.
        self.write_files(repo, {".git/info/exclude": "# preserved exclude\n",
                                ".git/refs/heads/main": SHA, **self.clone_files})

    def local_git(self, repo, *args, **kwargs):
        if args == ("rev-parse", "--show-toplevel"):
            return str(repo)
        if args in (("rev-parse", "HEAD"), ("rev-parse", "--verify", "FETCH_HEAD^{commit}")):
            return SHA
        if args[0] == "status":
            return self.dirty
        if args[0] == "ls-tree":
            return self.tracked if "--name-only" in args else self.tree_modes
        if args[0] == "ls-files":
            return self.index
        if args == ("cat-file", "-t", SHA):
            return "commit"
        if "worktree" in args:
            target = Path(args[-2])
            target.mkdir()
            self.write_files(target, self.worktree_files)
            return ""
        raise AssertionError(f"Unexpected local Git call: {args}")

    def bind(self):
        return github.bind_repository(self.repo, REPOSITORY, SPEC)

    def test_binding_is_local_only_and_keeps_main_and_existing_guidance(self):
        self.clone_files = {"AGENTS.md": "Original guidance", "docs/project/spec.md": "Original spec"}
        result = self.bind()
        self.assertEqual(set(result), {"path", "slug", "config", "github"})
        self.assertEqual(result["config"]["context_paths"],
                         ["AGENTS.md", github._SPEC, "docs/project/spec.md"])
        self.assertEqual(result["config"]["policy_storage"], "controller")
        self.assertEqual(result["github"]["policy_digest"], github.config_digest(result["config"]))
        self.assertEqual(github.load_binding(self.repo), result["github"])
        self.assertEqual((self.repo / ".factory/spec.md").read_bytes(), SPEC.encode())
        self.assertEqual((self.repo / "AGENTS.md").read_text(), "Original guidance")
        self.assertEqual((self.repo / ".git/refs/heads/main").read_text(), SHA)
        self.assertEqual((self.repo / ".git/info/exclude").read_text(), "# preserved exclude\n/.factory/\n")
        self.assertFalse((self.repo / github._SPEC).exists())
        self.assertFalse((self.repo / ".gitignore").exists())
        self.client.target_sha.assert_called_with()
        self.assertEqual(self.client.target_sha.call_count, 2)
        self.assertFalse(any("commit" in call.args or "update-ref" in call.args for call in self.git.call_args_list))

    def test_binding_context_does_not_require_nonexistent_docs(self):
        result = self.bind()
        self.assertEqual(result["config"]["context_paths"], ["AGENTS.md", github._SPEC])
        self.assertFalse((self.repo / "AGENTS.md").exists())

    def test_nonempty_destination_is_untouched_before_http(self):
        self.write_files(self.repo, {"sentinel": "preserve"})
        with self.assertRaises(WorkspaceError):
            self.bind()
        self.client.repository_info.assert_not_called()
        self.clone.assert_not_called()
        self.assertEqual((self.repo / "sentinel").read_text(), "preserve")

    def test_missing_remote_main_fails_before_clone(self):
        self.client.target_sha.side_effect = GitHubError("main unavailable")
        with self.assertRaises(GitHubError):
            self.bind()
        self.clone.assert_not_called()

    def test_mismatched_repository_identity_fails_before_clone(self):
        self.client.repository_info.return_value = {**INFO, "repository": "other/product"}
        with self.assertRaises(WorkspaceError):
            self.bind()
        self.clone.assert_not_called()

    def test_target_race_after_clone_never_writes_binding(self):
        self.client.target_sha.side_effect = [SHA, ADVANCED]
        with self.assertRaisesRegex(WorkspaceError, "changed during clone"):
            self.bind()
        self.assertFalse((self.repo / ".factory").exists())

    def test_reserved_paths_block_before_local_policy_writes(self):
        self.tracked = "README.md\0.factory/project.json\0"
        with self.assertRaisesRegex(WorkspaceError, "reserved"):
            self.bind()
        self.assertFalse((self.repo / ".factory").exists())

    def test_git_symlink_modes_block_even_if_checkout_would_be_regular_file(self):
        for path in ("AGENTS.md", "docs", "docs/project", github._SPEC, "docs/project/spec.md"):
            with self.subTest(path=path):
                self.tree_modes = f"120000 blob {SHA}\t{path}\0"
                with self.assertRaisesRegex(WorkspaceError, "symbolic link"):
                    github._check_context_tree(self.repo, SHA)

    def test_conflicting_factory_spec_is_never_overwritten(self):
        self.clone_files = {github._SPEC: "Existing different specification"}
        with self.assertRaisesRegex(WorkspaceError, "will not be overwritten"):
            self.bind()
        self.assertEqual((self.repo / github._SPEC).read_text(), "Existing different specification")
        self.assertFalse((self.repo / ".factory").exists())

    def test_binding_missing_or_malformed(self):
        self.assertIsNone(github.load_binding(self.repo))
        for raw in ("not json", "[]", "{}", json.dumps({**INFO, "policy_digest": "bad"})):
            with self.subTest(raw=raw):
                self.write_files(self.repo, {".factory/github.json": raw})
                with self.assertRaises(WorkspaceError):
                    github.load_binding(self.repo)

    def test_binding_rejects_symlink_at_file_or_parent_without_following_it(self):
        for relative in (".factory", ".factory/github.json"):
            selected = self.repo / relative
            with self.subTest(relative=relative), patch.object(Path, "is_symlink", autospec=True,
                                                             side_effect=lambda p: p == selected):
                with self.assertRaisesRegex(WorkspaceError, "symbolic links"):
                    github.load_binding(self.repo)

    def test_advanced_main_is_only_used_as_feature_base(self):
        result = self.bind()
        self.client.target_sha.return_value = ADVANCED
        self.fetch.return_value = ADVANCED
        info = github.create_bound_workspace(self.repo, RUN, result["config"])
        target = Path(info["worktree_path"])
        self.assertEqual(info["base_commit"], ADVANCED)
        self.assertEqual(info["branch"], "factory/" + RUN)
        self.assertEqual(info["github"]["verified_target"], ADVANCED)
        self.assertTrue(info["github"]["verified_at"])
        self.assertEqual((target / github._SPEC).read_bytes(), SPEC.encode())
        self.assertIn("factory-spec.md", (target / "AGENTS.md").read_text())
        self.assertEqual(json.loads((target / ".factory/project.json").read_text()), result["config"])
        self.assertFalse((self.repo / github._SPEC).exists())
        self.assertFalse((self.repo / "AGENTS.md").exists())
        self.assertEqual((self.repo / ".git/refs/heads/main").read_text(), SHA)
        operation = next(call for call in self.git.call_args_list if "worktree" in call.args)
        self.assertEqual(operation.args[-5:], ("add", "-b", "factory/" + RUN, str(target), ADVANCED))
        self.assertFalse(any("reset" in c.args or "merge" in c.args or "commit" in c.args for c in self.git.call_args_list))

    def test_feature_preserves_existing_guidance_and_identical_spec(self):
        result = self.bind()
        self.worktree_files = {"AGENTS.md": "Keep these rules", github._SPEC: SPEC}
        info = github.create_bound_workspace(self.repo, RUN, result["config"])
        target = Path(info["worktree_path"])
        self.assertEqual((target / "AGENTS.md").read_text(), "Keep these rules")
        self.assertEqual((target / github._SPEC).read_bytes(), SPEC.encode())

    def test_feature_spec_conflict_blocks_before_snapshot_write(self):
        result = self.bind()
        self.worktree_files = {github._SPEC: "Do not overwrite"}
        with self.assertRaisesRegex(WorkspaceError, "will not be overwritten"):
            github.create_bound_workspace(self.repo, RUN, result["config"])
        target = self.repo / ".factory/worktrees" / RUN
        self.assertEqual((target / github._SPEC).read_text(), "Do not overwrite")
        self.assertFalse((target / ".factory/project.json").exists())

    def test_feature_snapshot_uses_retained_policy_not_worktree_policy(self):
        result = self.bind()
        self.worktree_files = {".factory/project.json": '{"untrusted": true}'}
        info = github.create_bound_workspace(self.repo, RUN, result["config"])
        self.assertEqual(json.loads((Path(info["worktree_path"]) / ".factory/project.json").read_text()),
                         result["config"])

    def test_changed_retained_policy_or_spec_blocks_before_fetch(self):
        result = self.bind()
        changed = copy.deepcopy(result["config"])
        changed["max_attempts"] += 1
        with self.assertRaisesRegex(WorkspaceError, "retained controller policy"):
            github.create_bound_workspace(self.repo, RUN, changed)
        self.write_files(self.repo, {".factory/spec.md": "Changed specification"})
        with self.assertRaisesRegex(WorkspaceError, "specification changed"):
            github.create_bound_workspace(self.repo, RUN, result["config"])
        self.fetch.assert_not_called()

    def test_dirty_root_or_identity_change_never_fetches(self):
        result = self.bind()
        self.dirty = " M README.md"
        with self.assertRaisesRegex(WorkspaceError, "pending"):
            github.create_bound_workspace(self.repo, RUN, result["config"])
        self.dirty = ""
        self.client.repository_info.return_value = {**INFO, "repository_id": 43}
        with self.assertRaisesRegex(WorkspaceError, "identity changed"):
            github.create_bound_workspace(self.repo, RUN, result["config"])
        self.fetch.assert_not_called()

    def test_fetch_race_has_no_local_head_fallback(self):
        result = self.bind()
        self.fetch.return_value = ADVANCED
        with self.assertRaisesRegex(WorkspaceError, "differs"):
            github.create_bound_workspace(self.repo, RUN, result["config"])
        self.assertFalse(any("worktree" in call.args for call in self.git.call_args_list))

    def test_existing_run_and_symlink_worktree_parent_are_rejected(self):
        result = self.bind()
        parent = self.repo / ".factory/worktrees"
        with patch.object(Path, "is_symlink", autospec=True, side_effect=lambda p: p == parent):
            with self.assertRaisesRegex(WorkspaceError, "symbolic links"):
                github.create_bound_workspace(self.repo, RUN, result["config"])
        (parent / RUN).mkdir(parents=True)
        with self.assertRaisesRegex(WorkspaceError, "already has"):
            github.create_bound_workspace(self.repo, RUN, result["config"])
        self.fetch.assert_not_called()

    def test_invalid_run_ids_are_rejected_without_git(self):
        for run_id in ("../escape", "main", "A" * 12, "a" * 13, None):
            with self.subTest(run_id=run_id), self.assertRaises(GitHubError):
                github.create_bound_workspace(self.repo, run_id, {})
        self.git.assert_not_called()

    def test_controller_policy_compares_retained_snapshot_and_rejects_index_state(self):
        result = self.bind()
        config = result["config"]
        workspace.assert_policy_unchanged(self.repo, SHA, config)
        self.index = ".factory/checkpoints.sqlite\0"
        with self.assertRaisesRegex(WorkspaceError, "reserved"):
            workspace.assert_policy_unchanged(self.repo, SHA, config)
        self.index = ""
        changed = {**config, "max_attempts": config["max_attempts"] + 1}
        self.write_files(self.repo, {".factory/project.json": json.dumps(changed)})
        with self.assertRaisesRegex(WorkspaceError, "changed .factory/project.json"):
            workspace.assert_policy_unchanged(self.repo, SHA, config)
        self.assertFalse(any("show" in call.args for call in self.git.call_args_list))

    def test_digest_covers_all_fields_but_not_dictionary_order(self):
        config = workspace.default_config()
        self.assertEqual(github.config_digest(config), github.config_digest(dict(reversed(list(config.items())))))
        self.assertNotEqual(github.config_digest(config), github.config_digest({**config, "extra": "value"}))
        expected = hashlib.sha256(json.dumps(config, sort_keys=True, separators=(",", ":"),
                                            ensure_ascii=False).encode()).hexdigest()
        self.assertEqual(github.config_digest(config), expected)


class GitTransportTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.repo = Path(directory.name).resolve() / "clone"
        self.process = patch("local_factory.github_workspace.subprocess.run")
        self.run = self.process.start()
        self.addCleanup(self.process.stop)
        self.run.return_value = SimpleNamespace(returncode=0, stdout="", stderr="")
        reader = patch("local_factory.github_workspace.read_token", return_value="test-secret")
        self.token = reader.start()
        self.addCleanup(reader.stop)
        self.git_patch = patch("local_factory.workspace._git", return_value=SHA)
        self.git = self.git_patch.start()
        self.addCleanup(self.git_patch.stop)

    def settings(self, call):
        env = call.kwargs["env"]
        return {env[f"GIT_CONFIG_KEY_{i}"]: env[f"GIT_CONFIG_VALUE_{i}"]
                for i in range(int(env["GIT_CONFIG_COUNT"]))}

    def test_clone_is_canonical_hardened_and_has_no_token_in_argv(self):
        inherited = {"PATH": "safe", "GIT_DIR": "elsewhere", "GIT_TRACE": "log",
                     "GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "url.evil.insteadOf",
                     "GIT_CONFIG_VALUE_0": "https://github.com/", "HTTPS_PROXY": "evil"}
        with patch.object(github, "os", SimpleNamespace(environ=inherited, devnull=os.devnull)):
            github.clone_repository(self.repo, REPOSITORY)
        call = self.run.call_args
        argv = call.args[0]
        self.assertEqual(argv[-2:], ["https://github.com/owner/product.git", str(self.repo)])
        self.assertIn("--no-recurse-submodules", argv)
        self.assertIn("--template=", argv)
        self.assertNotIn("test-secret", " ".join(argv))
        self.assertEqual(argv[argv.index("--branch") + 1], "main")
        env = call.kwargs["env"]
        for name in ("GIT_DIR", "GIT_TRACE", "HTTPS_PROXY"):
            self.assertNotIn(name, env)
        self.assertEqual(env["GIT_CONFIG_NOSYSTEM"], "1")
        self.assertEqual(env["GIT_CONFIG_GLOBAL"], os.devnull)
        self.assertEqual(env["GIT_ALLOW_PROTOCOL"], "https")
        self.assertEqual(env["GIT_CEILING_DIRECTORIES"], str(self.repo.parent))
        settings = self.settings(call)
        self.assertEqual(settings["credential.helper"], "")
        self.assertEqual(settings["core.hooksPath"], os.devnull)
        self.assertEqual(settings["http.followRedirects"], "false")
        self.assertEqual(settings["http.https://github.com/.extraheader"],
                         "Authorization: Basic " + base64.b64encode(b"x-access-token:test-secret").decode())
        self.assertGreater(call.kwargs["timeout"], 0)
        self.assertEqual(self.run.call_count, 1)

    def test_fetch_is_exact_main_without_local_ref_mapping(self):
        self.assertEqual(github.fetch_main(self.repo, REPOSITORY), SHA)
        commands = [call.args[0] for call in self.run.call_args_list]
        self.assertIn("--no-includes", commands[0])
        self.assertIn("--refmap=", commands[1])
        self.assertEqual(commands[1][-2:], ["https://github.com/owner/product.git", "refs/heads/main"])
        self.assertEqual(self.git.call_args.args[1:], ("rev-parse", "--verify", "FETCH_HEAD^{commit}"))

    def test_includes_rewrites_and_url_scoped_credentials_fail_before_token_read(self):
        for key in ("include.path", "includeif.gitdir:x.path", "url.evil.insteadof",
                    "url.evil.pushinsteadof", "http.https://github.com/.extraheader", "extensions.worktreeconfig",
                    "remote.https://github.com/owner/product.git.url", "remote.origin.pushurl"):
            with self.subTest(key=key):
                self.run.reset_mock()
                self.run.return_value = SimpleNamespace(returncode=0, stdout=key + "\0", stderr="")
                with self.assertRaisesRegex(WorkspaceError, "Unsafe local Git"):
                    github.fetch_main(self.repo, REPOSITORY)
                self.assertEqual(self.run.call_count, 1)
        self.token.assert_not_called()

    def test_transport_failures_are_sanitized_and_never_retried(self):
        for failure in (SimpleNamespace(returncode=1, stdout="test-secret", stderr="private stderr"),
                        subprocess.TimeoutExpired(["git", "test-secret"], 120), OSError("test-secret")):
            with self.subTest(failure=type(failure).__name__):
                self.run.reset_mock()
                self.run.side_effect = failure if isinstance(failure, Exception) else None
                self.run.return_value = failure
                with self.assertRaises(WorkspaceError) as caught:
                    github.clone_repository(self.repo, REPOSITORY)
                self.assertNotIn("test-secret", str(caught.exception))
                self.assertNotIn("private stderr", str(caught.exception))
                self.assertEqual(self.run.call_count, 1)

    def test_publish_uses_exact_commit_and_create_only_cas(self):
        branch = "factory/" + RUN
        ref = "refs/heads/" + branch
        self.git.side_effect = ["commit", "README.md\0", "README.md\0"]
        self.run.side_effect = [SimpleNamespace(returncode=0, stdout="", stderr=""),
                               SimpleNamespace(returncode=0, stdout=f"*\t{SHA}:{ref}\t[new branch]\n", stderr="")]
        github.publish_branch(self.repo, REPOSITORY, branch, SHA)
        argv = self.run.call_args.args[0]
        self.assertIn(f"--force-with-lease={ref}:", argv)
        self.assertEqual(argv[-1], f"{SHA}:{ref}")
        self.assertNotIn("--force", argv)
        self.assertNotIn("refs/heads/main", " ".join(argv))
        self.assertEqual(self.run.call_count, 2)

    def test_up_to_date_is_not_reported_as_a_new_branch(self):
        self.git.side_effect = ["commit", "", ""]
        ref = "refs/heads/factory/" + RUN
        self.run.side_effect = [SimpleNamespace(returncode=0, stdout="", stderr=""),
                               SimpleNamespace(returncode=0, stdout=f"=\t{SHA}:{ref}\t[up to date]", stderr="")]
        with self.assertRaisesRegex(WorkspaceError, "not newly created"):
            github.publish_branch(self.repo, REPOSITORY, "factory/" + RUN, SHA)
        self.assertEqual(self.run.call_count, 2)

    def test_publish_rejects_main_invalid_sha_and_reserved_tree(self):
        with self.assertRaises(GitHubError):
            github.publish_branch(self.repo, REPOSITORY, "main", SHA)
        with self.assertRaises(WorkspaceError):
            github.publish_branch(self.repo, REPOSITORY, "factory/" + RUN, "HEAD")
        self.git.side_effect = ["commit", ".factory/project.json\0", ""]
        with self.assertRaisesRegex(WorkspaceError, "reserved"):
            github.publish_branch(self.repo, REPOSITORY, "factory/" + RUN, SHA)
        self.run.assert_not_called()


class BoundGraphContractTests(unittest.TestCase):
    def nodes(self):
        from local_factory import graph
        nodes = {}
        builder = Mock()
        builder.add_node.side_effect = lambda name, function: nodes.update({name: function})
        with patch.object(graph, "StateGraph", return_value=builder):
            graph.build_graph(None)
        return nodes

    def test_bound_approval_records_context_and_full_policy_digest_only_for_controller(self):
        from local_factory import graph
        nodes = self.nodes()
        for bound in (False, True):
            config = workspace.default_config()
            if bound:
                config["policy_storage"] = "controller"
            state = {"run_id": RUN, "candidate_tree": SHA, "review": {}, "evaluation": {},
                     "config": config, "run_context": {"revision": "context-v1"}}
            decision = {"action": "approve", "candidate_tree": SHA}
            with self.subTest(bound=bound), patch.object(graph, "interrupt", return_value=decision):
                approval = nodes["human_review"](state)["approval"]
            expected = {**decision, "context_revision": "context-v1", "policy_digest": github.config_digest(config)} if bound else decision
            self.assertEqual(approval, expected)
            self.assertEqual(decision, {"action": "approve", "candidate_tree": SHA})

    def test_graph_passes_retained_policy_only_on_bound_path(self):
        for bound in (False, True):
            config = workspace.default_config()
            if bound:
                config["policy_storage"] = "controller"
            worker = Mock()
            worker.develop.return_value = {}
            with self.subTest(bound=bound), patch("local_factory.workspace.assert_policy_unchanged") as policy, \
                    patch("local_factory.workspace.candidate_tree", return_value=SHA), \
                    patch("local_factory.agents.make_worker", return_value=worker):
                nodes = self.nodes()
                state = {"run_id": RUN, "worktree_path": "feature", "base_commit": SHA,
                         "workflow_version": WORKFLOW_VERSION, "worker": "scripted", "config": config,
                         "run_context": {"revision": "context-v1", "needs_context": []}, "task": "Task", "plan": {}}
                nodes["implement"](state)
                expected = (Path("feature"), SHA, config) if bound else (Path("feature"), SHA)
                self.assertEqual(policy.call_count, 2)
                self.assertTrue(all(call.args == expected for call in policy.call_args_list))

    def test_factory_spec_references_are_requirements_not_ignored_repo_prose(self):
        from local_factory.contracts import ContextSource
        from local_factory.run_context import _references, digest
        text = "Read [requirements](missing-input.md)."
        source = ContextSource(kind="repository", origin=github._SPEC, content=text, digest=digest(text))
        self.assertEqual(_references([source]), {"missing-input.md"})


if __name__ == "__main__":
    unittest.main()
