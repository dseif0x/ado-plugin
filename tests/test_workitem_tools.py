"""The work-item tools against a fake Azure DevOps client (no network), called
the way an MCP client calls them. The answers are shaped like the REST API's."""
import asyncio
import json

from ado_plugin.config import Config
from ado_plugin.server import build
from ado_plugin.workitems import (comment_summary, field_value, hierarchy, link_rows,
                                  pick_fields)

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


SAM = {"displayName": "Sam Roth", "uniqueName": "sam@x", "id": "bbbb-2222",
       "_links": {"avatar": {"href": "https://dev.azure.com/myorg/_apis/avatar"}}}

# The comments of a work item, as the comments API lists them (newest first):
# a Markdown comment that mentions a person (@<ID>, upper case) and an HTML one
# that mentions a person and a work item.
COMMENTS = {
    "totalCount": 5, "count": 2,
    "comments": [
        {"workItemId": 1234, "id": 9002, "version": 1, "format": "markdown",
         "text": "@<AAAA-1111> can you take a look?",
         "createdBy": SAM, "createdDate": "2026-12-11T09:02:11.5Z",
         "modifiedBy": SAM, "modifiedDate": "2026-12-11T09:02:11.5Z",
         "mentions": [{"artifactId": "AAAA-1111", "artifactType": "Person", "commentId": 9002,
                       "targetId": "AAAA-1111"}],
         "url": f"{API}/1234/comments/9002"},
        {"workItemId": 1234, "id": 9001, "version": 2, "format": "html",
         "text": '<div><a href="#" data-vss-mention="version:2.0,bbbb-2222">@Sam Roth</a> '
                 'see <a href="x" data-vss-mention="version:1.0">#1200</a></div>',
         "createdBy": ALEX, "createdDate": "2026-12-01T10:00:00Z",
         "modifiedBy": ALEX, "modifiedDate": "2026-12-01T11:00:00Z",
         "mentions": [{"artifactId": "bbbb-2222", "artifactType": "Person", "commentId": 9001},
                      {"artifactId": "1200", "artifactType": "WorkItem", "commentId": 9001}],
         "url": f"{API}/1234/comments/9001"},
    ],
}


# A WIQL answer of a query over work items: ids only.
FLAT = {"queryType": "flat", "queryResultType": "workItem", "asOf": "2026-12-11T09:00:00Z",
        "columns": [{"referenceName": "System.Id", "name": "ID"}],
        "workItems": [{"id": 1234, "url": f"{API}/1234"}, {"id": 1300, "url": f"{API}/1300"}]}

# A WIQL answer of a link query (FROM WorkItemLinks ... MODE (MustContain)):
# each source-side item by itself (no source, no rel), then its links.
LINKS = {"queryType": "oneHop", "queryResultType": "workItemLink", "asOf": "2026-12-11T09:00:00Z",
         "columns": [{"referenceName": "System.Id", "name": "ID"}],
         "workItemRelations": [
             {"rel": None, "source": None, "target": {"id": 1234, "url": f"{API}/1234"}},
             {"rel": "System.LinkTypes.Hierarchy-Forward",
              "source": {"id": 1234, "url": f"{API}/1234"}, "target": {"id": 1241, "url": f"{API}/1241"}},
             {"rel": "System.LinkTypes.Hierarchy-Forward",
              "source": {"id": 1234, "url": f"{API}/1234"}, "target": {"id": 1242, "url": f"{API}/1242"}},
         ]}


def batch_item(wid, **fields):
    """A work item as the batch API returns it for a list of fields: only the
    fields that have a value."""
    return {"id": wid, "rev": 3, "fields": fields, "url": f"{API}/{wid}"}


