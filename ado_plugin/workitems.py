"""Work items over the Azure DevOps REST API: WIQL to find them, the batch API
to read fields, and the plugin event builders + watcher for items assigned to
me (newly assigned, and later changed)."""
from __future__ import annotations

import datetime as dt
import logging

from .plugin import _BaseWatcher
from .util import dedupe_key, now_iso, rfc3339, trim

log = logging.getLogger("ado-plugin.workitems")

# Fields fetched for a work-item summary and for the watcher's events.
WI_FIELDS = (
    "System.Id", "System.Title", "System.WorkItemType", "System.State",
    "System.AssignedTo", "System.ChangedDate", "System.Rev", "System.TeamProject",
    "System.Tags",
)

# The link types of the parent/child hierarchy, as a work item's relations name
# them: Hierarchy-Reverse points at the parent, Hierarchy-Forward at a child.
REL_PARENT = "System.LinkTypes.Hierarchy-Reverse"
REL_CHILD = "System.LinkTypes.Hierarchy-Forward"

MY_WIQL = ("SELECT [System.Id] FROM workitems WHERE [System.AssignedTo] = @Me "
           "ORDER BY [System.ChangedDate] DESC")
# WIQL compares System.ChangedDate with DATE precision: a time-of-day literal is
# rejected ("You cannot supply a time with the date"). So {since} is a bare date
# (YYYY-MM-DD). The watcher queries from a day before its cursor — a wider window
# is harmless, as the in-memory rev tracking and the hub's dedupe drop repeats.
WATCH_WIQL = ("SELECT [System.Id] FROM workitems WHERE [System.AssignedTo] = @Me "
              "AND [System.ChangedDate] >= '{since}' ORDER BY [System.ChangedDate] DESC")


def _identity(value) -> str:
    """A work-item identity field (System.AssignedTo etc.) is usually an
    IdentityRef object, sometimes a bare string."""
    if isinstance(value, dict):
        return value.get("displayName") or value.get("uniqueName") or ""
    return value or ""


def _rev(wi: dict) -> int:
    f = wi.get("fields", {}) or {}
    return f.get("System.Rev") or wi.get("rev") or 0


def summary(wi: dict, org: str = "") -> dict:
    """A clean summary of a batch/single work-item response."""
    f = wi.get("fields", {}) or {}
    wid = wi.get("id") or f.get("System.Id")
    project = f.get("System.TeamProject") or ""
    web_url = f"https://dev.azure.com/{org}/{project}/_workitems/edit/{wid}" if org and project else ""
    return {
        "id": wid,
        "rev": _rev(wi),
        "title": f.get("System.Title") or "(no title)",
        "type": f.get("System.WorkItemType") or "",
        "state": f.get("System.State") or "",
        "assigned_to": _identity(f.get("System.AssignedTo")),
        "project": project,
        "tags": f.get("System.Tags") or "",
        "changed": f.get("System.ChangedDate") or "",
        "url": wi.get("url") or "",
        "web_url": web_url,
    }


def field_value(value):
    """A field value as the tools return it: an identity (IdentityRef) is cut
    down to id, displayName and uniqueName; anything else is unchanged."""
    if isinstance(value, dict) and ("displayName" in value or "uniqueName" in value):
        return {k: value[k] for k in ("id", "displayName", "uniqueName") if k in value}
    return value


def pick_fields(wi: dict, names) -> dict:
    """The named fields of a work-item response, by reference name (matched
    without regard to case). Azure DevOps leaves an empty field out of its
    answer, so a field the item doesn't have is None."""
    have = {k.lower(): v for k, v in (wi.get("fields", {}) or {}).items()}
    return {n: field_value(have.get(n.lower())) for n in names}


def _linked_id(url: str) -> int | None:
    """The work-item id a relation's url ends with (.../workItems/123)."""
    tail = (url or "").rstrip("/").rsplit("/", 1)[-1]
    return int(tail) if tail.isdigit() else None


def hierarchy(wi: dict) -> dict:
    """Parent and children from the `relations` of a work-item response read
    with $expand: {"parent": id or None, "children": [ids]}."""
    parent, children = None, []
    for rel in wi.get("relations") or []:
        wid = _linked_id(rel.get("url"))
        if wid is None:
            continue
        if rel.get("rel") == REL_PARENT:
            parent = wid
        elif rel.get("rel") == REL_CHILD:
            children.append(wid)
    return {"parent": parent, "children": children}


def is_link_query(res: dict) -> bool:
    """Whether a WIQL answer is that of a link query (FROM WorkItemLinks)."""
    return res.get("queryResultType") == "workItemLink" or "workItemRelations" in res


def link_rows(res: dict) -> list[dict]:
    """The rows of a link query's answer: {"source", "target", "rel"}, ids and
    the link type's reference name. Azure DevOps also lists every item on the
    source side by itself, as a row without source and rel: those are kept
    (source and rel None), as with MODE (MayContain) they are the only trace of
    an item without links."""
    rows = []
    for r in res.get("workItemRelations") or []:
        target = (r.get("target") or {}).get("id")
        if target is None:
            continue
        rows.append({"source": (r.get("source") or {}).get("id"), "target": target,
                     "rel": r.get("rel")})
    return rows


