"""Small, fail-closed github.com adapter; publication never implies merge approval.

Credentials are read at request time, never retained on the client. PR discovery
is bounded to one page of 100: a full page or any pagination link is inconclusive.
The service must compare each returned repository_id with its persisted binding.
"""

from __future__ import annotations

import json
import os
import re
import stat
from http.client import HTTPException
from urllib import error, parse, request


_TOKEN_LIMIT = 16_384
_RESPONSE_LIMIT = 1_048_576
_TIMEOUT = 20
_NOT_FOUND = object()


class GitHubError(ValueError):
    """Safe, actionable failure without credentials or remote response content."""


def validate_repository(value: str) -> str:
    if (not isinstance(value, str)
            or not re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?/[A-Za-z0-9_.-]{1,100}", value)
            or ".." in value or value.split("/")[-1] == "."
            or value.lower().endswith(".git")):
        raise GitHubError("Use a GitHub owner/name repository, not a URL or .git path.")
    return value


def validate_branch(value: str) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"factory/[a-f0-9]{12}", value):
        raise GitHubError("Use a factory branch with exactly 12 lowercase hexadecimal characters.")
    return value


def _malformed() -> GitHubError:
    return GitHubError("GitHub returned malformed or mismatched identity data; verify the repository and retry observation.")


def _positive_int(value) -> int:
    if type(value) is not int or value <= 0:
        raise _malformed()
    return value


def _sha(value) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[a-fA-F0-9]{40}", value):
        raise _malformed()
    return value


def read_token() -> str:
    """Read the runtime credential for trusted transports; never log or persist it."""
    path = os.environ.get("FACTORY_GITHUB_TOKEN_FILE")
    if not path:
        raise GitHubError("Set FACTORY_GITHUB_TOKEN_FILE to a readable token file.")
    try:
        before = os.lstat(path)
        if not stat.S_ISREG(before.st_mode):
            raise GitHubError("GitHub token file must be a regular file, not a symlink.")
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
        with os.fdopen(os.open(path, flags), "rb") as stream:
            opened = os.fstat(stream.fileno())
            after = os.lstat(path)
            if (not stat.S_ISREG(opened.st_mode) or not stat.S_ISREG(after.st_mode)
                    or (before.st_dev, before.st_ino) != (opened.st_dev, opened.st_ino)
                    or (after.st_dev, after.st_ino) != (opened.st_dev, opened.st_ino)):
                raise GitHubError("GitHub token file changed during reading; use a regular non-symlink file.")
            raw = stream.read(_TOKEN_LIMIT + 1)
        if len(raw) > _TOKEN_LIMIT:
            raise GitHubError("GitHub token file is too large; provide only the token.")
        token = raw.decode("ascii").strip()
        if not token or any(not 33 <= ord(char) <= 126 for char in token):
            raise GitHubError("GitHub token file must contain one nonempty token without whitespace or controls.")
        return token
    except (OSError, UnicodeError, ValueError) as exc:
        if isinstance(exc, GitHubError):
            raise
        raise GitHubError("Cannot read GitHub token file; check its path, permissions and contents.") from None


