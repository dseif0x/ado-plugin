"""Work items over the Azure DevOps REST API: WIQL to find them, the batch API
to read fields, and the plugin event builders + watchers for items assigned to
me (newly assigned, and later changed) and for comments that mention me."""
from __future__ import annotations

import datetime as dt
import logging

from .ado import AdoError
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

MAX_QUERY_RESULTS = 1000   # the most wi_query returns, whatever `top` asks for

MY_WIQL = ("SELECT [System.Id] FROM workitems WHERE [System.AssignedTo] = @Me "
           "ORDER BY [System.ChangedDate] DESC")
# WIQL compares System.ChangedDate with DATE precision: a time-of-day literal is
# rejected ("You cannot supply a time with the date"). So {since} is a bare date
# (YYYY-MM-DD). The watcher queries from a day before its cursor — a wider window
# is harmless, as the in-memory rev tracking and the hub's dedupe drop repeats.
# {projects} is project_clause(): empty, or a limit to the watched projects.
WATCH_WIQL = ("SELECT [System.Id] FROM workitems WHERE [System.AssignedTo] = @Me "
              "AND [System.ChangedDate] >= '{since}'{projects} "
              "ORDER BY [System.ChangedDate] DESC")
BASELINE_WIQL = ("SELECT [System.Id] FROM workitems WHERE [System.AssignedTo] = @Me"
                 "{projects} ORDER BY [System.ChangedDate] DESC")


def project_clause(projects) -> str:
    """A WIQL condition limiting a query to these projects (ADO_PROJECTS), to
    append to a WHERE clause; empty for no limit."""
    if not projects:
        return ""
    names = ", ".join("'" + p.replace("'", "''") + "'" for p in projects)
    return f" AND [System.TeamProject] IN ({names})"

# Items with a comment that mentions me (@RecentMentions is the macro behind the
# web UI's "Mentioned" pivot) that changed since {since}, a bare date like in
# WATCH_WIQL. A hit only says the item has such a comment somewhere in the
# recent past and changed since: which comment, and whether it is new, the
# watcher reads from the comments.
MENTIONS_WIQL = ("SELECT [System.Id] FROM workitems WHERE [System.Id] IN (@RecentMentions) "
                 "AND [System.ChangedDate] >= '{since}'{projects} "
                 "ORDER BY [System.ChangedDate] DESC")
MENTION_FIELDS = WI_FIELDS + ("System.CommentCount",)
MENTION_COMMENTS = 20     # the size of a page of an item's comments
MENTION_PAGES = 5         # how many pages of them a poll reads at most
MENTION_TEXT = 8000       # how much of the comment goes into the event's text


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
    """The `relations` of a work-item response read with $expand:
    {"parent": id or None, "children": [ids], "links": [...]}. `links` is
    every other relation: {"type", "rel", "id"} for a link to a work item
    (Related, Duplicate, ...), {"type", "rel", "url"} for anything else (a
    pull request, a commit, an attachment)."""
    parent, children, links = None, [], []
    for rel in wi.get("relations") or []:
        url, kind = rel.get("url") or "", rel.get("rel") or ""
        wid = _linked_id(url) if "/workitems/" in url.lower() else None
        if wid is not None and kind == REL_PARENT:
            parent = wid
        elif wid is not None and kind == REL_CHILD:
            children.append(wid)
        elif url:
            link = {"type": (rel.get("attributes") or {}).get("name") or kind, "rel": kind}
            link.update({"id": wid} if wid is not None else {"url": url})
            links.append(link)
    return {"parent": parent, "children": children, "links": links}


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


def item_event(wi: dict, org: str, type_: str, key: str) -> dict:
    """An event about one work item: its summary as subject, text and data."""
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
    return item_event(wi, org, "workitem.assigned", dedupe_key("ado:wi:assigned:", str(wi.get("id"))))


def work_item_updated_event(wi: dict, org: str = "") -> dict:
    """A workitem.updated event: a work item assigned to me that changed."""
    return item_event(wi, org, "workitem.updated",
                  dedupe_key("ado:wi:", f"{wi.get('id')}:rev{_rev(wi)}"))


def work_item_mentioned_event(wi: dict, comment: dict, org: str = "",
                              edited: bool = False) -> dict:
    """A workitem.mentioned event: someone mentioned me in a comment on a work
    item. One event per comment. `edited`: the mention was added by editing an
    older comment; the event then happened when it was edited."""
    s = summary(wi, org)
    c = comment_summary(comment)
    lines = [
        f"{c['author'] or 'Someone'} mentioned me in {s['type']} {s['id']}: {s['title']}",
        f"State: {s['state']}",
        f"Project: {s['project']}",
        f"Commented: {c['created']}",
    ]
    if edited:
        lines.append(f"Edited: {c['modified']}")
    if s["web_url"]:
        lines.append(s["web_url"])
    lines += ["", trim(c["text"], MENTION_TEXT)]
    return {
        "type": "workitem.mentioned",
        "dedupe_key": dedupe_key("ado:wi:", f"{s['id']}:mention:{c['id']}"),
        "subject": trim(f"Mentioned in {s['type']} {s['id']}: {s['title']}", 200),
        "text": "\n".join(lines),
        "data": {"id": s["id"], "title": s["title"], "type": s["type"], "state": s["state"],
                 "project": s["project"], "comment_id": c["id"], "author": c["author"],
                 "author_id": c["author_id"], "created": c["created"], "format": c["format"],
                 "edited": edited, "web_url": s["web_url"]},
        "occurred_at": rfc3339(c["modified"] if edited else c["created"]),
    }


