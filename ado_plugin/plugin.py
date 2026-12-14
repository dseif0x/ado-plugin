"""agents-operator plugin mode: with AGENTS_OPERATOR_URL and
AGENTS_OPERATOR_PLUGIN_TOKEN set, ado-plugin also pushes events to the hub - work
items assigned to me, comments that mention me (opt-in), pull requests I review
or own, failed pipeline runs, and your own WIQL queries (queries.py) - next to
the MCP server, which stays as it is. Each watcher runs in a daemon
thread and never takes the server down: a failure is logged and retried with a
backoff.

Delivery is at least once: a watcher only advances its cursor once the hub has
the events, and the dedupe_keys make a resend harmless. The watchers baseline on
their first poll (emit nothing), so a restart doesn't replay old items."""
from __future__ import annotations

import logging
import threading
from typing import Any, Callable

from . import __version__
from .ado import AdoClient, AdoError
from .config import Config
from .plugin_client import PluginClient

log = logging.getLogger("ado-plugin.plugin")

Emit = Callable[[list[dict[str, Any]]], bool]

# Which PLUGIN_EVENTS token enables which event families.
KNOWN_FAMILIES = ("workitems", "mentions", "pullrequests", "pipelines")


# ---- Base watcher -------------------------------------------------------
class _BaseWatcher:
    """Common run loop: a backoff-reconnecting daemon that calls poll() on its
    interval. The account id and the project list are resolved lazily, so the
    thread can start before Azure DevOps is reachable."""
    name = "watcher"
    poll_seconds = 60
    initial_backoff = 15

    def __init__(self, cfg: Config, ado: AdoClient, emit: Emit,
                 stop: threading.Event | None = None):
        self._cfg = cfg
        self._ado = ado
        self._emit = emit
        self._stop = stop or threading.Event()
        self._me: str | None = None
        self._project_cache: list[str] | None = None

    def _me_id(self) -> str:
        if self._me is None:
            self._me = self._ado.me().get("id", "") or ""
        return self._me

    def _projects(self) -> list[str]:
        if self._cfg.projects:
            return list(self._cfg.projects)
        if self._project_cache is None:
            self._project_cache = [p.get("name") for p in self._ado.projects() if p.get("name")]
        return self._project_cache

    def poll(self) -> None:  # pragma: no cover - overridden
        raise NotImplementedError

    def run(self) -> None:
        backoff = self.initial_backoff
        while not self._stop.is_set():
            try:
                self.poll()
                backoff = self.initial_backoff
                self._stop.wait(self.poll_seconds)
            except AdoError as e:
                log.warning("%s: %s; retrying in %ds", self.name, e, backoff)
                self._stop.wait(backoff)
                backoff = min(backoff * 2, 300)
            except Exception as e:  # noqa: BLE001 - never let a watcher die
                log.warning("%s: %s; retrying in %ds", self.name, e, backoff)
                self._stop.wait(backoff)
                backoff = min(backoff * 2, 300)


# ---- Manifest -----------------------------------------------------------
def _workitem_examples() -> list[dict[str, Any]]:
    return [
        {"type": "workitem.assigned", "title": "Work item assigned to me",
         "description": "A work item was newly assigned to me",
         "example": {"type": "workitem.assigned", "dedupe_key": "ado:wi:assigned:1234",
                     "subject": "Bug 1234: Login page 500s on submit",
                     "text": "Bug 1234: Login page 500s on submit\nState: Active\nProject: Web\n"
                             "Assigned to: Me\nChanged: 2026-12-11T08:00:00Z\n"
                             "https://dev.azure.com/myorg/Web/_workitems/edit/1234",
                     "data": {"id": 1234, "title": "Login page 500s on submit", "type": "Bug",
                              "state": "Active", "project": "Web", "assigned_to": "Me"}}},
        {"type": "workitem.updated", "title": "Work item updated",
         "description": "A work item assigned to me changed",
         "example": {"type": "workitem.updated", "dedupe_key": "ado:wi:1234:rev7",
                     "subject": "Bug 1234: Login page 500s on submit",
                     "text": "Bug 1234: Login page 500s on submit\nState: Resolved\nProject: Web\n"
                             "Assigned to: Me\nChanged: 2026-12-11T10:00:00Z",
                     "data": {"id": 1234, "rev": 7, "state": "Resolved", "project": "Web"}}},
    ]


def _mention_examples() -> list[dict[str, Any]]:
    return [
        {"type": "workitem.mentioned", "title": "Mentioned in a work item",
         "description": "Someone mentioned me in a comment on a work item",
         "example": {"type": "workitem.mentioned", "dedupe_key": "ado:wi:1234:mention:9002",
                     "subject": "Mentioned in Bug 1234: Login page 500s on submit",
                     "text": "Alex Weber mentioned me in Bug 1234: Login page 500s on submit\n"
                             "State: Active\nProject: Web\nCommented: 2026-12-11T09:02:11Z\n"
                             "https://dev.azure.com/myorg/Web/_workitems/edit/1234\n\n"
                             "@<...> can you take a look?",
                     "data": {"id": 1234, "title": "Login page 500s on submit", "type": "Bug",
                              "state": "Active", "project": "Web", "comment_id": 9002,
                              "author": "Alex Weber", "format": "markdown"}}},
    ]


