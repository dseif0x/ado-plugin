"""Azure DevOps MCP server: work items, pull requests and pipelines over
Streamable HTTP, guarded by a static bearer token.

Auth to Azure DevOps is a Personal Access Token (ADO_PAT) sent as HTTP Basic
(empty username, PAT as the password). See ado.py."""
from __future__ import annotations

import functools
import logging

import uvicorn
from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse, PlainTextResponse

from .ado import AdoClient, AdoError
from .config import Config
from . import pipelines, pullrequests, workitems

log = logging.getLogger("ado-plugin")


class BearerAuth(BaseHTTPMiddleware):
    """Rejects any request without `Authorization: Bearer <token>`, except the
    unauthenticated health check."""

    def __init__(self, app, token: str):
        super().__init__(app)
        self._expected = f"Bearer {token}"

    async def dispatch(self, request: Request, call_next):
        if request.url.path == "/healthz":
            return await call_next(request)
        if request.headers.get("authorization", "") != self._expected:
            return JSONResponse({"error": "unauthorized"}, status_code=401)
        return await call_next(request)


def _guard(fn):
    """Turns Azure DevOps failures into clean MCP tool errors instead of stack
    traces, so the agent sees a readable message. functools.wraps keeps fn's
    signature (via __wrapped__), so FastMCP builds the real parameter schema
    rather than (*args, **kwargs)."""
    @functools.wraps(fn)
    def wrapped(*args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except AdoError as e:
            raise RuntimeError(str(e)) from None
    return wrapped


def build(cfg: Config, ado: AdoClient | None = None) -> FastMCP:
    mcp = FastMCP("azuredevops", host=cfg.host, port=cfg.port)
    ado = ado or AdoClient(cfg)
    org = cfg.ado_org
    enabled = lambda name: name not in cfg.disabled_tools  # noqa: E731

    # Every tool is registered as reading or as writing; there is no neutral
    # decorator, so a new tool can't skip the choice. Read-only mode hides the
    # writing ones by this mark, not by their names.
    def _register(fn, writes: bool):
        if enabled(fn.__name__) and not (writes and cfg.read_only):
            mcp.tool(annotations=ToolAnnotations(readOnlyHint=not writes))(_guard(fn))
        return fn

    def read_tool(fn):
        """A tool that only reads from Azure DevOps."""
        return _register(fn, writes=False)

    def write_tool(fn):
        """A tool that changes something in Azure DevOps (creates, updates,
        comments): hidden when ADO_PLUGIN_READ_ONLY is set."""
        return _register(fn, writes=True)

    # ---- account & projects --------------------------------------------
    @read_tool
    def ado_whoami() -> dict:
        """Read-only: the authenticated Azure DevOps identity and the org."""
        u = ado.me()
        account = (u.get("properties", {}) or {}).get("Account", {}) or {}
        return {"id": u.get("id"), "display_name": u.get("providerDisplayName"),
                "account": account.get("$value"), "descriptor": u.get("descriptor"),
                "org": org}

    @read_tool
    def project_list() -> list[dict]:
        """List the projects in the organisation (id, name, state, description)."""
        return [{"id": p.get("id"), "name": p.get("name"), "state": p.get("state"),
                 "description": p.get("description")} for p in ado.projects()]

    @read_tool
    def repo_list(project: str) -> list[dict]:
        """List the Git repositories in a project (id, name, default_branch, url)."""
        return [{"id": r.get("id"), "name": r.get("name"),
                 "default_branch": r.get("defaultBranch"), "url": r.get("webUrl")}
                for r in ado.repositories(project)]

    # ---- work items ----------------------------------------------------
    @read_tool
    def wi_my(limit: int = 50) -> list[dict]:
        """List the work items assigned to me (newest change first)."""
        res = ado.wiql(workitems.MY_WIQL)
        ids = [w.get("id") for w in res.get("workItems", []) if w.get("id")][:max(1, limit)]
        return [workitems.summary(wi, org) for wi in ado.work_items(ids, fields=workitems.WI_FIELDS)]

    def run_query(wiql: str, fields, project: str, team: str, top: int,
                  time_precision: bool) -> list[dict]:
        """Runs WIQL for wi_query and wi_saved_query and shapes the result."""
        limit = max(1, min(top, workitems.MAX_QUERY_RESULTS))
        res = ado.wiql(wiql, project=project or None, team=team or None, top=limit,
                       time_precision=time_precision)

        def read(ids: list[int]) -> dict:
            ids = list(dict.fromkeys(ids))
            return {wi.get("id"): wi for wi in ado.work_items(ids, fields=fields)} if ids else {}

        if workitems.is_link_query(res):
            rows = workitems.link_rows(res)[:limit]
            if fields:
                items = read([r["target"] for r in rows])
                for r in rows:
                    r["fields"] = workitems.pick_fields(items.get(r["target"], {}), fields)
            return rows
        ids = [w.get("id") for w in res.get("workItems", []) if w.get("id")][:limit]
        if fields:
            items = read(ids)
            return [{"id": i, "fields": workitems.pick_fields(items.get(i, {}), fields)} for i in ids]
        return [workitems.summary(wi, org) for wi in ado.work_items(ids, fields=workitems.WI_FIELDS)]

    @read_tool
    def wi_query(wiql: str, fields: list[str] | None = None, project: str = "",
                 team: str = "", top: int = 200, time_precision: bool = False) -> list[dict]:
        """Run a raw WIQL query (`top` results, default 200, at most 1000). A
        query over work items
        (SELECT [System.Id] FROM WorkItems WHERE ...) returns a summary per item;
        with `fields` it returns {"id", "fields"} instead, with the named fields
        by reference name (e.g. System.State, Custom.Release; null if the item
        has none). A link query (FROM WorkItemLinks) returns one row per link:
        {"source", "target", "rel"} with the two ids and the link type; a row
        without source is a source-side item by itself. With `fields`, each row
        also has the fields of its target. `project` runs the query in that
        project, which the @project macro needs; without it the query covers
        the organisation. `team` (with `project`) is for a team's macros such
        as @CurrentIteration. `time_precision` compares date fields by the
        second, so a query may name a time of day; otherwise only days."""
        return run_query(wiql, fields, project, team, top, time_precision)

    @read_tool
    def wi_saved_query(project: str, query: str, fields: list[str] | None = None,
                       team: str = "", top: int = 200,
                       time_precision: bool = False) -> list[dict]:
        """Run a query saved in Azure DevOps, named by its id or its path in the
        project (e.g. "Shared Queries/Web team/Open bugs"). The query's own
        columns are not used: the result is that of wi_query for the saved
        WIQL, with the same `fields`, `team`, `top` and `time_precision`."""
        saved = ado.saved_query(project, query)
        if saved.get("isFolder"):
            raise ValueError(f"{saved.get('path') or query} is a folder of queries, not a query")
        if not saved.get("wiql"):
            raise ValueError(f"Azure DevOps returned no WIQL for the query {query}")
        return run_query(saved["wiql"], fields, project, team, top, time_precision)

    @read_tool
    def wi_get(id: int, fields: list[str] | None = None, relations: bool = False,
               as_of: str = "") -> dict:
        """Read one work item by id. Without options: a summary (title, type,
        state, assignee, project, tags, last change). `fields` adds the named
        fields under "fields", by reference name (e.g. System.Description,
        Custom.Release); one the item doesn't have is null. `relations` adds
        "parent" (an id or null), "children" (ids) and "links" (every other
        link: related work items by id, pull requests and the like by url). `as_of` reads the item as
        it was at that time (ISO-8601, UTC, e.g. 2026-12-10T12:30:08Z)."""
        wi = ado.work_item(id, as_of=as_of or None)
        out = workitems.summary(wi, org)
        if fields:
            out["fields"] = workitems.pick_fields(wi, fields)
        if relations:
            out.update(workitems.hierarchy(wi))
        return out

    @write_tool
    def wi_create(project: str, type: str, title: str, description: str = "",
                  assigned_to: str = "", fields: dict | None = None) -> dict:
        """Create a work item in a project. `type` is the work-item type name
        (e.g. Bug, Task, "User Story"). `assigned_to` is a user's display name or
        unique name; `fields` adds any extra System.*/Microsoft.* fields by their
        reference name."""
        patch = [{"op": "add", "path": "/fields/System.Title", "value": title}]
        if description:
            patch.append({"op": "add", "path": "/fields/System.Description", "value": description})
        if assigned_to:
            patch.append({"op": "add", "path": "/fields/System.AssignedTo", "value": assigned_to})
        for k, v in (fields or {}).items():
            patch.append({"op": "add", "path": f"/fields/{k}", "value": v})
        return workitems.summary(ado.create_work_item(project, type, patch), org)

    @write_tool
    def wi_update(id: int, fields: dict) -> dict:
        """Change fields of a work item by id. `fields` maps reference names to
        values, e.g. {"System.State": "Resolved", "System.AssignedTo": "me@x"}."""
        patch = [{"op": "add", "path": f"/fields/{k}", "value": v} for k, v in fields.items()]
        return workitems.summary(ado.update_work_item(id, patch), org)

    @write_tool
    def wi_comment(project: str, id: int, text: str) -> dict:
        """Add a comment to a work item (in the item's project)."""
        out = ado.add_work_item_comment(project, id, text)
        return {"id": out.get("id"), "work_item_id": id, "text": out.get("text", text)}

    @read_tool
    def wi_comments(project: str, id: int, top: int = 10, continuation_token: str = "") -> dict:
        """Read the comments of a work item (in the item's project), newest
        first, at most `top`. Each has id, author and author_id, created,
        modified, format (markdown or html), text and `mentions`: the people
        (type Person, id as in author_id) and items the comment mentions.
        `total` counts all comments of the item. If there are older ones,
        `continuation_token` is set: pass it back to read the next page."""
        res = ado.work_item_comments(project, id, top=max(1, top),
                                     continuation_token=continuation_token or None)
        return {"work_item_id": id, "total": res.get("totalCount", 0),
                "comments": [workitems.comment_summary(c) for c in res.get("comments", [])],
                "continuation_token": res.get("continuationToken") or ""}

    # ---- pull requests -------------------------------------------------
    @read_tool
    def pr_list(project: str, status: str = "active", mine: bool = True) -> list[dict]:
        """List pull requests in a project. `status` is active, completed,
        abandoned or all. With `mine`, only PRs I review or created; otherwise
        every PR with that status."""
        params = {"searchCriteria.status": status}
        if not mine:
            return [pullrequests.summary(pr, org) for pr in ado.pull_requests(project, params)]
        me = ado.me().get("id", "")
        out: dict = {}
        for role in ("reviewerId", "creatorId"):
            for pr in ado.pull_requests(project, {**params, f"searchCriteria.{role}": me}):
                out[pr.get("pullRequestId")] = pr
        return [pullrequests.summary(pr, org) for pr in out.values()]

    @read_tool
    def pr_get(project: str, repo: str, id: int) -> dict:
        """Read one pull request by project, repository (name or id) and PR id."""
        return pullrequests.summary(ado.pull_request(project, repo, id), org)

    @read_tool
    def pr_threads(project: str, repo: str, id: int) -> list[dict]:
        """List the comment threads on a pull request (id, status, comments)."""
        out = []
        for t in ado.pr_threads(project, repo, id):
            out.append({"id": t.get("id"), "status": t.get("status"),
                        "comments": [{"author": (c.get("author") or {}).get("displayName"),
                                      "content": c.get("content"),
                                      "published": c.get("publishedDate")}
                                     for c in t.get("comments", [])]})
        return out

    @write_tool
    def pr_comment(project: str, repo: str, id: int, text: str) -> dict:
        """Add a comment (a new thread) to a pull request."""
        out = ado.create_pr_thread(project, repo, id, text)
        return {"thread_id": out.get("id"), "pull_request_id": id, "status": out.get("status")}

    # ---- pipelines / builds --------------------------------------------
    @read_tool
    def pipeline_runs(project: str, result: str | None = None, top: int = 20) -> list[dict]:
        """List recent pipeline/build runs in a project (newest finish first).
        `result` filters by outcome: succeeded, failed, canceled,
        partiallySucceeded."""
        params = {"queryOrder": "finishTimeDescending", "$top": max(1, top)}
        if result:
            params["statusFilter"] = "completed"
            params["resultFilter"] = result
        return [pipelines.summary(b) for b in ado.builds(project, params)]

    @read_tool
    def build_get(project: str, id: int) -> dict:
        """Read one build/pipeline run by id."""
        return pipelines.summary(ado.build(project, id))

    @read_tool
    def build_log(project: str, id: int) -> dict:
        """Read a build's logs: the list of logs and the text of the last one."""
        logs = ado.build_logs(project, id)
        meta = [{"id": log.get("id"), "line_count": log.get("lineCount"),
                 "created": log.get("createdOn")} for log in logs]
        content = ""
        if logs:
            content = ado.build_log_content(project, id, logs[-1].get("id"))
        return {"build_id": id, "logs": meta, "last_log": content}

    mcp._ado = ado
    return mcp


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    cfg = Config.from_env()
    ado = AdoClient(cfg)

    mcp = build(cfg, ado=ado)
    app = mcp.streamable_http_app()
    app.add_middleware(BearerAuth, token=cfg.bearer_token)

    async def healthz(_req: Request):
        return PlainTextResponse("ok")

    app.add_route("/healthz", healthz, methods=["GET"])

    if cfg.plugin_enabled:
        from . import plugin
        plugin.start(cfg, ado)
    elif cfg.plugin_url or cfg.plugin_token:
        log.warning("plugin mode off: needs both AGENTS_OPERATOR_URL and AGENTS_OPERATOR_PLUGIN_TOKEN")

    log.info("ado-plugin listening on %s:%s (mcp at /mcp); org %s%s", cfg.host, cfg.port, cfg.ado_org,
             "; read-only (no tool that writes)" if cfg.read_only else "")
    uvicorn.run(app, host=cfg.host, port=cfg.port, log_level="info")


if __name__ == "__main__":
    main()
