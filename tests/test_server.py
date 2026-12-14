"""The MCP server builds against a fake Azure DevOps client (no network),
disabled_tools hides a tool and read_only hides the writing ones. Also the
plugin manifest shape."""
from ado_plugin.config import Config, QueryWatch
from ado_plugin.plugin import manifest
from ado_plugin.server import build


class FakeAdo:
    def me(self):
        return {"id": "me", "providerDisplayName": "Me", "properties": {"Account": {"$value": "me@x"}}}

    def projects(self):
        return []


def _tools(mcp):
    # A loop of its own: asyncio.get_event_loop() no longer creates one
    # (Python 3.14), and this leaves the thread's current loop alone.
    import asyncio
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(mcp.list_tools())
    finally:
        loop.close()


def _tool_names(mcp):
    return {t.name for t in _tools(mcp)}


# Every tool, by what it does to Azure DevOps. A new tool belongs in one of the
# two sets (and gets @read_tool or @write_tool in server.py): the tests below
# compare the whole set, so they fail until it is sorted in.
READ_TOOLS = {"ado_whoami", "project_list", "repo_list", "wi_my", "wi_query", "wi_saved_query", "wi_get",
              "wi_comments", "pr_list", "pr_get", "pr_threads", "pipeline_runs", "build_get",
              "build_log"}
WRITE_TOOLS = {"wi_create", "wi_update", "wi_comment", "pr_comment"}


def test_server_builds_with_all_tools():
    mcp = build(Config(ado_org="X"), ado=FakeAdo())
    assert _tool_names(mcp) == READ_TOOLS | WRITE_TOOLS


def test_read_only_hides_every_writing_tool():
    mcp = build(Config(ado_org="X", read_only=True), ado=FakeAdo())
    assert _tool_names(mcp) == READ_TOOLS


def test_read_only_and_disabled_tools_add_up():
    mcp = build(Config(ado_org="X", read_only=True, disabled_tools=("build_log", "wi_update")),
                ado=FakeAdo())
    assert _tool_names(mcp) == READ_TOOLS - {"build_log"}


def test_tools_announce_whether_they_only_read():
    mcp = build(Config(ado_org="X"), ado=FakeAdo())
    hints = {t.name: t.annotations.readOnlyHint for t in _tools(mcp)}
    assert {n for n, read_only in hints.items() if read_only} == READ_TOOLS
    assert {n for n, read_only in hints.items() if read_only is False} == WRITE_TOOLS


def test_disabled_tools_are_dropped():
    mcp = build(Config(ado_org="X", disabled_tools=("wi_create",)), ado=FakeAdo())
    assert "wi_create" not in _tool_names(mcp)


def test_tool_schemas_keep_real_parameters():
    # The _guard wrapper must preserve each function's signature (functools.wraps),
    # so FastMCP builds the real parameter schema and not (*args, **kwargs).
    mcp = build(Config(ado_org="X"), ado=FakeAdo())
    tools = {t.name: t for t in _tools(mcp)}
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


def test_manifest_lists_mentions_only_when_asked_for():
    assert "workitem.mentioned" not in {e["type"] for e in manifest(Config())["events"]}
    m = manifest(Config(plugin_events=("mentions",)))
    assert [e["type"] for e in m["events"]] == ["workitem.mentioned"]
    assert m["events"][0]["example"]["type"] == "workitem.mentioned"


def test_manifest_lists_an_event_type_per_configured_query():
    watches = (QueryWatch(name="stale-features", wiql="q", title="Waits too long"),
               QueryWatch(name="mine", wiql="q", on="change"))
    m = manifest(Config(plugin_events=("pipelines",), plugin_query_watches=watches))
    assert [e["type"] for e in m["events"]] == ["build.failed", "workitem.query.stale-features",
                                                "workitem.query.mine"]
    stale, mine = m["events"][1:]
    assert stale["title"] == "Waits too long" and mine["title"] == "mine"
    assert "changed while matching" in mine["description"]
    assert "changed while matching" not in stale["description"]
    for e in (stale, mine):
        assert e["example"]["type"] == e["type"]
        assert e["example"]["data"]["query"] in ("stale-features", "mine")
    # queries alone are a manifest too (the hub wants at least one event type)
    only = manifest(Config(plugin_events=(), plugin_query_watches=watches[:1]))
    assert [e["type"] for e in only["events"]] == ["workitem.query.stale-features"]


def test_start_runs_a_watcher_per_family_and_per_query(monkeypatch):
    from ado_plugin import plugin

    class Client:
        def __init__(self, url, token):
            self.manifest = None

        def start(self, m):
            self.manifest = m

        def emit(self, events):
            return True

    started = []

    class Thread:
        def __init__(self, target=None, name=None, daemon=None):
            started.append(target.__self__)

        def start(self):
            pass

    monkeypatch.setattr(plugin, "PluginClient", Client)
    monkeypatch.setattr(plugin.threading, "Thread", Thread)
    cfg = Config(ado_org="X", plugin_url="http://hub", plugin_token="t",
                 plugin_events=("workitems", "mentions"),
                 plugin_query_watches=(QueryWatch(name="a", wiql="q"), QueryWatch(name="b", wiql="q")))
    client = plugin.start(cfg, ado=FakeAdo())
    assert [type(w).__name__ for w in started] == ["WorkItemWatcher", "MentionWatcher",
                                                   "QueryWatcher", "QueryWatcher"]
    assert [w.name for w in started[2:]] == ["query watcher a", "query watcher b"]
    assert {e["type"] for e in client.manifest["events"]} == {
        "workitem.assigned", "workitem.updated", "workitem.mentioned",
        "workitem.query.a", "workitem.query.b"}


def test_manifest_subset_of_events_and_mcp_block():
    m = manifest(Config(plugin_events=("workitems",), plugin_mcp_url="http://ado/mcp",
                        bearer_token="tok"))
    types = {e["type"] for e in m["events"]}
    assert types == {"workitem.assigned", "workitem.updated"}
    assert m["mcp"] == {"url": "http://ado/mcp", "token": "tok"}