class _NoRedirect(request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _http_failure(status: int) -> GitHubError:
    if 300 <= status < 400:
        return GitHubError("GitHub redirect refused; verify the repository identity.")
    if status == 401:
        return GitHubError("GitHub authentication failed; check the configured token.")
    if status == 403:
        return GitHubError("GitHub access denied or rate-limited; check token permissions and retry later.")
    if status == 404:
        return GitHubError("GitHub resource not found or inaccessible; check repository and token access.")
    if status == 429:
        return GitHubError("GitHub rate limit reached; retry observation later.")
    if status >= 500:
        return GitHubError("GitHub is unavailable; retry observation later.")
    return GitHubError("GitHub rejected the request; check repository permissions and request values.")


class GitHubClient:
    def __init__(self, repository: str):
        self.repository = validate_repository(repository)

    def _request(self, suffix="", *, query=None, payload=None, missing_ok=False):
        # Only these fixed endpoint shapes are permitted, even for internal callers.
        if not re.fullmatch(r"(?:/git/ref/heads/(?:main|factory/[a-f0-9]{12})|/pulls(?:/[1-9][0-9]*)?)?", suffix):
            raise GitHubError("Unsupported GitHub API path.")
        repo_path = "/".join(parse.quote(part, safe="") for part in self.repository.split("/"))
        url = "https://api.github.com/repos/" + repo_path + parse.quote(suffix, safe="/")
        if query:
            url += "?" + parse.urlencode(query)
        headers = {
            "Authorization": "Bearer " + read_token(),
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "local-factory",
        }
        data = None
        if payload is not None:
            data = json.dumps(payload).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = request.Request(url, data=data, headers=headers, method="POST" if data is not None else "GET")
        outcome_unknown = payload is not None
        try:
            # No ambient proxies, redirect following, or automatic POST retries.
            opener = request.build_opener(request.ProxyHandler({}), _NoRedirect())
            with opener.open(req, timeout=_TIMEOUT) as response:
                if response.geturl() != url:
                    raise GitHubError("GitHub redirect refused; verify the repository identity.")
                if response.status == 404 and missing_ok:
                    return _NOT_FOUND, None
                if response.status != (201 if payload is not None else 200):
                    outcome_unknown = payload is not None and (response.status >= 500 or 300 <= response.status < 400)
                    raise _http_failure(response.status)
                raw = response.read(_RESPONSE_LIMIT + 1)
                if len(raw) > _RESPONSE_LIMIT:
                    raise GitHubError("GitHub response exceeded the safety limit; retry observation with a narrower scope.")
                return json.loads(raw), response.headers.get("Link")
        except error.HTTPError as exc:
            status = exc.code
            exc.close()
            if status == 404 and missing_ok:
                return _NOT_FOUND, None
            outcome_unknown = payload is not None and (status >= 500 or 300 <= status < 400)
            failure = _http_failure(status)
        except GitHubError as exc:
            failure = exc
        except (OSError, HTTPException):
            failure = GitHubError("GitHub is unavailable; check connectivity and retry observation later.")
        except (ValueError, UnicodeError, RecursionError):
            failure = _malformed()
        message = str(failure)
        if outcome_unknown:
            message += " PR creation outcome unknown; observe existing PRs before retrying."
        raise GitHubError(message) from None

    def _identity(self, repo):
        if not isinstance(repo, dict):
            raise _malformed()
        name = validate_repository(repo.get("full_name"))
        if name.casefold() != self.repository.casefold():
            raise _malformed()
        return name, _positive_int(repo.get("id"))

    def repository_info(self) -> dict:
        repo, _ = self._request()
        name, repo_id = self._identity(repo)
        if type(repo.get("archived")) is not bool or type(repo.get("disabled")) is not bool:
            raise _malformed()
        if repo["archived"] or repo["disabled"]:
            raise GitHubError("GitHub repository is archived or disabled; choose an active repository.")
        url = "https://github.com/" + name
        if repo.get("html_url") != url:
            raise _malformed()
        return {"provider": "github", "repository": name, "repository_id": repo_id,
                "url": url, "target_branch": "main"}

    def _ref_sha(self, branch, *, missing_ok=False):
        ref, _ = self._request("/git/ref/heads/" + branch, missing_ok=missing_ok)
        if ref is _NOT_FOUND and missing_ok:
            return None
        if (not isinstance(ref, dict) or ref.get("ref") != "refs/heads/" + branch
                or not isinstance(ref.get("object"), dict) or ref["object"].get("type") != "commit"):
            raise _malformed()
        return _sha(ref["object"].get("sha"))

    def target_sha(self) -> str:
        return self._ref_sha("main")

    def branch_sha(self, branch: str) -> str | None:
        return self._ref_sha(validate_branch(branch), missing_ok=True)

    def _pull_request(self, pr, *, branch=None, number=None):
        if not isinstance(pr, dict) or not isinstance(pr.get("base"), dict) or not isinstance(pr.get("head"), dict):
            raise _malformed()
        base, head = pr["base"], pr["head"]
        name, repo_id = self._identity(base.get("repo"))
        _, head_id = self._identity(head.get("repo"))
        pr_number = _positive_int(pr.get("number"))
        head_branch = validate_branch(head.get("ref"))
        url = f"https://github.com/{name}/pull/{pr_number}"
        if (head_id != repo_id or base.get("ref") != "main" or pr.get("html_url") != url
                or (branch is not None and head_branch != branch)
                or (number is not None and pr_number != number)):
            raise _malformed()
        state = pr.get("state")
        merged_at = pr.get("merged_at")
        mergeable = pr.get("mergeable")
        if (state not in ("open", "closed")
                or (merged_at is not None and (not isinstance(merged_at, str) or not merged_at.strip()))
                or (mergeable is not None and type(mergeable) is not bool)
                or ("merged" in pr and type(pr["merged"]) is not bool)):
            raise _malformed()
        merged = pr.get("merged", merged_at is not None)
        if (merged and state != "closed") or (merged_at is not None and not merged):
            raise _malformed()
        body = pr.get("body")
        markers = re.findall(r"<!-- factory-run:([a-f0-9]{12}) -->", body) if isinstance(body, str) else []
        factory_run = markers[0] if len(markers) == 1 else ""
        return {"number": pr_number, "url": url, "repository": name, "repository_id": repo_id,
                "head_branch": head_branch, "head_sha": _sha(head.get("sha")),
                "base_branch": "main", "base_sha": _sha(base.get("sha")),
                "state": state, "merged": merged, "mergeable": mergeable, "merged_at": merged_at,
                "factory_run": factory_run}

    def find_pull_requests(self, branch: str) -> list[dict]:
        branch = validate_branch(branch)
        rows, link = self._request("/pulls", query={
            "state": "all", "head": self.repository.split("/")[0] + ":" + branch,
            # Do not hide a retargeted PR after an uncertain create outcome.
            # An unexpected base fails normalization and requires human direction.
            "per_page": 100, "page": 1,
        })
        if not isinstance(rows, list):
            raise _malformed()
        if link or len(rows) >= 100:
            raise GitHubError("GitHub PR discovery is incomplete (pagination limit); reconcile existing PRs before publishing.")
        result = [self._pull_request(row, branch=branch) for row in rows]
        if len({pr["number"] for pr in result}) != len(result):
            raise _malformed()
        return result

    def create_pull_request(self, branch: str, title: str, body: str) -> dict:
        branch = validate_branch(branch)
        if not isinstance(title, str) or not title.strip() or not isinstance(body, str):
            raise GitHubError("PR creation requires a nonempty title and a text body.")
        pr, _ = self._request("/pulls", payload={
            "head": branch, "base": "main", "title": title, "body": body, "draft": False,
        })
        try:
            return self._pull_request(pr, branch=branch)
        except GitHubError:
            raise GitHubError("GitHub returned malformed PR data; creation outcome unknown. Observe existing PRs before retrying.") from None

    def get_pull_request(self, number: int) -> dict:
        number = _positive_int(number)
        pr, _ = self._request(f"/pulls/{number}")
        return self._pull_request(pr, number=number)
