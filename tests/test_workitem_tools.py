"""The work-item tools against a fake Azure DevOps client (no network), called
the way an MCP client calls them. The answers are shaped like the REST API's."""
import asyncio
import json

from ado_plugin.config import Config
from ado_plugin.server import build
from ado_plugin.workitems import field_value, hierarchy, pick_fields

ORG = "myorg"
API = "https://dev.azure.com/myorg/_apis/wit/workItems"

ALEX = {"displayName": "Alex Weber", "uniqueName": "alex@x", "id": "aaaa-1111",
         "descriptor": "aad.xyz", "imageUrl": "https://dev.azure.com/myorg/_apis/avatar",
         "_links": {"avatar": {"href": "https://dev.azure.com/myorg/_apis/avatar"}}}

# A single work item read with $expand=all: every field, and its relations.
FEATURE = {
    "id": 1234, "rev": 29,
    "fields": {
        "System.Id": 1234, "System.Title": "News editor", "System.WorkItemType": "Feature",
        "System.State": "Defined", "System.AssignedTo": ALEX, "System.ChangedBy": ALEX,
        "System.ChangedDate": "2026-12-10T12:30:09.88Z", "System.Rev": 29,
        "System.TeamProject": "Web", "System.Tags": "",
        "System.Description": "<div>What the editors need</div>",
        "Microsoft.VSTS.Common.StateChangeDate": "2026-12-10T12:30:09.88Z",
        "Custom.Release": "M1", "Custom.Risk": "High",
    },
    "relations": [
        {"rel": "System.LinkTypes.Hierarchy-Reverse", "url": f"{API}/1200",
         "attributes": {"name": "Parent"}},
        {"rel": "System.LinkTypes.Hierarchy-Forward", "url": f"{API}/1241",
         "attributes": {"name": "Child"}},
        {"rel": "System.LinkTypes.Hierarchy-Forward", "url": f"{API}/1242",
         "attributes": {"name": "Child"}},
        {"rel": "System.LinkTypes.Related", "url": f"{API}/777", "attributes": {"name": "Related"}},
        {"rel": "ArtifactLink", "url": "vstfs:///Git/PullRequestId/abc%2Fdef%2F42",
         "attributes": {"name": "Pull Request"}},
    ],
    "url": f"{API}/1234",
}


class FakeAdo:
    def __init__(self):
        self.calls = []          # (method name, arguments) in call order
        self.item = FEATURE

    def work_item(self, id, as_of=None):
        self.calls.append(("work_item", id, as_of))
        return self.item


def run(coro):
    """Runs a coroutine on a loop of its own, leaving the thread's current loop
    alone (the other test files use it)."""
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()


def call(mcp, name, **args):
    """Calls a tool like a client would and returns its result as Python data."""
    out = run(mcp.call_tool(name, args))
    if isinstance(out, tuple):       # (content, structured result) for typed returns
        return out[1].get("result", out[1])
    return json.loads(out[0].text)


def server(ado=None, **cfg):
    ado = ado or FakeAdo()
    return build(Config(ado_org=ORG, **cfg), ado=ado), ado


def test_wi_get_without_options_is_the_summary():
    mcp, ado = server()
    out = call(mcp, "wi_get", id=1234)
    assert set(out) == {"id", "rev", "title", "type", "state", "assigned_to", "project", "tags",
                        "changed", "url", "web_url"}
    assert out["id"] == 1234 and out["state"] == "Defined" and out["assigned_to"] == "Alex Weber"
    assert ado.calls == [("work_item", 1234, None)]


def test_wi_get_fields_adds_the_named_fields():
    mcp, _ = server()
    out = call(mcp, "wi_get", id=1234, fields=["System.Description", "Custom.Release",
                                               "custom.risk", "System.ChangedBy",
                                               "Custom.Team"])
    assert out["title"] == "News editor"            # the summary stays
    assert out["fields"] == {
        "System.Description": "<div>What the editors need</div>",
        "Custom.Release": "M1",
        "custom.risk": "High",     # reference names match without case
        "System.ChangedBy": {"id": "aaaa-1111", "displayName": "Alex Weber", "uniqueName": "alex@x"},
        "Custom.Team": None,                     # not in the answer: the item has no value
    }
    assert "parent" not in out and "children" not in out


def test_wi_get_relations_adds_parent_and_children():
    mcp, _ = server()
    out = call(mcp, "wi_get", id=1234, relations=True)
    assert out["parent"] == 1200 and out["children"] == [1241, 1242]
    assert "fields" not in out


def test_wi_get_relations_of_an_item_without_any():
    ado = FakeAdo()
    ado.item = {k: v for k, v in FEATURE.items() if k != "relations"}
    mcp, _ = server(ado)
    out = call(mcp, "wi_get", id=1234, relations=True)
    assert out["parent"] is None and out["children"] == []


def test_wi_get_as_of_reads_the_item_at_that_time():
    ado = FakeAdo()
    ado.item = {**FEATURE, "rev": 28,
                "fields": {**FEATURE["fields"], "System.Rev": 28, "System.State": "In Review"}}
    mcp, _ = server(ado)
    out = call(mcp, "wi_get", id=1234, as_of="2026-12-10T12:30:08Z", fields=["System.State"])
    assert ado.calls == [("work_item", 1234, "2026-12-10T12:30:08Z")]
    assert out["rev"] == 28 and out["state"] == "In Review"
    assert out["fields"] == {"System.State": "In Review"}


def test_wi_get_schema_names_the_options():
    mcp, _ = server()
    tools = {t.name: t for t in run(mcp.list_tools())}
    schema = tools["wi_get"].inputSchema
    assert {"id", "fields", "relations", "as_of"} == set(schema["properties"])
    assert schema["required"] == ["id"]


def test_field_value_trims_an_identity_and_keeps_the_rest():
    assert field_value(ALEX) == {"id": "aaaa-1111", "displayName": "Alex Weber",
                                  "uniqueName": "alex@x"}
    assert field_value("Alex Weber <alex@x>") == "Alex Weber <alex@x>"
    assert field_value(3) == 3 and field_value(None) is None
    assert field_value({"some": "object"}) == {"some": "object"}


def test_pick_fields_and_hierarchy_on_sparse_answers():
    assert pick_fields({}, ["System.Title"]) == {"System.Title": None}
    assert pick_fields({"fields": None}, []) == {}
    assert hierarchy({}) == {"parent": None, "children": []}
    # a relation that is no work-item link (no numeric id at the end) is skipped
    assert hierarchy({"relations": [{"rel": "System.LinkTypes.Hierarchy-Forward", "url": ""},
                                    {"rel": "System.LinkTypes.Hierarchy-Forward"}]}) \
        == {"parent": None, "children": []}