class FakeAdo:
    def __init__(self):
        self.calls = []          # (method name, arguments) in call order
        self.item = FEATURE
        self.comments = COMMENTS
        self.wiql_answer = FLAT
        self.wiql_options = []   # team, top and time_precision of every wiql call
        self.saved = {}          # the saved query the queries API returns
        self.items = {}          # id -> work item of the batch API

    def wiql(self, query, project=None, team=None, top=None, time_precision=False):
        self.calls.append(("wiql", query) if project is None else ("wiql", query, project))
        self.wiql_options.append({"team": team, "top": top, "time_precision": time_precision})
        return self.wiql_answer

    def saved_query(self, project, query):
        self.calls.append(("saved_query", project, query))
        return self.saved

    def work_items(self, ids, fields=None):
        self.calls.append(("work_items", list(ids), list(fields or [])))
        return [self.items[i] for i in reversed(list(ids)) if i in self.items]

    def work_item_comments(self, project, id, top=10, continuation_token=None):
        call = ("work_item_comments", project, id, top)
        self.calls.append(call if continuation_token is None else call + (continuation_token,))
        return self.comments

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
    assert out["links"] == [
        {"type": "Related", "rel": "System.LinkTypes.Related", "id": 777},
        {"type": "Pull Request", "rel": "ArtifactLink",
         "url": "vstfs:///Git/PullRequestId/abc%2Fdef%2F42"}]
    assert "fields" not in out


def test_wi_get_relations_of_an_item_without_any():
    ado = FakeAdo()
    ado.item = {k: v for k, v in FEATURE.items() if k != "relations"}
    mcp, _ = server(ado)
    out = call(mcp, "wi_get", id=1234, relations=True)
    assert out["parent"] is None and out["children"] == [] and out["links"] == []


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
    assert hierarchy({}) == {"parent": None, "children": [], "links": []}
    # a relation without a url is skipped
    assert hierarchy({"relations": [{"rel": "System.LinkTypes.Hierarchy-Forward", "url": ""},
                                    {"rel": "System.LinkTypes.Hierarchy-Forward"}]}) \
        == {"parent": None, "children": [], "links": []}
    # an artifact whose url ends in a number is no work item
    assert hierarchy({"relations": [{"rel": "ArtifactLink", "url": "vstfs:///Build/Build/123",
                                     "attributes": {"name": "Build"}}]})["links"] \
        == [{"type": "Build", "rel": "ArtifactLink", "url": "vstfs:///Build/Build/123"}]


def test_wi_comments_lists_newest_first_with_author_and_mentions():
    mcp, ado = server()
    out = call(mcp, "wi_comments", project="Web", id=1234, top=2)
    assert ado.calls == [("work_item_comments", "Web", 1234, 2)]
    assert out["work_item_id"] == 1234 and out["total"] == 5
    newest, older = out["comments"]
    assert newest == {
        "id": 9002, "author": "Sam Roth", "author_id": "bbbb-2222",
        "created": "2026-12-11T09:02:11.5Z", "modified": "2026-12-11T09:02:11.5Z",
        "format": "markdown", "text": "@<AAAA-1111> can you take a look?",
        # the id is upper case in a Markdown comment: lower-cased, it equals an author_id
        "mentions": [{"type": "Person", "id": "aaaa-1111"}],
    }
    assert older["id"] == 9001 and older["format"] == "html"
    assert older["author"] == "Alex Weber" and older["author_id"] == "aaaa-1111"
    assert older["modified"] == "2026-12-01T11:00:00Z"
    assert older["text"].startswith("<div><a href=")          # the text as stored
    assert older["mentions"] == [{"type": "Person", "id": "bbbb-2222"},
                                 {"type": "WorkItem", "id": "1200"}]


def test_wi_comments_default_top_and_an_item_without_comments():
    ado = FakeAdo()
    ado.comments = {"totalCount": 0, "count": 0, "comments": []}
    mcp, _ = server(ado)
    assert call(mcp, "wi_comments", project="Web", id=1) == {
        "work_item_id": 1, "total": 0, "comments": [], "continuation_token": ""}
    call(mcp, "wi_comments", project="Web", id=1, top=0)       # at least one is asked for
    assert ado.calls == [("work_item_comments", "Web", 1, 10), ("work_item_comments", "Web", 1, 1)]


