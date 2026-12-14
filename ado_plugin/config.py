"""Configuration from the environment. No secrets are hard-coded: the Azure
DevOps Personal Access Token (ADO_PAT) and the MCP bearer token
(MCP_BEARER_TOKEN) both come from a Kubernetes Secret."""
from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass

# Azure DevOps REST base and API version. Everything hangs off the org:
# https://dev.azure.com/{org}/_apis/... (and /{project}/_apis/... for the
# project-scoped resources: git, build, work-item create/comment).
ADO_BASE = "https://dev.azure.com"
API_VERSION = "7.1"


MAX_QUERY_WATCHES = 40   # the hub takes 50 event types; the built-in ones need six
_WATCH_NAME = re.compile(r"^[a-z0-9][a-z0-9-]{0,39}$")
_WATCH_KEYS = {"name", "wiql", "saved", "title", "project", "on", "poll_seconds", "fields"}


@dataclass(frozen=True)
class QueryWatch:
    """One WIQL query the plugin watches (an entry of PLUGIN_WIQL_WATCHERS)."""
    name: str                 # machine name; the event type is workitem.query.<name>
    wiql: str = ""            # the query's text, or:
    saved: str = ""           # the id or path of a query saved in `project`
    title: str = ""           # shown in the routine dialog; defaults to the name
    project: str = ""         # run the query in this project (needed for @project)
    on: str = "enter"         # "enter": newly matching; "change": also changed while matching
    poll_seconds: int = 300
    fields: tuple[str, ...] = ()   # extra fields to put into the events, by reference name

    @property
    def event_type(self) -> str:
        return f"workitem.query.{self.name}"


def parse_query_watches(raw: str, default_poll: int = 300) -> tuple[QueryWatch, ...]:
    """PLUGIN_WIQL_WATCHERS: a JSON list of {"name", "wiql"} objects ("saved"
    with "project" instead of "wiql" for a query saved in Azure DevOps), optionally
    with "title", "project", "on", "poll_seconds" and "fields". A mistake ends the start
    with a message naming the entry, rather than a watcher that never fires."""
    def bad(msg: str) -> SystemExit:
        return SystemExit(f"PLUGIN_WIQL_WATCHERS: {msg}")

    if not raw.strip():
        return ()
    try:
        entries = json.loads(raw)
    except ValueError as e:
        raise bad(f"not valid JSON ({e})") from None
    if not isinstance(entries, list) or not all(isinstance(e, dict) for e in entries):
        raise bad("must be a JSON list of objects")
    if len(entries) > MAX_QUERY_WATCHES:
        raise bad(f"at most {MAX_QUERY_WATCHES} queries")
    out: list[QueryWatch] = []
    for i, e in enumerate(entries):
        name = e.get("name")
        where = f"entry {i + 1}" + (f" ({name})" if isinstance(name, str) and name else "")
        unknown = set(e) - _WATCH_KEYS
        if unknown:
            raise bad(f"{where}: unknown key {', '.join(sorted(unknown))}")
        if not isinstance(name, str) or not _WATCH_NAME.match(name):
            raise bad(f"{where}: name must be 1-40 characters of a-z, 0-9 and -")
        if any(w.name == name for w in out):
            raise bad(f"{where}: the name is used twice")
        wiql, saved = e.get("wiql", ""), e.get("saved", "")
        if not isinstance(wiql, str) or not isinstance(saved, str):
            raise bad(f"{where}: wiql and saved must be text")
        if bool(wiql.strip()) == bool(saved.strip()):
            raise bad(f"{where}: wiql is missing" if not wiql.strip()
                      else f"{where}: give wiql or saved, not both")
        if saved.strip() and not str(e.get("project", "")).strip():
            raise bad(f"{where}: a saved query needs its project")
        on = e.get("on", "enter")
        if on not in ("enter", "change"):
            raise bad(f'{where}: on must be "enter" or "change"')
        poll = e.get("poll_seconds", default_poll)
        if isinstance(poll, bool) or not isinstance(poll, int) or poll < 1:
            raise bad(f"{where}: poll_seconds must be a positive whole number")
        for key in ("title", "project"):
            if not isinstance(e.get(key, ""), str):
                raise bad(f"{where}: {key} must be text")
        fields = e.get("fields", [])
        if not isinstance(fields, list) or not all(isinstance(f, str) and f.strip() for f in fields):
            raise bad(f"{where}: fields must be a list of field reference names")
        out.append(QueryWatch(name=name, wiql=wiql.strip(), saved=saved.strip(), title=e.get("title", "").strip(),
                              project=e.get("project", "").strip(), on=on, poll_seconds=poll,
                              fields=tuple(f.strip() for f in fields)))
    return tuple(out)


