"""A thin Azure DevOps REST client over `requests`: Personal Access Token auth
(HTTP Basic, empty username, PAT as the password), api-version on every call,
and a bounded retry on 429/5xx with the Retry-After header.

All paths hang off https://dev.azure.com/{org}; the project-scoped resources
(git, build, work-item create/comment) take a `/{project}/_apis/...` path."""
from __future__ import annotations

import base64
import functools
import json as _json
import logging
import time
from typing import Any, Iterable
from urllib.parse import quote

import requests

from .config import API_VERSION, Config

log = logging.getLogger("ado-plugin.ado")

MAX_RETRIES = 4
JSON_PATCH = "application/json-patch+json"
BATCH_IDS = 200       # the work-item batch API's limit of ids per request
# The work-item comments API is still a preview surface in 7.1.
COMMENTS_API_VERSION = "7.1-preview.4"
COMMENT_VERSIONS_API_VERSION = "7.1-preview.1"


class AdoError(RuntimeError):
    """An Azure DevOps request failed. `status` is the HTTP status; `message`
    the service's error message when it gives one."""

    def __init__(self, status: int, message: str):
        super().__init__(f"Azure DevOps {status}: {message}")
        self.status = status
        self.ado_message = message


class ReadOnlyError(AdoError):
    """A call that would change something in Azure DevOps was refused because
    the server is read-only (ADO_PLUGIN_READ_ONLY). Nothing was sent."""

    def __init__(self, what: str):
        RuntimeError.__init__(
            self, f"ado-plugin is read-only (ADO_PLUGIN_READ_ONLY): {what} was not sent to Azure DevOps")
        self.status = 0
        self.ado_message = "read-only"


def _writes(fn):
    """Marks a client method that changes something in Azure DevOps. In
    read-only mode it is refused here, whichever tool calls it: the second
    line of defence behind the tools' own read/write mark."""
    @functools.wraps(fn)
    def wrapped(self, *args, **kwargs):
        if self._cfg.read_only:
            raise ReadOnlyError(fn.__name__)
        return fn(self, *args, **kwargs)
    wrapped.writes = True
    return wrapped