def test_comment_summary_on_a_sparse_comment():
    # no mentions, no format (an older comment), and the id under `commentId`
    assert comment_summary({"commentId": 9, "text": "ok", "createdBy": {"displayName": "Sam Roth"}}) \
        == {"id": 9, "author": "Sam Roth", "author_id": "", "created": "", "modified": "",
            "format": "", "text": "ok", "mentions": []}


def summary_fields(wid, title):
    return {"System.Id": wid, "System.Title": title, "System.WorkItemType": "Feature",
            "System.State": "Defined", "System.AssignedTo": ALEX,
            "System.ChangedDate": "2026-12-11T08:00:00Z", "System.Rev": 3,
            "System.TeamProject": "Web", "System.Tags": ""}


def test_wi_query_without_fields_returns_summaries():
    ado = FakeAdo()
    ado.items = {1234: batch_item(1234, **summary_fields(1234, "News editor")),
                 1300: batch_item(1300, **summary_fields(1300, "Export as CSV"))}
    mcp, _ = server(ado)
    out = call(mcp, "wi_query", wiql="SELECT [System.Id] FROM WorkItems")
    assert {o["id"]: o["title"] for o in out} == {1234: "News editor", 1300: "Export as CSV"}
    assert all("fields" not in o and o["state"] == "Defined" for o in out)
    assert ado.calls[1][0] == "work_items" and ado.calls[1][1] == [1234, 1300]
    assert "System.Title" in ado.calls[1][2]          # the summary's fixed field list


def test_wi_query_fields_returns_the_named_fields_in_query_order():
    ado = FakeAdo()
    ado.items = {1234: batch_item(1234, **{"System.State": "Defined", "Custom.Release": "M1",
                                           "System.ChangedBy": ALEX}),
                 1300: batch_item(1300, **{"System.State": "In QA", "System.ChangedBy": SAM})}
    mcp, _ = server(ado)
    wanted = ["System.State", "Custom.Release", "System.ChangedBy"]
    out = call(mcp, "wi_query", wiql="SELECT [System.Id] FROM WorkItems", fields=wanted)
    assert ado.calls == [("wiql", "SELECT [System.Id] FROM WorkItems"),
                         ("work_items", [1234, 1300], wanted)]
    assert out == [                                   # the query's order, not the batch's
        {"id": 1234, "fields": {"System.State": "Defined", "Custom.Release": "M1",
                                "System.ChangedBy": {"id": "aaaa-1111", "displayName": "Alex Weber",
                                                     "uniqueName": "alex@x"}}},
        {"id": 1300, "fields": {"System.State": "In QA", "Custom.Release": None,
                                "System.ChangedBy": {"id": "bbbb-2222", "displayName": "Sam Roth",
                                                     "uniqueName": "sam@x"}}},
    ]


def test_wi_query_link_query_returns_the_pairs():
    ado = FakeAdo()
    ado.wiql_answer = LINKS
    mcp, _ = server(ado)
    out = call(mcp, "wi_query", wiql="SELECT [System.Id] FROM WorkItemLinks WHERE ...")
    assert out == [
        {"source": None, "target": 1234, "rel": None},
        {"source": 1234, "target": 1241, "rel": "System.LinkTypes.Hierarchy-Forward"},
        {"source": 1234, "target": 1242, "rel": "System.LinkTypes.Hierarchy-Forward"},
    ]
    assert [c[0] for c in ado.calls] == ["wiql"]      # no item is read for the pairs alone