class WorkItemWatcher(_BaseWatcher):
    """Work items assigned to me (@Me) via WIQL, in the watched projects
    (ADO_PROJECTS) if any are set. The first poll records the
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
            query = WATCH_WIQL.format(since=day, projects=project_clause(self._cfg.projects))
        else:
            query = BASELINE_WIQL.format(projects=project_clause(self._cfg.projects))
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


class MentionWatcher(_BaseWatcher):
    """Comments on work items that mention me (not my own). A poll asks WIQL for
    the items I'm mentioned in that changed lately and reads their fields in one
    batch; only for an item that changed since its comments were last read does
    it read the newest comments, and it emits a workitem.mentioned for each one
    created since the cursor that mentions me. A comment that is older but was
    edited since the cursor counts too, if the edit added the mention: its last
    version from before the cursor didn't name me. The first poll records the
    current items as a baseline (emits nothing)."""
    name = "mention watcher"

    def __init__(self, *args, **kw):
        super().__init__(*args, **kw)
        self.poll_seconds = self._cfg.plugin_mentions_poll_seconds
        self._marks: dict = {}         # id -> _mark(item) when its comments were last read
        self._sent: set = set()        # ids of the comments already emitted
        self._cursor = ""              # ISO instant; only comments created since it
        self._baseline_done = False

    @staticmethod
    def _mark(wi: dict) -> tuple:
        """What changes when an item gets a comment."""
        f = wi.get("fields", {}) or {}
        return (_rev(wi), f.get("System.ChangedDate"), f.get("System.CommentCount"))

    def _candidates(self, since: str) -> list[dict]:
        # WIQL wants a date (no time); start a day earlier for safety.
        day = (dt.date.fromisoformat(since[:10]) - dt.timedelta(days=1)).isoformat()
        res = self._ado.wiql(MENTIONS_WIQL.format(
            since=day, projects=project_clause(self._cfg.projects)))
        ids = [w.get("id") for w in res.get("workItems", []) if w.get("id")][:200]
        if not ids:
            return []
        return self._ado.work_items(ids, fields=MENTION_FIELDS)

    def _new_mentions(self, wi: dict, me: str) -> list[tuple[dict, bool]]:
        """The comments on one item that newly mention me: (comment, edited).
        Reads the newest page, and older ones while a page still reaches back
        to the cursor (comments come newest first)."""
        project = (wi.get("fields", {}) or {}).get("System.TeamProject") or ""
        out, token = [], None
        for _ in range(MENTION_PAGES):
            res = self._ado.work_item_comments(project, wi.get("id"), top=MENTION_COMMENTS,
                                               continuation_token=token)
            comments = res.get("comments", [])
            for c in comments:
                s = comment_summary(c)
                if s["id"] in self._sent or s["author_id"] == me:
                    continue
                if not any(m["id"] == me for m in s["mentions"]):
                    continue
                if rfc3339(s["created"]) >= self._cursor:
                    out.append((c, False))
                elif (rfc3339(s["modified"]) >= self._cursor
                      and self._mention_added_by_edit(project, wi.get("id"), s["id"], me)):
                    out.append((c, True))
            token = res.get("continuationToken")
            if not token or not comments:
                break
            if rfc3339(comment_summary(comments[-1])["created"]) < self._cursor:
                break
        return out

    def _mention_added_by_edit(self, project: str, wid, comment_id, me: str) -> bool:
        """Whether a comment from before the cursor, edited since, got its
        mention of me by that edit: its last version from before the cursor
        doesn't contain my id (a mention is written with it in both formats).
        When in doubt it is not reported: an old mention is not news."""
        try:
            versions = self._ado.work_item_comment_versions(project, wid, comment_id)
        except AdoError as e:
            log.warning("mention watcher: versions of comment %s on %s: %s", comment_id, wid, e)
            return False
        before = [v for v in versions
                  if rfc3339(v.get("modifiedDate") or v.get("createdDate") or "") < self._cursor]
        if not before:
            return False
        last = max(before, key=lambda v: v.get("version") or 0)
        return me not in (last.get("text") or "").lower()

    def poll(self) -> None:
        now = now_iso()
        items = self._candidates(self._cursor or now)
        if not self._baseline_done:
            self._marks = {wi.get("id"): self._mark(wi) for wi in items}
            self._cursor = now
            self._baseline_done = True
            log.info("mention watcher: baseline (%d items)", len(self._marks))
            return
        me = (self._me_id() or "").lower()
        if not me:
            self._me = None            # ask again next time
            raise RuntimeError("Azure DevOps named no account id to look for in mentions")
        events, sent = [], []
        for wi in items:
            if self._marks.get(wi.get("id")) == self._mark(wi):
                continue               # unchanged since its comments were read
            for c, edited in self._new_mentions(wi, me):
                events.append(work_item_mentioned_event(wi, c, self._cfg.ado_org, edited))
                sent.append(comment_summary(c)["id"])
        if events:
            log.info("mention watcher: %d events", len(events))
            if not self._emit(events):
                return  # keep cursor/marks/sent: resent next poll
        for wi in items:
            self._marks[wi.get("id")] = self._mark(wi)
        self._sent.update(sent)
        self._cursor = now
