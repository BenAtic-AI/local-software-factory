"""Offline GitHub adapter tests: urllib transport is always replaced."""

from __future__ import annotations

import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch
from urllib import error, parse, request

from local_factory import github_api as api


BRANCH = "factory/012345abcdef"
SHA = "a" * 40
TOKEN = "ghp_offline_secret_do_not_echo"


def repository():
    return {"id": 42, "full_name": "Owner/Repo", "html_url": "https://github.com/Owner/Repo",
            "archived": False, "disabled": False}


def pull_request():
    return {"number": 7, "html_url": "https://github.com/Owner/Repo/pull/7",
            "base": {"repo": repository(), "ref": "main", "sha": "b" * 40},
            "head": {"repo": repository(), "ref": BRANCH, "sha": SHA},
            "state": "open", "merged_at": None, "mergeable": None}


class Response(io.BytesIO):
    def __init__(self, data, *, status=200, headers=None, raw=None, url=None):
        super().__init__(json.dumps(data).encode() if raw is None else raw)
        self.status = status
        self.headers = headers or {}
        self.url = url
        self.read_sizes = []

    def geturl(self):
        return self.url

    def read(self, size=-1):
        self.read_sizes.append(size)
        return super().read(size)


class ValidationTests(unittest.TestCase):
    def test_repository_preserves_case(self):
        self.assertEqual(api.validate_repository("Owner/Repo_Name-1.0"), "Owner/Repo_Name-1.0")

    def test_strict_repository_and_branch(self):
        for value in (None, "", "owner", "a/b/c", "https://github.com/a/b", "git@github.com:a/b",
                      "a/b.git", "a/b.GIT", "a/..", "../b", "a/.", "a/%2e%2e", "a@b/c",
                      " a/b", "a/b\n", "a/b c", "a\\b", "a/b?x=1", "a/b#x"):
            with self.subTest(repository=value), self.assertRaises(api.GitHubError):
                api.validate_repository(value)
        self.assertEqual(api.validate_branch(BRANCH), BRANCH)
        for value in (None, "main", "factory/ABCDEF123456", "factory/012345abcde", BRANCH + "0",
                      BRANCH + "\n", "factory/../main", "factory%2F012345abcdef"):
            with self.subTest(branch=value), self.assertRaises(api.GitHubError):
                api.validate_branch(value)


class TokenTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "token"
        self.path.write_text(TOKEN + "\n", encoding="ascii")
        # Replace only this module's os reference, not the process environment.
        local_os = SimpleNamespace(**{name: getattr(os, name) for name in (
            "lstat", "fstat", "fdopen", "open", "O_RDONLY")})
        local_os.O_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
        local_os.O_BINARY = getattr(os, "O_BINARY", 0)
        local_os.environ = {"FACTORY_GITHUB_TOKEN_FILE": str(self.path)}
        self.environment = local_os.environ
        replacement = patch.object(api, "os", local_os)
        replacement.start()
        self.addCleanup(replacement.stop)

    def test_runtime_read_and_no_client_credential_storage(self):
        client = api.GitHubClient("Owner/Repo")
        self.assertEqual(api.read_token(), TOKEN)
        self.path.write_text("replacement-token", encoding="ascii")
        self.assertEqual(api.read_token(), "replacement-token")
        self.assertNotIn(TOKEN, repr(client))
        self.assertEqual(vars(client), {"repository": "Owner/Repo"})

    def test_no_default_and_invalid_tokens(self):
        self.environment.clear()
        with self.assertRaisesRegex(api.GitHubError, "FACTORY_GITHUB_TOKEN_FILE"):
            api.read_token()
        self.environment["FACTORY_GITHUB_TOKEN_FILE"] = str(self.path)
        for raw in (b"", b" \n\t", b"abc def", b"abc\ndef", b"abc\x00def", b"abc\x7fdef",
                    b"abc\xff", b"x" * (api._TOKEN_LIMIT + 1)):
            with self.subTest(raw_length=len(raw)):
                self.path.write_bytes(raw)
                with self.assertRaises(api.GitHubError):
                    api.read_token()

    def test_symlink_rejected(self):
        link = self.path.with_name("link")
        try:
            link.symlink_to(self.path)
        except OSError:
            self.skipTest("Creating symlinks is not permitted on this host")
        self.environment["FACTORY_GITHUB_TOKEN_FILE"] = str(link)
        with self.assertRaisesRegex(api.GitHubError, "symlink"):
            api.read_token()

    def test_missing_file_error_does_not_echo_path(self):
        self.environment["FACTORY_GITHUB_TOKEN_FILE"] = str(self.path / TOKEN)
        with self.assertRaises(api.GitHubError) as caught:
            api.read_token()
        self.assertNotIn(TOKEN, str(caught.exception))