def _pullrequest_examples() -> list[dict[str, Any]]:
    return [
        {"type": "pullrequest.review_requested", "title": "Review requested",
         "description": "An active PR where I'm a reviewer, seen for the first time",
         "example": {"type": "pullrequest.review_requested", "dedupe_key": "ado:pr:42:reviewer",
                     "subject": "PR !42: Add retry to the uploader",
                     "text": "PR !42: Add retry to the uploader\nRepo: Web / app\nAuthor: Alex Weber\n"
                             "Status: active\nSource: refs/heads/retry -> refs/heads/main\n"
                             "https://dev.azure.com/myorg/Web/_git/app/pullrequest/42",
                     "data": {"id": 42, "title": "Add retry to the uploader", "status": "active",
                              "author": "Alex Weber", "repo": "app", "project": "Web"}}},
        {"type": "pullrequest.updated", "title": "Pull request updated",
         "description": "A PR I review or own got a new source commit",
         "example": {"type": "pullrequest.updated", "dedupe_key": "ado:pr:42:9fceb02",
                     "subject": "PR !42: Add retry to the uploader",
                     "text": "PR !42: Add retry to the uploader\nRepo: Web / app\nAuthor: Alex Weber\n"
                             "Status: active\nSource: refs/heads/retry -> refs/heads/main",
                     "data": {"id": 42, "status": "active", "repo": "app", "project": "Web",
                              "commit": "9fceb02"}}},
    ]


def _pipeline_examples() -> list[dict[str, Any]]:
    return [
        {"type": "build.failed", "title": "Pipeline run failed",
         "description": "A completed pipeline/build run that failed",
         "example": {"type": "build.failed", "dedupe_key": "ado:build:5678",
                     "subject": "Build failed: app-ci #20261211.3",
                     "text": "Build failed: app-ci #20261211.3\nProject: Web\n"
                             "Branch: refs/heads/main\nResult: failed\n"
                             "Finished: 2026-12-11T08:05:00Z\n"
                             "https://dev.azure.com/myorg/Web/_build/results?buildId=5678",
                     "data": {"build_id": 5678, "build_number": "20261211.3", "definition": "app-ci",
                              "result": "failed", "source_branch": "refs/heads/main", "project": "Web"}}},
    ]


def _query_examples(cfg: Config) -> list[dict[str, Any]]:
    out = []
    for w in cfg.plugin_query_watches:
        label = w.title or w.name
        when = "A work item newly matches the query"
        if w.on == "change":
            when += ", or changed while matching it"
        out.append(
            {"type": w.event_type, "title": label, "description": f"{when} ({w.name})",
             "example": {"type": w.event_type, "dedupe_key": f"ado:wiql:{w.name}:1234:rev7",
                         "subject": f"{label}: Bug 1234: Login page 500s on submit",
                         "text": f'Query "{label}": newly matches\n'
                                 "Bug 1234: Login page 500s on submit\nState: Active\n"
                                 "Project: Web\nAssigned to: Alex Weber\n"
                                 "Changed: 2026-12-11T08:00:00Z\n"
                                 "https://dev.azure.com/myorg/Web/_workitems/edit/1234",
                         "data": {"id": 1234, "rev": 7, "title": "Login page 500s on submit",
                                  "type": "Bug", "state": "Active", "project": "Web",
                                  "query": w.name, "reason": "entered"}}})
    return out


def manifest(cfg: Config) -> dict[str, Any]:
    events: list[dict[str, Any]] = []
    if "workitems" in cfg.plugin_events:
        events.extend(_workitem_examples())
    if "mentions" in cfg.plugin_events:
        events.extend(_mention_examples())
    if "pullrequests" in cfg.plugin_events:
        events.extend(_pullrequest_examples())
    if "pipelines" in cfg.plugin_events:
        events.extend(_pipeline_examples())
    events.extend(_query_examples(cfg))
    out: dict[str, Any] = {
        "name": cfg.plugin_name,
        "title": cfg.plugin_title,
        "description": "Azure DevOps work items, pull requests and pipelines",
        "version": __version__,
        "events": events,
    }
    if cfg.plugin_mcp_url:
        out["mcp"] = {"url": cfg.plugin_mcp_url}
        if cfg.bearer_token:
            out["mcp"]["token"] = cfg.bearer_token
    return out


# ---- Wiring -------------------------------------------------------------
def start(cfg: Config, ado: AdoClient | None = None) -> PluginClient:
    from .pipelines import BuildWatcher
    from .pullrequests import PullRequestWatcher
    from .queries import QueryWatcher
    from .workitems import MentionWatcher, WorkItemWatcher

    unknown = set(cfg.plugin_events) - set(KNOWN_FAMILIES)
    if unknown:
        log.warning("PLUGIN_EVENTS: ignoring unknown %s (known: %s)",
                    ", ".join(sorted(unknown)), ", ".join(KNOWN_FAMILIES))

    ado = ado or AdoClient(cfg)
    client = PluginClient(cfg.plugin_url, cfg.plugin_token)
    client.start(manifest(cfg))

    watchers: list[_BaseWatcher] = []
    if "workitems" in cfg.plugin_events:
        watchers.append(WorkItemWatcher(cfg, ado, client.emit))
    if "mentions" in cfg.plugin_events:
        watchers.append(MentionWatcher(cfg, ado, client.emit))
    if "pullrequests" in cfg.plugin_events:
        watchers.append(PullRequestWatcher(cfg, ado, client.emit))
    if "pipelines" in cfg.plugin_events:
        watchers.append(BuildWatcher(cfg, ado, client.emit))
    for watch in cfg.plugin_query_watches:
        watchers.append(QueryWatcher(watch, cfg, ado, client.emit))

    for w in watchers:
        threading.Thread(target=w.run, name=w.name.replace(" ", "-"), daemon=True).start()
    log.info("agents-operator plugin: %s, events: %s", cfg.plugin_url,
             ", ".join(e["type"] for e in manifest(cfg)["events"]) or "none")
    return client
