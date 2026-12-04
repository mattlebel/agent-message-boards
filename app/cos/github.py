"""The few GitHub calls App ideas need: open an issue for Claude Code, find the pull request it makes (or open
one from its branch), read the test and screenshot workflow runs, comment, and merge.

Uses GITHUB_TOKEN, a fine-grained token limited to this repo with read/write on Issues, Pull requests and
Contents, and read on Actions.
"""

from __future__ import annotations

import io
import logging
import re
import zipfile

import httpx

from app import config

log = logging.getLogger(__name__)
API = "https://api.github.com"


class GitHubError(Exception):
    pass


def configured() -> bool:
    return bool(config.GITHUB_TOKEN and config.GITHUB_REPO)


def _client() -> httpx.Client:
    return httpx.Client(base_url=API, timeout=30, follow_redirects=True, headers={
        "Authorization": f"Bearer {config.GITHUB_TOKEN}", "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "the-board"})


def _call(method: str, path: str, **kw):
    if not configured():
        raise GitHubError("GITHUB_TOKEN isn't set on Render")
    with _client() as c:
        resp = c.request(method, path, **kw)
    if resp.status_code >= 400:
        raise GitHubError(f"GitHub {method} {path}: HTTP {resp.status_code} {resp.text[:300]}")
    return resp.json() if resp.content and "json" in resp.headers.get("content-type", "") else resp.content


def repo_path(suffix: str) -> str:
    return f"/repos/{config.GITHUB_REPO}{suffix}"


def create_issue(title: str, body: str, labels: list[str]) -> tuple[int, str]:
    data = _call("POST", repo_path("/issues"), json={"title": title, "body": body, "labels": labels})
    return data["number"], data["html_url"]


def comment(number: int, body: str) -> None:
    _call("POST", repo_path(f"/issues/{number}/comments"), json={"body": body})


def find_pr(issue_number: int) -> dict | None:
    """The pull request for an issue: one that mentions it, or one Claude Code's branch for it would make."""
    pulls = _call("GET", repo_path("/pulls"), params={"state": "all", "per_page": 50, "sort": "created", "direction": "desc"})
    pat = re.compile(rf"(#{issue_number}\b|issue-{issue_number}\b|issue-{issue_number}-)")
    for pr in pulls:
        if pat.search(pr.get("body") or "") or pat.search(pr.get("head", {}).get("ref", "")):
            return pr
    return None


def open_pr_from_branch(issue_number: int, title: str) -> dict | None:
    """Claude Code sometimes pushes a branch and leaves a "Create PR" link instead of opening the pull request."""
    refs = _call("GET", repo_path(f"/git/matching-refs/heads/claude/issue-{issue_number}-"))
    if not refs:
        return None
    branch = refs[-1]["ref"].removeprefix("refs/heads/")
    return _call("POST", repo_path("/pulls"), json={
        "title": title, "head": branch, "base": "main",
        "body": f"Closes #{issue_number}\n\nOpened by the app from Claude Code's branch."})


def runs_for(sha: str) -> list[dict]:
    data = _call("GET", repo_path("/actions/runs"), params={"head_sha": sha, "per_page": 30})
    return data.get("workflow_runs", [])


def run_state(runs: list[dict], workflow_file: str) -> tuple[str, dict | None]:
    """('missing' | 'running' | 'success' | 'failure', run) for the newest run of a workflow file."""
    mine = [r for r in runs if (r.get("path") or "").endswith(workflow_file)]
    if not mine:
        return "missing", None
    run = sorted(mine, key=lambda r: r.get("run_started_at") or "", reverse=True)[0]
    if run.get("status") != "completed":
        return "running", run
    return ("success" if run.get("conclusion") == "success" else "failure"), run


def artifact_pngs(run_id: int, name: str = "shots") -> dict[str, bytes]:
    """{filename: png bytes} from a workflow run's artifact zip."""
    arts = _call("GET", repo_path(f"/actions/runs/{run_id}/artifacts")).get("artifacts", [])
    art = next((a for a in arts if a.get("name") == name), None)
    if art is None:
        return {}
    blob = _call("GET", repo_path(f"/actions/artifacts/{art['id']}/zip"))
    out = {}
    with zipfile.ZipFile(io.BytesIO(blob)) as z:
        for n in z.namelist():
            if n.lower().endswith(".png"):
                out[n.rsplit("/", 1)[-1]] = z.read(n)
    return out


def merge(pr_number: int) -> None:
    _call("PUT", repo_path(f"/pulls/{pr_number}/merge"), json={"merge_method": "squash"})
