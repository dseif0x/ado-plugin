"""Pull requests over the Azure DevOps REST API (/{project}/_apis/git): the
plugin event builders + watcher for active PRs where I'm a reviewer (newly asked
to review) or a reviewer/creator whose source branch got a new commit."""
from __future__ import annotations

import logging

from .plugin import _BaseWatcher
from .util import dedupe_key, rfc3339, trim

log = logging.getLogger("ado-plugin.pullrequests")


def _commit(pr: dict) -> str:
    return ((pr.get("lastMergeSourceCommit") or {}).get("commitId")) or ""


def summary(pr: dict, org: str = "") -> dict:
    repo = pr.get("repository") or {}
    project = (repo.get("project") or {}).get("name") or ""
    repo_name = repo.get("name") or ""
    pid = pr.get("pullRequestId")
    web_url = (f"https://dev.azure.com/{org}/{project}/_git/{repo_name}/pullrequest/{pid}"
               if org and project and repo_name else "")
    return {
        "id": pid,
        "title": pr.get("title") or "(no title)",
        "status": pr.get("status") or "",
        "author": (pr.get("createdBy") or {}).get("displayName") or "",
        "repo": repo_name,
        "project": project,
        "source_branch": pr.get("sourceRefName") or "",
        "target_branch": pr.get("targetRefName") or "",
        "commit": _commit(pr),
        "created": pr.get("creationDate") or "",
        "web_url": web_url,
    }


def _event(pr: dict, org: str, type_: str, key: str) -> dict:
    s = summary(pr, org)
    subject = f"PR !{s['id']}: {s['title']}"
    lines = [
        subject,
        f"Repo: {s['project']} / {s['repo']}",
        f"Author: {s['author']}",
        f"Status: {s['status']}",
        f"Source: {s['source_branch']} -> {s['target_branch']}",
    ]
    if s["web_url"]:
        lines.append(s["web_url"])
    return {
        "type": type_,
        "dedupe_key": key,
        "subject": trim(subject, 200),
        "text": "\n".join(lines),
        "data": {"id": s["id"], "title": s["title"], "status": s["status"],
                 "author": s["author"], "repo": s["repo"], "project": s["project"],
                 "source_branch": s["source_branch"], "target_branch": s["target_branch"],
                 "commit": s["commit"], "web_url": s["web_url"]},
        "occurred_at": rfc3339(s["created"]),
    }


def pr_review_requested_event(pr: dict, org: str = "") -> dict:
    """A pullrequest.review_requested event: an active PR where I'm a reviewer,
    seen for the first time."""
    return _event(pr, org, "pullrequest.review_requested",
                  dedupe_key("ado:pr:", f"{pr.get('pullRequestId')}:reviewer"))


def pr_updated_event(pr: dict, org: str = "") -> dict:
    """A pullrequest.updated event: a PR I'm on got a new source commit."""
    return _event(pr, org, "pullrequest.updated",
                  dedupe_key("ado:pr:", f"{pr.get('pullRequestId')}:{_commit(pr)}"))


class PullRequestWatcher(_BaseWatcher):
    """Active PRs where I'm a reviewer or the creator. The first poll records the
    current set and their source commits (baseline, emits nothing); later polls
    emit a pullrequest.review_requested for a PR I'm newly a reviewer on, and a
    pullrequest.updated when a known PR's lastMergeSourceCommit changed."""
    name = "pull request watcher"

    def __init__(self, *args, **kw):
        super().__init__(*args, **kw)
        self.poll_seconds = self._cfg.plugin_pullrequests_poll_seconds
        self._seen: set = set()        # PR ids seen before
        self._commits: dict = {}       # PR id -> last-seen source commit
        self._baseline_done = False

    def _collect(self) -> dict:
        """PR id -> (pr, is_reviewer) across every watched project."""
        me = self._me_id()
        out: dict = {}
        for project in self._projects():
            for pr in self._ado.pull_requests(project, {
                    "searchCriteria.status": "active", "searchCriteria.reviewerId": me}):
                out[pr.get("pullRequestId")] = (pr, True)
            for pr in self._ado.pull_requests(project, {
                    "searchCriteria.status": "active", "searchCriteria.creatorId": me}):
                pid = pr.get("pullRequestId")
                if pid not in out:
                    out[pid] = (pr, False)
        return out

    def poll(self) -> None:
        prs = self._collect()
        if not self._baseline_done:
            self._seen = set(prs)
            self._commits = {pid: _commit(pr) for pid, (pr, _) in prs.items()}
            self._baseline_done = True
            log.info("pull request watcher: baseline (%d PRs)", len(self._seen))
            return
        events = []
        for pid, (pr, is_reviewer) in prs.items():
            if pid not in self._seen and is_reviewer:
                events.append(pr_review_requested_event(pr, self._cfg.ado_org))
            commit = _commit(pr)
            if pid in self._commits and self._commits[pid] != commit:
                events.append(pr_updated_event(pr, self._cfg.ado_org))
        if events:
            log.info("pull request watcher: %d events", len(events))
            if not self._emit(events):
                return  # keep seen/commits: resent next poll
        self._seen |= set(prs)
        for pid, (pr, _) in prs.items():
            self._commits[pid] = _commit(pr)
