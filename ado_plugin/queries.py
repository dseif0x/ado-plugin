"""Watchers over WIQL queries from the configuration (PLUGIN_WIQL_WATCHERS): each
named query is its own event type, workitem.query.<name>, sent when a work item
newly matches the query (and, with `on: change`, when a matching item changes).

A link query (FROM WorkItemLinks) is watched by its pairs: an event per new
link from a source to a target."""
from __future__ import annotations

import logging

from .config import QueryWatch
from .plugin import _BaseWatcher
from .util import dedupe_key, trim
from .workitems import (WI_FIELDS, _rev, is_link_query, item_event, link_rows, pick_fields,
                        summary)

log = logging.getLogger("ado-plugin.queries")

MAX_RESULTS = 1000   # a query matching more than this is not watched (logged)
BATCH = 200          # the batch API's limit of ids per request
FIELD_TEXT = 4000    # how much of one extra field's text goes into an event


def _key(watch: QueryWatch, what: str, wi: dict) -> str:
    # The revision is part of the key: an item that leaves the result and comes
    # back later (changed in between) is reported again, a resend is not.
    return dedupe_key("ado:wiql:", f"{watch.name}:{what}:rev{_rev(wi)}")


def _add_fields(ev: dict, watch: QueryWatch, wi: dict) -> None:
    """Puts the watch's extra fields into an event: as "<name>: <value>" lines
    at the end of the text (those that have a value) and under data.fields.
    There a dot in the reference name becomes "_", as a routine's filter and
    placeholders address data by dotted paths: data.fields.Custom_Release."""
    if not watch.fields:
        return
    picked = pick_fields(wi, watch.fields)
    for name, value in picked.items():
        if isinstance(value, str):
            picked[name] = trim(value, FIELD_TEXT)
    ev["data"]["fields"] = {name.replace(".", "_"): value for name, value in picked.items()}
    lines = []
    for name, value in picked.items():
        if isinstance(value, dict):       # a person
            value = value.get("displayName") or value.get("uniqueName") or ""
        if value not in (None, ""):
            lines.append(f"{name}: {value}")
    if lines:
        ev["text"] += "\n" + "\n".join(lines)


def query_event(watch: QueryWatch, wi: dict, org: str = "", reason: str = "entered") -> dict:
    """A workitem.query.<name> event for one work item: it newly matches the
    query (`entered`) or changed while matching it (`changed`)."""
    label = watch.title or watch.name
    ev = item_event(wi, org, watch.event_type, _key(watch, str(wi.get("id")), wi))
    what = "newly matches" if reason == "entered" else "changed while matching"
    ev["text"] = f'Query "{label}": {what}\n' + ev["text"]
    ev["subject"] = trim(f"{label}: {ev['subject']}", 200)
    ev["data"].update({"query": watch.name, "reason": reason})
    _add_fields(ev, watch, wi)
    return ev


def link_event(watch: QueryWatch, source: dict, target: dict, rel: str, org: str = "") -> dict:
    """A workitem.query.<name> event for one new link of a link query. The event
    is about the target; the source is named in the text and in data.source."""
    label = watch.title or watch.name
    s = summary(source, org)
    ev = item_event(target, org, watch.event_type,
                    _key(watch, f"{source.get('id')}-{target.get('id')}", target))
    ev["text"] = (f'Query "{label}": new link\n'
                  f"Linked from {s['type']} {s['id']}: {s['title']} ({rel})\n" + ev["text"])
    ev["subject"] = trim(f"{label}: {ev['subject']}", 200)
    ev["data"].update({"query": watch.name, "reason": "entered", "rel": rel,
                       "source": {"id": s["id"], "title": s["title"], "type": s["type"],
                                  "state": s["state"]}})
    _add_fields(ev, watch, target)
    return ev


class QueryWatcher(_BaseWatcher):
    """One configured query. The first poll records what matches as a baseline
    (emits nothing). Later polls emit for an item (or a link) that wasn't in the
    result before; one that left the result is forgotten, so it is reported
    again when it comes back. With `on: change` a matching item whose revision
    changed is reported too."""

    def __init__(self, watch: QueryWatch, *args, **kw):
        super().__init__(*args, **kw)
        self._watch = watch
        self.name = f"query watcher {watch.name}"
        self.poll_seconds = watch.poll_seconds
        # What matched at the last poll: a work-item id (or a (source, target)
        # pair of a link query) -> its revision, where `on: change` needs it.
        self._known: dict = {}
        self._baseline_done = False
        self._wiql = watch.wiql        # for a saved query: its text at the last poll

    def _query(self) -> str:
        """The WIQL to run. A saved query is read again at every poll, so an
        edit in Azure DevOps takes effect; a changed text starts a new
        baseline rather than reporting everything the new query matches."""
        w = self._watch
        if not w.saved:
            return w.wiql
        saved = self._ado.saved_query(w.project, w.saved)
        wiql = saved.get("wiql") or ""
        if saved.get("isFolder") or not wiql:
            raise RuntimeError(f"saved query {w.saved}: a folder, or without WIQL")
        if self._wiql and wiql != self._wiql and self._baseline_done:
            log.info("%s: the saved query changed: new baseline", self.name)
            self._baseline_done = False
        self._wiql = wiql
        return wiql

    def _read(self, ids) -> dict:
        ids = list(dict.fromkeys(ids))
        have = {f.lower() for f in WI_FIELDS}
        fields = WI_FIELDS + tuple(f for f in self._watch.fields if f.lower() not in have)
        out: dict = {}
        for i in range(0, len(ids), BATCH):
            for wi in self._ado.work_items(ids[i:i + BATCH], fields=fields):
                out[wi.get("id")] = wi
        return out

    def poll(self) -> None:
        w = self._watch
        res = self._ado.wiql(self._query(), project=w.project or None)
        links = is_link_query(res)
        if links:
            # Rows without a source are the source-side items by themselves.
            found = {(r["source"], r["target"]): r["rel"] for r in link_rows(res)
                     if r["source"] is not None}
        else:
            found = {x.get("id"): None for x in res.get("workItems", []) if x.get("id")}
        if len(found) > MAX_RESULTS:
            log.warning("%s: %d results, more than %d: not watched; narrow the query",
                        self.name, len(found), MAX_RESULTS)
            return
        track_revs = w.on == "change" and not links
        if not self._baseline_done:
            items = self._read(found) if track_revs else {}
            self._known = {k: _rev(items[k]) if k in items else None for k in found}
            self._baseline_done = True
            log.info("%s: baseline (%d results)", self.name, len(found))
            return
        new = [k for k in found if k not in self._known]
        if links:
            items = self._read([i for pair in new for i in pair])
        else:
            items = self._read(found if track_revs else new)
        org = self._cfg.ado_org
        events = []
        for k in new:
            if links and k[0] in items and k[1] in items:
                events.append(link_event(w, items[k[0]], items[k[1]], found[k] or "", org))
            elif not links and k in items:
                events.append(query_event(w, items[k], org, "entered"))
        if track_revs:
            for k, rev in self._known.items():
                if k in items and rev is not None and rev != _rev(items[k]):
                    events.append(query_event(w, items[k], org, "changed"))
        if events:
            log.info("%s: %d events", self.name, len(events))
            if not self._emit(events):
                return  # keep what is known: resent next poll
        self._known = {k: _rev(items[k]) if track_revs and k in items else None for k in found}
