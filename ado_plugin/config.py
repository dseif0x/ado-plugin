"""Configuration from the environment. No secrets are hard-coded: the Azure
DevOps Personal Access Token (ADO_PAT) and the MCP bearer token
(MCP_BEARER_TOKEN) both come from a Kubernetes Secret."""
from __future__ import annotations

import os
from dataclasses import dataclass

# Azure DevOps REST base and API version. Everything hangs off the org:
# https://dev.azure.com/{org}/_apis/... (and /{project}/_apis/... for the
# project-scoped resources: git, build, work-item create/comment).
ADO_BASE = "https://dev.azure.com"
API_VERSION = "7.1"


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
            plugin_mcp_url=os.environ.get("PLUGIN_MCP_URL", "").strip(),
            plugin_name=os.environ.get("ADO_PLUGIN_NAME", "").strip() or "azuredevops",
            plugin_title=os.environ.get("ADO_PLUGIN_TITLE", "").strip() or "Azure DevOps",
        )