def comment_summary(c: dict) -> dict:
    """A clean summary of one work-item comment. `mentions` lists who or what
    the comment mentions, as Azure DevOps parsed it, so nobody has to take the
    text apart: a person's id is written differently in a Markdown comment
    (@<ID>, upper case) and an HTML one (data-vss-mention, lower case), hence
    the ids are lower-cased here and compare directly with `author_id`."""
    author = c.get("createdBy") or {}
    return {
        "id": c.get("id") or c.get("commentId"),
        "author": author.get("displayName") or "",
        "author_id": (author.get("id") or "").lower(),
        "created": c.get("createdDate") or "",
        "modified": c.get("modifiedDate") or "",
        "format": c.get("format") or "",
        "text": c.get("text") or "",
        "mentions": [{"type": m.get("artifactType") or "",
                      "id": str(m.get("artifactId") or "").lower()}
                     for m in c.get("mentions") or []],
    }


def _event(wi: dict, org: str, type_: str, key: str) -> dict:
    s = summary(wi, org)
    subject = f"{s['type']} {s['id']}: {s['title']}".strip()
    lines = [
        f"{s['type']} {s['id']}: {s['title']}",
        f"State: {s['state']}",
        f"Project: {s['project']}",
        f"Assigned to: {s['assigned_to']}",
        f"Changed: {s['changed']}",
    ]
    if s["tags"]:
        lines.append(f"Tags: {s['tags']}")
    if s["web_url"]:
        lines.append(s["web_url"])
    return {
        "type": type_,
        "dedupe_key": key,
        "subject": trim(subject, 200),
        "text": "\n".join(lines),
        "data": {"id": s["id"], "rev": s["rev"], "title": s["title"], "type": s["type"],
                 "state": s["state"], "assigned_to": s["assigned_to"], "project": s["project"],
                 "tags": s["tags"], "changed": s["changed"], "url": s["url"],
                 "web_url": s["web_url"]},
        "occurred_at": rfc3339(s["changed"]),
    }


def work_item_assigned_event(wi: dict, org: str = "") -> dict:
    """A workitem.assigned event: a work item newly assigned to me."""
    return _event(wi, org, "workitem.assigned", dedupe_key("ado:wi:assigned:", str(wi.get("id"))))


def work_item_updated_event(wi: dict, org: str = "") -> dict:
    """A workitem.updated event: a work item assigned to me that changed."""
    return _event(wi, org, "workitem.updated",
                  dedupe_key("ado:wi:", f"{wi.get('id')}:rev{_rev(wi)}"))


class WorkItemWatcher(_BaseWatcher):
    """Work items assigned to me (@Me) via WIQL. The first poll records the
    current assignment set as a baseline (emits nothing); later polls query by
    [System.ChangedDate] and emit a workitem.assigned for an id seen for the
    first time, or a workitem.updated when a known id's revision changed."""
    name = "work item watcher"

    def __init__(self, *args, **kw):
        super().__init__(*args, **kw)
        self.poll_seconds = self._cfg.plugin_workitems_poll_seconds
        self._known: set = set()       # ids currently known as assigned to me
        self._revs: dict = {}          # id -> last-seen System.Rev
        self._cursor = ""              # ISO instant; only items changed since it
        self._baseline_done = False

    def _assigned(self, since: str | None = None) -> list[dict]:
        if since:
            # WIQL wants a date (no time); start a day earlier for safety.
            day = (dt.date.fromisoformat(since[:10]) - dt.timedelta(days=1)).isoformat()
            query = WATCH_WIQL.format(since=day)
        else:
            query = MY_WIQL
        res = self._ado.wiql(query)
        ids = [w.get("id") for w in res.get("workItems", []) if w.get("id")]
        if not ids:
            return []
        return self._ado.work_items(ids, fields=WI_FIELDS)

    def poll(self) -> None:
        now = now_iso()
        if not self._baseline_done:
            for wi in self._assigned():
                self._known.add(wi.get("id"))
                self._revs[wi.get("id")] = _rev(wi)
            self._cursor = now
            self._baseline_done = True
            log.info("work item watcher: baseline (%d assigned)", len(self._known))
            return
        items = self._assigned(since=self._cursor)
        events = []
        for wi in items:
            wid = wi.get("id")
            if wid not in self._known:
                events.append(work_item_assigned_event(wi, self._cfg.ado_org))
            elif self._revs.get(wid) != _rev(wi):
                events.append(work_item_updated_event(wi, self._cfg.ado_org))
        if events:
            log.info("work item watcher: %d events", len(events))
            if not self._emit(events):
                return  # keep cursor/known/revs: resent next poll
        for wi in items:
            self._known.add(wi.get("id"))
            self._revs[wi.get("id")] = _rev(wi)
        self._cursor = now