@dataclass(frozen=True)
class Config:
    ado_org: str = ""                    # the Azure DevOps organisation (ADO_ORG, required)
    ado_pat: str = ""                    # Personal Access Token (HTTP Basic, password)
    bearer_token: str = ""               # guards the MCP endpoint (server mode)
    # Projects the plugin watchers look at; empty means every project in the org.
    projects: tuple[str, ...] = ()
    # Comma-separated list of MCP tools to disable, e.g. "wi_create".
    disabled_tools: tuple[str, ...] = ()
    # Hide every tool that changes something in Azure DevOps (ADO_PLUGIN_READ_ONLY).
    read_only: bool = False
    host: str = "0.0.0.0"
    port: int = 8080

    # agents-operator plugin mode (plugin.py): active only when both the hub
    # URL and a plugin token are set; otherwise this is a plain MCP server.
    plugin_url: str = ""
    plugin_token: str = ""
    # "mentions" (work-item comments that mention me) is opt-in: it is not in
    # the default.
    plugin_events: tuple[str, ...] = ("workitems", "pullrequests", "pipelines")
    plugin_workitems_poll_seconds: int = 60
    plugin_mentions_poll_seconds: int = 60
    plugin_pullrequests_poll_seconds: int = 60
    plugin_pipelines_poll_seconds: int = 120
    # Your own WIQL queries as events (PLUGIN_WIQL_WATCHERS), next to the families.
    plugin_query_watches: tuple[QueryWatch, ...] = ()
    # The URL agent sessions reach this server's /mcp at (sent in the manifest).
    plugin_mcp_url: str = ""
    # The plugin's machine name and display title in the manifest. Override when
    # running more than one instance (e.g. one per organisation), so each
    # registers distinctly and gets its own "Plugin: <title>" MCP account.
    plugin_name: str = "azuredevops"
    plugin_title: str = "Azure DevOps"

    @property
    def base_url(self) -> str:
        return f"{ADO_BASE}/{self.ado_org}"

    @property
    def plugin_enabled(self) -> bool:
        return bool(self.plugin_url and self.plugin_token)

    @staticmethod
    def from_env(*, require_secrets: bool = True, require_bearer: bool = True) -> "Config":
        def csv(name: str, default: str = "") -> tuple[str, ...]:
            return tuple(t.strip() for t in os.environ.get(name, default).split(",") if t.strip())

        def flag(name: str) -> bool:
            # A safety switch errs on the safe side: on for any value that isn't
            # plainly "off", so a typo doesn't leave it off unnoticed.
            return os.environ.get(name, "").strip().lower() not in ("", "0", "false", "no", "off")

        org = os.environ.get("ADO_ORG", "").strip()
        if require_secrets and not org:
            raise SystemExit("missing required env var ADO_ORG")

        pat = os.environ.get("ADO_PAT", "").strip()
        if require_secrets and not pat:
            raise SystemExit("missing required env var ADO_PAT")

        bearer = os.environ.get("MCP_BEARER_TOKEN", "").strip()
        if require_bearer and not bearer:
            raise SystemExit("missing required env var MCP_BEARER_TOKEN")

        events = tuple(e.lower() for e in csv("PLUGIN_EVENTS", "workitems,pullrequests,pipelines"))
        return Config(
            ado_org=org,
            ado_pat=pat,
            bearer_token=bearer,
            projects=csv("ADO_PROJECTS"),
            disabled_tools=csv("ADO_PLUGIN_DISABLED_TOOLS"),
            read_only=flag("ADO_PLUGIN_READ_ONLY"),
            host=os.environ.get("HOST", "0.0.0.0"),
            port=int(os.environ.get("PORT", "8080")),
            plugin_url=os.environ.get("AGENTS_OPERATOR_URL", "").strip(),
            plugin_token=os.environ.get("AGENTS_OPERATOR_PLUGIN_TOKEN", "").strip(),
            plugin_events=events,
            plugin_workitems_poll_seconds=int(os.environ.get("PLUGIN_WORKITEMS_POLL_SECONDS", "60")),
            plugin_mentions_poll_seconds=int(os.environ.get("PLUGIN_MENTIONS_POLL_SECONDS", "60")),
            plugin_pullrequests_poll_seconds=int(os.environ.get("PLUGIN_PULLREQUESTS_POLL_SECONDS", "60")),
            plugin_pipelines_poll_seconds=int(os.environ.get("PLUGIN_PIPELINES_POLL_SECONDS", "120")),
            plugin_query_watches=parse_query_watches(
                os.environ.get("PLUGIN_WIQL_WATCHERS", ""),
                int(os.environ.get("PLUGIN_WIQL_POLL_SECONDS", "300"))),
            plugin_mcp_url=os.environ.get("PLUGIN_MCP_URL", "").strip(),
            plugin_name=os.environ.get("ADO_PLUGIN_NAME", "").strip() or "azuredevops",
            plugin_title=os.environ.get("ADO_PLUGIN_TITLE", "").strip() or "Azure DevOps",
        )
