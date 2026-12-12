"""Pipelines/builds over the Azure DevOps REST API (/{project}/_apis/build): the
plugin event builder + watcher for completed builds that failed."""
from __future__ import annotations

import logging

from .plugin import _BaseWatcher
from .util import dedupe_key, now_iso, rfc3339, trim

log = logging.getLogger("ado-plugin.pipelines")


def summary(build: dict, project: str = "") -> dict:
    project = project or (build.get("project") or {}).get("name") or ""
    web_url = ((build.get("_links") or {}).get("web") or {}).get("href") or ""
    return {
        "id": build.get("id"),
        "build_number": build.get("buildNumber") or "",
        "definition": (build.get("definition") or {}).get("name") or "",
        "status": build.get("status") or "",
        "result": build.get("result") or "",
        "source_branch": build.get("sourceBranch") or "",
        "project": project,
        "requested_by": (build.get("requestedFor") or {}).get("displayName") or "",
        "finished": build.get("finishTime") or "",
        "web_url": web_url,
    }


def build_failed_event(build: dict, org: str = "", project: str = "") -> dict:
    """A build.failed event for a completed build whose result is failed."""
    s = summary(build, project)
    subject = f"Build failed: {s['definition']} #{s['build_number']}"
    lines = [
        subject,
        f"Project: {s['project']}",
        f"Branch: {s['source_branch']}",
        f"Result: {s['result']}",
        f"Finished: {s['finished']}",
    ]
    if s["web_url"]:
        lines.append(s["web_url"])
    return {
        "type": "build.failed",
        "dedupe_key": dedupe_key("ado:build:", str(s["id"])),
        "subject": trim(subject, 200),
        "text": "\n".join(lines),
        "data": {"build_id": s["id"], "build_number": s["build_number"],
                 "definition": s["definition"], "result": s["result"],
                 "source_branch": s["source_branch"], "project": s["project"],
                 "web_url": s["web_url"]},
        "occurred_at": rfc3339(s["finished"]),
    }


class BuildWatcher(_BaseWatcher):
    """Failed builds per project. The first poll just records the start time as a
    baseline (emits nothing); later polls ask for completed+failed builds since
    the cursor and emit a build.failed for each one not yet seen."""
    name = "build watcher"

    def __init__(self, *args, **kw):
        super().__init__(*args, **kw)
        self.poll_seconds = self._cfg.plugin_pipelines_poll_seconds
        self._cursor = ""
        self._seen: set = set()
        self._baseline_done = False

    def poll(self) -> None:
        now = now_iso()
        if not self._baseline_done:
            self._cursor = now
            self._baseline_done = True
            log.info("build watcher: baseline (cursor %s)", self._cursor)
            return
        events = []
        ids = []
        newest = self._cursor
        for project in self._projects():
            params = {"statusFilter": "completed", "resultFilter": "failed",
                      "minTime": self._cursor, "queryOrder": "finishTimeDescending"}
            for b in self._ado.builds(project, params):
                bid = b.get("id")
                if bid in self._seen:
                    continue
                events.append(build_failed_event(b, self._cfg.ado_org, project))
                ids.append(bid)
                finished = b.get("finishTime") or ""
                if finished > newest:
                    newest = finished
        if events:
            log.info("build watcher: %d failed builds", len(events))
            if not self._emit(events):
                return  # keep cursor/seen: resent next poll
            self._seen |= set(ids)
        self._cursor = now
