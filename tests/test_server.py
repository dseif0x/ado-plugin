"""The MCP server builds against a fake Azure DevOps client (no network), and
disabled_tools hides a tool. Also the plugin manifest shape."""
from ado_plugin.config import Config
from ado_plugin.plugin import manifest
from ado_plugin.server import build


class FakeAdo:
    def me(self):
        return {"id": "me", "providerDisplayName": "Me", "properties": {"Account": {"$value": "me@x"}}}

    def projects(self):
        return []


def _tool_names(mcp):
    import asyncio
    tools = asyncio.get_event_loop().run_until_complete(mcp.list_tools())
    return {t.name for t in tools}


def test_server_builds_with_all_tools():
    mcp = build(Config(ado_org="X"), ado=FakeAdo())
    names = _tool_names(mcp)
    for expected in ("ado_whoami", "project_list", "repo_list", "wi_my", "wi_query", "wi_get",
                     "wi_comments", "wi_create", "wi_update", "wi_comment", "pr_list", "pr_get",
                     "pr_threads", "pr_comment", "pipeline_runs", "build_get", "build_log"):
        assert expected in names, expected


def test_disabled_tools_are_dropped():
    mcp = build(Config(ado_org="X", disabled_tools=("wi_create",)), ado=FakeAdo())
    assert "wi_create" not in _tool_names(mcp)


def test_tool_schemas_keep_real_parameters():
    # The _guard wrapper must preserve each function's signature (functools.wraps),
    # so FastMCP builds the real parameter schema and not (*args, **kwargs).
    import asyncio
    mcp = build(Config(ado_org="X"), ado=FakeAdo())
    tools = {t.name: t for t in asyncio.get_event_loop().run_until_complete(mcp.list_tools())}
    for name in ("wi_create", "pr_list", "pipeline_runs"):
        props = set((tools[name].inputSchema or {}).get("properties", {}))
        assert "args" not in props and "kwargs" not in props, (name, props)
    assert {"project", "type", "title"} <= set(tools["wi_create"].inputSchema["properties"])
    assert {"project", "type", "title"} <= set(tools["wi_create"].inputSchema["required"])


def test_manifest_name_title_and_events():
    m = manifest(Config(plugin_name="azuredevops-eu", plugin_title="Azure DevOps (EU)"))
    assert m["name"] == "azuredevops-eu"
    assert m["title"] == "Azure DevOps (EU)"
    assert m["description"] == "Azure DevOps work items, pull requests and pipelines"
    types = {e["type"] for e in m["events"]}
    assert types == {"workitem.assigned", "workitem.updated", "pullrequest.review_requested",
                     "pullrequest.updated", "build.failed"}
    for e in m["events"]:
        assert "example" in e and e["example"]["type"] == e["type"]


def test_manifest_subset_of_events_and_mcp_block():
    m = manifest(Config(plugin_events=("workitems",), plugin_mcp_url="http://ado/mcp",
                        bearer_token="tok"))
    types = {e["type"] for e in m["events"]}
    assert types == {"workitem.assigned", "workitem.updated"}
    assert m["mcp"] == {"url": "http://ado/mcp", "token": "tok"}