def test_wi_query_link_query_with_fields_adds_the_targets_fields():
    ado = FakeAdo()
    ado.wiql_answer = LINKS
    ado.items = {1234: batch_item(1234, **{"System.Title": "News editor", "System.State": "In QA"}),
                 1241: batch_item(1241, **{"System.Title": "Toolbar", "System.State": "New"}),
                 1242: batch_item(1242, **{"System.Title": "Preview", "System.State": "Committed"})}
    mcp, _ = server(ado)
    wanted = ["System.Title", "System.State"]
    out = call(mcp, "wi_query", wiql="SELECT [System.Id] FROM WorkItemLinks WHERE ...", fields=wanted)
    assert ado.calls[1] == ("work_items", [1234, 1241, 1242], wanted)
    assert out[1] == {"source": 1234, "target": 1241, "rel": "System.LinkTypes.Hierarchy-Forward",
                      "fields": {"System.Title": "Toolbar", "System.State": "New"}}
    assert out[0]["fields"]["System.Title"] == "News editor"
    assert out[2]["fields"]["System.State"] == "Committed"


def test_wi_query_link_query_reads_a_target_of_two_links_once():
    ado = FakeAdo()
    ado.wiql_answer = {"queryResultType": "workItemLink", "workItemRelations": [
        {"rel": "System.LinkTypes.Related", "source": {"id": 1}, "target": {"id": 9}},
        {"rel": "System.LinkTypes.Related", "source": {"id": 2}, "target": {"id": 9}}]}
    ado.items = {9: batch_item(9, **{"System.State": "New"})}
    mcp, _ = server(ado)
    out = call(mcp, "wi_query", wiql="q", fields=["System.State"])
    assert ado.calls[1] == ("work_items", [9], ["System.State"])
    assert [r["fields"] for r in out] == [{"System.State": "New"}] * 2


def test_wi_query_without_results_reads_no_items():
    ado = FakeAdo()
    ado.wiql_answer = {"queryType": "flat", "queryResultType": "workItem", "workItems": []}
    mcp, _ = server(ado)
    assert call(mcp, "wi_query", wiql="q", fields=["System.State"]) == []
    # a link query without links still answers as a link query: no pairs, not summaries
    ado.wiql_answer = {"queryType": "oneHop", "queryResultType": "workItemLink",
                       "workItemRelations": []}
    assert call(mcp, "wi_query", wiql="q") == []
    assert [c[0] for c in ado.calls] == ["wiql", "wiql"]


def test_wi_query_caps_at_200_results():
    ado = FakeAdo()
    ado.wiql_answer = {"queryResultType": "workItem",
                       "workItems": [{"id": i} for i in range(1, 251)]}
    mcp, _ = server(ado)
    out = call(mcp, "wi_query", wiql="q", fields=["System.State"])
    assert len(out) == 200 and len(ado.calls[1][1]) == 200
    ado.wiql_answer = {"queryResultType": "workItemLink", "workItemRelations": [
        {"rel": "System.LinkTypes.Related", "source": {"id": 1}, "target": {"id": i}}
        for i in range(2, 252)]}
    assert len(call(mcp, "wi_query", wiql="q")) == 200


def test_link_rows_skips_a_row_without_target():
    assert link_rows({"workItemRelations": [{"rel": "x", "source": {"id": 1}, "target": None},
                                            {"rel": "x", "source": {"id": 1}}]}) == []
    assert link_rows({}) == []


def test_wi_query_runs_in_a_project_when_one_is_named():
    ado = FakeAdo()
    ado.wiql_answer = {"queryResultType": "workItem", "workItems": []}
    mcp, _ = server(ado)
    q = "SELECT [System.Id] FROM WorkItems WHERE [System.TeamProject] = @project"
    call(mcp, "wi_query", wiql=q, project="Web")
    call(mcp, "wi_query", wiql=q)
    call(mcp, "wi_query", wiql=q, project="")
    queries = [c for c in ado.calls if c[0] == "wiql"]
    assert queries == [("wiql", q, "Web"), ("wiql", q), ("wiql", q)]     # none: the organisation