class AdoClient:
    def __init__(self, cfg: Config, timeout: float = 30):
        self._cfg = cfg
        self._base = cfg.base_url.rstrip("/")
        self._timeout = timeout
        self._session = requests.Session()
        # Basic auth with an empty username and the PAT as the password.
        token = base64.b64encode((":" + cfg.ado_pat).encode()).decode()
        self._auth = "Basic " + token

    def _url(self, path: str) -> str:
        if path.startswith("http"):
            return path
        return self._base + "/" + path.lstrip("/")

    def request(self, method: str, path: str, *, params: dict | None = None,
                body: Any = None, api_version: str | None = API_VERSION,
                content_type: str = "application/json") -> requests.Response:
        # GET reads; POST reads too (WIQL, the batch API), so the writing POSTs
        # carry @_writes. Any other verb changes something.
        if self._cfg.read_only and method.upper() not in ("GET", "POST"):
            raise ReadOnlyError(f"{method.upper()} {path}")
        url = self._url(path)
        params = dict(params or {})
        if api_version and "api-version" not in params:
            params["api-version"] = api_version
        data = None if body is None else _json.dumps(body).encode()
        delay = 1.0
        resp = None
        for attempt in range(MAX_RETRIES + 1):
            headers = {"Authorization": self._auth, "Accept": "application/json"}
            if data is not None:
                headers["Content-Type"] = content_type
            resp = self._session.request(method, url, params=params, data=data,
                                         headers=headers, timeout=self._timeout)
            if resp.status_code in (429, 503, 504) and attempt < MAX_RETRIES:
                wait = float(resp.headers.get("Retry-After", delay))
                log.warning("ADO %s %s -> %s, retrying in %.0fs", method, path, resp.status_code, wait)
                time.sleep(min(wait, 60))
                delay = min(delay * 2, 60)
                continue
            if not resp.ok:
                raise _error(resp)
            return resp
        raise _error(resp)

    def get(self, path: str, *, params: dict | None = None,
            api_version: str | None = API_VERSION) -> dict:
        return self.request("GET", path, params=params, api_version=api_version).json()

    def post(self, path: str, body: Any = None, *, params: dict | None = None,
             api_version: str | None = API_VERSION,
             content_type: str = "application/json") -> dict:
        resp = self.request("POST", path, body=body, params=params,
                            api_version=api_version, content_type=content_type)
        return resp.json() if resp.content else {}

    def patch(self, path: str, body: Any, *, params: dict | None = None,
              api_version: str | None = API_VERSION,
              content_type: str = "application/json") -> dict:
        resp = self.request("PATCH", path, body=body, params=params,
                            api_version=api_version, content_type=content_type)
        return resp.json() if resp.content else {}

    # ---- account & projects --------------------------------------------
    def me(self) -> dict:
        """The authenticated identity from /_apis/connectionData: {id, descriptor,
        providerDisplayName, properties.Account}."""
        data = self.get("/_apis/connectionData", api_version="7.1-preview.1")
        return data.get("authenticatedUser", {}) or {}

    def projects(self) -> list[dict]:
        return self.get("/_apis/projects").get("value", [])

    def repositories(self, project: str) -> list[dict]:
        return self.get(f"/{project}/_apis/git/repositories").get("value", [])

    # ---- work items ----------------------------------------------------
    def wiql(self, query: str, project: str | None = None, team: str | None = None,
             top: int | None = None, time_precision: bool = False) -> dict:
        """Run a WIQL query. Org-level by default; pass a project to scope it
        (@project), and a team in it for the team's macros (@CurrentIteration).
        `top` caps the results; `time_precision` compares date fields by the
        second instead of by the day. Returns {workItems: [{id, url}], ...}; a
        link query (FROM WorkItemLinks) returns
        {workItemRelations: [{rel, source: {id}, target: {id}}], ...}."""
        if team and not project:
            raise ValueError("a team needs its project")
        scope = "".join(f"/{part}" for part in (project, team) if part)
        params: dict[str, Any] = {}
        if top:
            params["$top"] = top
        if time_precision:
            params["timePrecision"] = "true"
        return self.post(f"{scope}/_apis/wit/wiql", {"query": query}, params=params)

    def saved_query(self, project: str, query: str) -> dict:
        """A query saved in a project, by its id or its path ("Shared
        Queries/Web team/Open bugs"), with its WIQL text:
        {id, name, path, isFolder, queryType, wiql, ...}."""
        return self.get(f"/{project}/_apis/wit/queries/{quote(query, safe='/')}",
                        params={"$expand": "wiql"})

    def work_items(self, ids: Iterable[int], fields: Iterable[str] | None = None) -> list[dict]:
        """Batch-get work items with the given fields; the API takes 200 ids
        per request, so a longer list is read in several."""
        ids = [i for i in ids]
        out: list[dict] = []
        for start in range(0, len(ids), BATCH_IDS):
            body: dict[str, Any] = {"ids": ids[start:start + BATCH_IDS]}
            if fields:
                body["fields"] = list(fields)
            out.extend(self.post("/_apis/wit/workitemsbatch", body).get("value", []))
        return out

    def work_item(self, id: int, as_of: str | None = None) -> dict:
        """One work item with all fields and relations. `as_of` (an ISO-8601 UTC
        date-time) reads it as it was at that time."""
        params = {"$expand": "all"}
        if as_of:
            params["asOf"] = as_of
        return self.get(f"/_apis/wit/workitems/{id}", params=params)

    @_writes
    def create_work_item(self, project: str, type: str, patch: list[dict]) -> dict:
        """Create a work item via a JSON-Patch document. `type` is the work-item
        type name, e.g. Bug or "User Story" (the URL carries a leading $)."""
        return self.post(f"/{project}/_apis/wit/workitems/${type}", patch,
                         content_type=JSON_PATCH)

    @_writes
    def update_work_item(self, id: int, patch: list[dict]) -> dict:
        return self.patch(f"/_apis/wit/workitems/{id}", patch, content_type=JSON_PATCH)

    @_writes
    def add_work_item_comment(self, project: str, id: int, text: str) -> dict:
        return self.post(f"/{project}/_apis/wit/workItems/{id}/comments", {"text": text},
                        api_version=COMMENTS_API_VERSION)

    def work_item_comments(self, project: str, id: int, top: int = 10,
                           continuation_token: str | None = None) -> dict:
        """The comments of a work item, newest first:
        {totalCount, count, comments: [{id, text, format, createdBy, createdDate,
        modifiedDate, mentions, ...}], continuationToken}. The token of one
        answer asks for the next (older) page."""
        params = {"$top": top, "order": "desc"}
        if continuation_token:
            params["continuationToken"] = continuation_token
        return self.get(f"/{project}/_apis/wit/workItems/{id}/comments", params=params,
                        api_version=COMMENTS_API_VERSION)

    def work_item_comment_versions(self, project: str, id: int, comment_id: int) -> list[dict]:
        """Every version of one comment: [{version, text, modifiedDate, ...}]."""
        data = self.get(f"/{project}/_apis/wit/workItems/{id}/comments/{comment_id}/versions",
                        api_version=COMMENT_VERSIONS_API_VERSION)
        return data.get("value", []) if isinstance(data, dict) else list(data or [])

    # ---- pull requests -------------------------------------------------
    def pull_requests(self, project: str, params: dict) -> list[dict]:
        return self.get(f"/{project}/_apis/git/pullrequests", params=params).get("value", [])

    def pull_request(self, project: str, repo: str, id: int) -> dict:
        return self.get(f"/{project}/_apis/git/repositories/{repo}/pullrequests/{id}")

    def pr_threads(self, project: str, repo: str, id: int) -> list[dict]:
        return self.get(
            f"/{project}/_apis/git/repositories/{repo}/pullRequests/{id}/threads").get("value", [])

    @_writes
    def create_pr_thread(self, project: str, repo: str, id: int, text: str) -> dict:
        body = {"comments": [{"parentCommentId": 0, "content": text, "commentType": "text"}],
                "status": "active"}
        return self.post(
            f"/{project}/_apis/git/repositories/{repo}/pullRequests/{id}/threads", body)

    # ---- builds / pipelines --------------------------------------------
    def builds(self, project: str, params: dict) -> list[dict]:
        return self.get(f"/{project}/_apis/build/builds", params=params).get("value", [])

    def build(self, project: str, id: int) -> dict:
        return self.get(f"/{project}/_apis/build/builds/{id}")

    def build_logs(self, project: str, id: int) -> list[dict]:
        """The list of logs for a build (metadata: id, line counts, times)."""
        return self.get(f"/{project}/_apis/build/builds/{id}/logs").get("value", [])

    def build_log_content(self, project: str, id: int, log_id: int) -> str:
        """The text of one build log."""
        data = self.get(f"/{project}/_apis/build/builds/{id}/logs/{log_id}")
        if isinstance(data, dict) and "value" in data:
            return "\n".join(str(line) for line in data.get("value", []))
        return data if isinstance(data, str) else ""


def _error(resp: requests.Response) -> AdoError:
    message = resp.text[:500]
    try:
        body = resp.json()
        if isinstance(body, dict):
            message = body.get("message") or body.get("typeName") or message
    except ValueError:
        pass
    return AdoError(resp.status_code, message)