class ClientTests(unittest.TestCase):
    def setUp(self):
        self.client = api.GitHubClient("owner/repo")
        self.opener = Mock()
        transport = patch.object(api.request, "build_opener", return_value=self.opener)
        self.build_opener = transport.start()
        self.addCleanup(transport.stop)
        token = patch.object(api, "read_token", return_value=TOKEN)
        token.start()
        self.addCleanup(token.stop)

    def respond(self, data, **kwargs):
        response = Response(data, **kwargs)

        def open_response(req, timeout):
            if response.url is None:
                response.url = req.full_url
            return response

        self.opener.open.side_effect = open_response
        return response

    def test_repository_identity_and_fixed_transport(self):
        response = self.respond(repository())
        self.assertEqual(self.client.repository_info(), {
            "provider": "github", "repository": "Owner/Repo", "repository_id": 42,
            "url": "https://github.com/Owner/Repo", "target_branch": "main",
        })
        req = self.opener.open.call_args.args[0]
        self.assertEqual(req.full_url, "https://api.github.com/repos/owner/repo")
        self.assertEqual(req.get_header("Authorization"), "Bearer " + TOKEN)
        self.assertEqual(req.get_header("X-github-api-version"), "2022-11-28")
        self.assertEqual(req.get_header("Accept"), "application/vnd.github+json")
        self.assertEqual(self.opener.open.call_args.kwargs, {"timeout": api._TIMEOUT})
        self.assertEqual(response.read_sizes, [api._RESPONSE_LIMIT + 1])
        self.assertTrue(any(isinstance(handler, api._NoRedirect) for handler in self.build_opener.call_args.args))
        self.assertEqual(self.build_opener.call_args.args[0].proxies, {})

    def test_bad_repository_identity_and_unavailable_repositories(self):
        for field, value in (("full_name", "Other/Repo"), ("full_name", None), ("id", None),
                             ("id", True), ("id", 0), ("html_url", "https://evil.test/Owner/Repo"),
                             ("archived", True), ("disabled", True), ("disabled", None)):
            with self.subTest(field=field, value=value):
                repo = repository()
                repo[field] = value
                self.respond(repo)
                with self.assertRaises(api.GitHubError):
                    self.client.repository_info()

    def test_target_and_branch_refs(self):
        for branch in ("main", BRANCH):
            with self.subTest(branch=branch):
                self.respond({"ref": "refs/heads/" + branch, "object": {"type": "commit", "sha": SHA}})
                actual = self.client.target_sha() if branch == "main" else self.client.branch_sha(branch)
                self.assertEqual(actual, SHA)
        for data in ({"ref": "refs/heads/other", "object": {"type": "commit", "sha": SHA}},
                     {"ref": "refs/heads/main", "object": {"type": "tag", "sha": SHA}},
                     {"ref": "refs/heads/main", "object": {"type": "commit", "sha": "a" * 39}},
                     {"ref": "refs/heads/main", "object": {"type": "commit", "sha": "g" * 40}}, None):
            self.respond(data)
            with self.assertRaises(api.GitHubError):
                self.client.target_sha()

    def test_only_branch_404_means_absent(self):
        self.respond(None)
        with self.assertRaises(api.GitHubError):
            self.client.branch_sha(BRANCH)
        for method, args in ((self.client.branch_sha, (BRANCH,)), (self.client.target_sha, ()),
                             (self.client.get_pull_request, (7,))):
            self.opener.open.side_effect = error.HTTPError("https://api.github.com/", 404, TOKEN, {}, io.BytesIO(TOKEN.encode()))
            if args == (BRANCH,):
                self.assertIsNone(method(*args))
            else:
                with self.assertRaises(api.GitHubError):
                    method(*args)

    def test_auth_and_service_errors_do_not_leak(self):
        for status, message in ((401, "authentication"), (403, "permissions"), (404, "not found"),
                                (429, "rate limit"), (503, "unavailable")):
            with self.subTest(status=status):
                self.opener.open.side_effect = error.HTTPError(TOKEN, status, TOKEN, {}, io.BytesIO(TOKEN.encode()))
                with self.assertRaisesRegex(api.GitHubError, message) as caught:
                    self.client.repository_info()
                self.assertNotIn(TOKEN, str(caught.exception))
                self.assertTrue(caught.exception.__suppress_context__)

    def test_rejected_creation_is_not_transport_uncertainty(self):
        self.opener.open.side_effect = error.HTTPError(TOKEN, 401, TOKEN, {}, None)
        with self.assertRaisesRegex(api.GitHubError, "authentication") as caught:
            self.client.create_pull_request(BRANCH, "Title", "Body")
        self.assertNotIn("outcome unknown", str(caught.exception))
        self.assertNotIn(TOKEN, str(caught.exception))

    def test_redirects_are_not_followed(self):
        handler = api._NoRedirect()
        req = request.Request("https://api.github.com/repos/owner/repo", headers={"Authorization": TOKEN})
        for status in (301, 302, 303, 307, 308):
            for location in ("https://evil.test/steal", "http://api.github.com/repos/owner/repo"):
                with self.subTest(status=status, location=location):
                    self.assertIsNone(handler.redirect_request(req, None, status, "redirect", {}, location))
                    self.opener.open.side_effect = error.HTTPError(req.full_url, status, TOKEN, {"Location": location}, None)
                    with self.assertRaisesRegex(api.GitHubError, "redirect refused"):
                        self.client.repository_info()
        self.respond(repository(), url="https://evil.test/steal")
        with self.assertRaisesRegex(api.GitHubError, "redirect refused"):
            self.client.repository_info()

    def test_malformed_and_oversized_responses(self):
        for raw in (b"not json " + TOKEN.encode(), b"\xff", b"[" * 2000,
                    b" " * (api._RESPONSE_LIMIT + 1)):
            self.respond(None, raw=raw)
            with self.assertRaises(api.GitHubError) as caught:
                self.client.repository_info()
            self.assertNotIn(TOKEN, str(caught.exception))

    def test_pr_self_contained_and_unknown_mergeability(self):
        self.respond(pull_request())
        pr = self.client.get_pull_request(7)
        self.assertEqual(pr, {"number": 7, "url": "https://github.com/Owner/Repo/pull/7",
                             "repository": "Owner/Repo", "repository_id": 42, "head_branch": BRANCH,
                             "head_sha": SHA, "base_branch": "main", "base_sha": "b" * 40,
                             "state": "open", "merged": False, "mergeable": None, "merged_at": None,
                             "factory_run": ""})
        self.assertEqual(self.opener.open.call_count, 1)

    def test_factory_run_marker_is_minimal_in_every_pr_receipt(self):
        body = "Private PR description\n<!-- factory-run:0123456789ab -->\nMore private text"
        pr = pull_request()
        pr.update(body=body, comments=["Private comment"])
        self.respond(pr)
        observed = self.client.get_pull_request(7)
        self.respond([pr])
        discovered = self.client.find_pull_requests(BRANCH)[0]
        self.respond(pr, status=201)
        created = self.client.create_pull_request(BRANCH, "Title", body)
        for receipt in (observed, discovered, created):
            self.assertEqual(receipt["factory_run"], "0123456789ab")
            self.assertNotIn("body", receipt)
            self.assertNotIn("comments", receipt)
            self.assertNotIn("Private", repr(receipt))

    def test_factory_run_requires_one_exact_body_marker(self):
        marker = "<!-- factory-run:0123456789ab -->"
        for body in (None, "", 123, {"marker": marker}, "factory-run:0123456789ab",
                     "<!--factory-run:0123456789ab -->", "<!-- factory-run:0123456789ab-->",
                     "<!-- factory-run:0123456789AB -->", "<!-- factory-run:0123456789a -->",
                     "<!-- factory-run:0123456789abc -->", "<!-- factory-run:0123456789ab\n-->",
                     marker + "\n" + marker, marker + "<!-- factory-run:ffffffffffff -->"):
            with self.subTest(body=body):
                pr = pull_request()
                pr.update(body=body, title=marker, comments=[marker])
                self.respond(pr)
                self.assertEqual(self.client.get_pull_request(7)["factory_run"], "")

    def test_closed_is_not_merged(self):
        for fields, merged in (({"state": "closed"}, False),
                               ({"state": "closed", "merged_at": "2026-11-02T10:00:00Z"}, True),
                               ({"state": "closed", "merged": True}, True)):
            pr = pull_request()
            pr.update(fields)
            self.respond(pr)
            self.assertEqual(self.client.get_pull_request(7)["merged"], merged)
        for mergeable in (True, False, None):
            pr = pull_request()
            pr["mergeable"] = mergeable
            self.respond(pr)
            self.assertIs(self.client.get_pull_request(7)["mergeable"], mergeable)

    def test_pr_identity_and_fields_fail_closed(self):
        changes = (
            ("head.repo.full_name", "Fork/Repo"), ("base.repo.full_name", "Other/Repo"),
            ("head.repo.id", 43), ("base.repo.id", True), ("head.repo", None),
            ("base.ref", "master"), ("head.ref", "main"), ("head.sha", "bad"),
            ("base.sha", None), ("number", True), ("number", 8), ("state", "merged"),
            ("merged", True), ("merged", "false"), ("mergeable", "unknown"), ("merged_at", 12),
        )
        for path, value in changes:
            with self.subTest(path=path, value=value):
                pr = pull_request()
                target = pr
                parts = path.split(".")
                for part in parts[:-1]:
                    target = target[part]
                target[parts[-1]] = value
                self.respond(pr)
                with self.assertRaises(api.GitHubError):
                    self.client.get_pull_request(7)

    def test_pr_urls_are_exact_canonical_identity(self):
        for url in ("http://github.com/Owner/Repo/pull/7", "https://github.com.evil.test/Owner/Repo/pull/7",
                    "https://github.com@evil.test/Owner/Repo/pull/7", "https://github.com/Other/Repo/pull/7",
                    "https://github.com/Owner/Repo/pull/8", "https://github.com/Owner/Repo/pull/07",
                    "https://github.com:443/Owner/Repo/pull/7", "https://github.com/Owner/Repo/pull/7?x=1",
                    "https://github.com/Owner/Repo/pull/7#x", "https://github.com/Owner/Repo/pull/7/"):
            with self.subTest(url=url):
                pr = pull_request()
                pr["html_url"] = url
                self.respond(pr)
                with self.assertRaises(api.GitHubError):
                    self.client.get_pull_request(7)

    def test_discovery_query_and_pagination_fail_closed(self):
        self.respond([pull_request()])
        self.assertEqual(len(self.client.find_pull_requests(BRANCH)), 1)
        url = self.opener.open.call_args.args[0].full_url
        self.assertEqual(parse.parse_qs(parse.urlsplit(url).query), {
            "state": ["all"], "head": ["owner:" + BRANCH], "per_page": ["100"], "page": ["1"],
        })
        for rows, headers in (([], {"Link": '<https://evil.test/>; rel="next"'}),
                              ([pull_request()] * 100, {}), ([], {"Link": "malformed"})):
            self.respond(rows, headers=headers)
            before = self.opener.open.call_count
            with self.assertRaisesRegex(api.GitHubError, "incomplete"):
                self.client.find_pull_requests(BRANCH)
            self.assertEqual(self.opener.open.call_count, before + 1)
        self.respond([])
        self.assertEqual(self.client.find_pull_requests(BRANCH), [])
        self.respond([pull_request(), pull_request()])
        with self.assertRaises(api.GitHubError):
            self.client.find_pull_requests(BRANCH)

    def test_discovery_and_creation_verify_requested_branch(self):
        pr = pull_request()
        pr["head"]["ref"] = "factory/ffffffffffff"
        self.respond([pr])
        with self.assertRaises(api.GitHubError):
            self.client.find_pull_requests(BRANCH)
        self.respond(pr, status=201)
        with self.assertRaisesRegex(api.GitHubError, "outcome unknown"):
            self.client.create_pull_request(BRANCH, "Title", "Body")

    def test_creation_payload_and_no_retry_on_uncertainty(self):
        self.respond(pull_request(), status=201)
        self.assertEqual(self.client.create_pull_request(BRANCH, "Title", "Body")["number"], 7)
        req = self.opener.open.call_args.args[0]
        self.assertEqual(req.get_method(), "POST")
        self.assertEqual(json.loads(req.data), {"head": BRANCH, "base": "main", "title": "Title", "body": "Body", "draft": False})
        for failure in (TimeoutError(TOKEN), error.URLError(TOKEN),
                        error.HTTPError(req.full_url, 502, TOKEN, {}, None)):
            self.opener.open.side_effect = failure
            before = self.opener.open.call_count
            with self.assertRaisesRegex(api.GitHubError, "outcome unknown") as caught:
                self.client.create_pull_request(BRANCH, "Title", "Body")
            self.assertNotIn(TOKEN, str(caught.exception))
            self.assertEqual(self.opener.open.call_count, before + 1)
        self.respond(None, status=201, raw=b"bad json")
        with self.assertRaisesRegex(api.GitHubError, "outcome unknown"):
            self.client.create_pull_request(BRANCH, "Title", "Body")

    def test_invalid_arguments_never_reach_transport(self):
        for method, args in ((self.client.branch_sha, ("main",)), (self.client.find_pull_requests, ("main",)),
                             (self.client.create_pull_request, (BRANCH, "", "body")),
                             (self.client.get_pull_request, (True,)), (self.client.get_pull_request, ("7",)),
                             (self.client._request, ("/../../evil",))):
            with self.assertRaises(api.GitHubError):
                method(*args)
        self.opener.open.assert_not_called()


if __name__ == "__main__":
    unittest.main()