def test_wi_comments_pages_with_the_continuation_token():
    ado = FakeAdo()
    ado.comments = {**COMMENTS, "continuationToken": "page-2"}
    mcp, _ = server(ado)
    first = call(mcp, "wi_comments", project="Web", id=1234, top=2)
    assert first["continuation_token"] == "page-2" and first["total"] == 5
    ado.comments = {**COMMENTS, "continuationToken": None}          # the last page
    last = call(mcp, "wi_comments", project="Web", id=1234, top=2, continuation_token="page-2")
    assert last["continuation_token"] == ""
    assert ado.calls == [("work_item_comments", "Web", 1234, 2),
                         ("work_item_comments", "Web", 1234, 2, "page-2")]


def test_wi_query_top_team_and_time_precision():
    ado = FakeAdo()
    ado.wiql_answer = {"queryResultType": "workItem",
                       "workItems": [{"id": i} for i in range(1, 1501)]}
    mcp, _ = server(ado)
    assert len(call(mcp, "wi_query", wiql="q", fields=["System.State"])) == 200     # the default
    assert len(call(mcp, "wi_query", wiql="q", fields=["System.State"], top=450)) == 450
    assert len(call(mcp, "wi_query", wiql="q", fields=["System.State"], top=5000)) == 1000
    assert len(call(mcp, "wi_query", wiql="q", fields=["System.State"], top=0)) == 1
    call(mcp, "wi_query", wiql="q", fields=["System.State"], project="Web", team="Web Team",
         time_precision=True)
    assert ado.wiql_options == [
        {"team": None, "top": 200, "time_precision": False},
        {"team": None, "top": 450, "time_precision": False},
        {"team": None, "top": 1000, "time_precision": False},
        {"team": None, "top": 1, "time_precision": False},
        {"team": "Web Team", "top": 200, "time_precision": True}]
    ado.wiql_answer = {"queryResultType": "workItemLink", "workItemRelations": [
        {"rel": "System.LinkTypes.Related", "source": {"id": 1}, "target": {"id": i}}
        for i in range(2, 502)]}
    assert len(call(mcp, "wi_query", wiql="q", top=300)) == 300


def test_wi_saved_query_runs_the_saved_wiql_like_wi_query():
    ado = FakeAdo()
    ado.saved = {"id": "0a0a-1b1b", "name": "Open bugs", "path": "Shared Queries/Web team/Open bugs",
                 "isFolder": False, "queryType": "flat",
                 "wiql": "SELECT [System.Id], [System.Title] FROM WorkItems WHERE [System.TeamProject] = @project"}
    ado.items = {1234: batch_item(1234, **{"System.State": "Active"}),
                 1300: batch_item(1300, **{"System.State": "New"})}
    mcp, _ = server(ado)
    out = call(mcp, "wi_saved_query", project="Web", query="Shared Queries/Web team/Open bugs",
               fields=["System.State"], top=50, time_precision=True)
    assert out == [{"id": 1234, "fields": {"System.State": "Active"}},
                   {"id": 1300, "fields": {"System.State": "New"}}]
    assert ado.calls[:2] == [("saved_query", "Web", "Shared Queries/Web team/Open bugs"),
                             ("wiql", ado.saved["wiql"], "Web")]       # run in the query's project
    assert ado.wiql_options == [{"team": None, "top": 50, "time_precision": True}]
    # a saved link query answers with its pairs
    ado.wiql_answer = LINKS
    assert call(mcp, "wi_saved_query", project="Web", query="0a0a-1b1b")[1] == {
        "source": 1234, "target": 1241, "rel": "System.LinkTypes.Hierarchy-Forward"}


def test_wi_saved_query_refuses_a_folder_and_a_query_without_wiql():
    ado = FakeAdo()
    mcp, _ = server(ado)
    for saved, message in [({"isFolder": True, "path": "Shared Queries/Web team"}, "is a folder"),
                           ({"isFolder": False, "name": "Broken"}, "no WIQL")]:
        ado.saved = saved
        try:
            call(mcp, "wi_saved_query", project="Web", query="x")
            assert False, "expected an error"
        except Exception as e:  # noqa: BLE001 - the MCP library's tool error
            assert message in str(e), e
    assert [c[0] for c in ado.calls] == ["saved_query", "saved_query"]   # nothing was run
