"""The REST client against a fake HTTP session (no network): which URL and
query parameters a call sends to Azure DevOps."""
from ado_plugin.ado import AdoClient
from ado_plugin.config import Config


class FakeResponse:
    status_code = 200
    ok = True
    headers: dict = {}

    def __init__(self, body):
        self._body = body
        self.content = b"{}"
        self.text = ""

    def json(self):
        return self._body


class FakeSession:
    """Records every request and answers each with the next queued body."""

    def __init__(self):
        self.calls = []
        self.answers = []

    def request(self, method, url, params=None, data=None, headers=None, timeout=None):
        self.calls.append({"method": method, "url": url, "params": params, "data": data})
        return FakeResponse(self.answers.pop(0) if self.answers else {})


def client():
    ado = AdoClient(Config(ado_org="myorg", ado_pat="pat"))
    ado._session = FakeSession()
    return ado, ado._session


def test_wiql_is_posted_to_the_organisation_or_to_a_project():
    ado, http = client()
    http.answers += [{"workItems": []}, {"workItems": []}]
    ado.wiql("SELECT [System.Id] FROM WorkItems")
    ado.wiql("SELECT [System.Id] FROM WorkItems", project="Web")
    assert [c["method"] for c in http.calls] == ["POST", "POST"]
    assert http.calls[0]["url"] == "https://dev.azure.com/myorg/_apis/wit/wiql"
    assert http.calls[1]["url"] == "https://dev.azure.com/myorg/Web/_apis/wit/wiql"


def test_wiql_team_top_and_time_precision():
    ado, http = client()
    http.answers += [{"workItems": []}, {"workItems": []}]
    ado.wiql("q", project="Web", team="Web Team", top=50, time_precision=True)
    assert http.calls[0]["url"] == "https://dev.azure.com/myorg/Web/Web Team/_apis/wit/wiql"
    assert http.calls[0]["params"] == {"$top": 50, "timePrecision": "true", "api-version": "7.1"}
    ado.wiql("q")
    assert http.calls[1]["params"] == {"api-version": "7.1"}        # nothing extra by default
    try:
        ado.wiql("q", team="Web Team")
        assert False, "expected an error: a team without its project"
    except ValueError:
        pass
    assert len(http.calls) == 2


def test_saved_query_is_read_by_id_or_path_with_its_wiql():
    ado, http = client()
    http.answers += [{"id": "0a0a", "wiql": "q"}, {"id": "0a0a", "wiql": "q"}]
    assert ado.saved_query("Web", "0a0a-1b1b")["wiql"] == "q"
    ado.saved_query("Web", "Shared Queries/Web team/Bugs & more?")
    assert http.calls[0]["method"] == "GET"
    assert http.calls[0]["url"] == "https://dev.azure.com/myorg/Web/_apis/wit/queries/0a0a-1b1b"
    assert http.calls[0]["params"] == {"$expand": "wiql", "api-version": "7.1"}
    # the folders stay path segments; what would end the path is escaped
    assert http.calls[1]["url"] == ("https://dev.azure.com/myorg/Web/_apis/wit/queries/"
                                    "Shared%20Queries/Web%20team/Bugs%20%26%20more%3F")


def test_work_items_reads_a_long_list_in_requests_of_200():
    import json
    ado, http = client()
    http.answers += [{"value": [{"id": 1}]}, {"value": [{"id": 201}]}, {"value": [{"id": 401}]}]
    out = ado.work_items(range(1, 451), fields=["System.State"])
    assert [o["id"] for o in out] == [1, 201, 401]
    bodies = [json.loads(c["data"]) for c in http.calls]
    assert [len(b["ids"]) for b in bodies] == [200, 200, 50]
    assert bodies[2]["ids"][0] == 401 and all(b["fields"] == ["System.State"] for b in bodies)
    assert ado.work_items([]) == [] and len(http.calls) == 3         # no request for no ids


def test_work_item_comments_asks_for_the_newest_first():
    ado, http = client()
    http.answers.append({"totalCount": 0, "count": 0, "comments": []})
    assert ado.work_item_comments("Web", 7, top=3)["comments"] == []
    call = http.calls[0]
    assert call["method"] == "GET"
    assert call["url"] == "https://dev.azure.com/myorg/Web/_apis/wit/workItems/7/comments"
    assert call["params"] == {"$top": 3, "order": "desc", "api-version": "7.1-preview.4"}
    ado.work_item_comments("Web", 7, top=3, continuation_token="page-2")
    assert http.calls[1]["params"] == {"$top": 3, "order": "desc", "continuationToken": "page-2",
                                       "api-version": "7.1-preview.4"}


def test_work_item_reads_everything_and_as_of_is_optional():
    ado, http = client()
    http.answers += [{"id": 7}, {"id": 7}]
    assert ado.work_item(7) == {"id": 7}
    call = http.calls[0]
    assert call["method"] == "GET"
    assert call["url"] == "https://dev.azure.com/myorg/_apis/wit/workitems/7"
    assert call["params"] == {"$expand": "all", "api-version": "7.1"}

    ado.work_item(7, as_of="2026-12-10T12:30:08Z")
    assert http.calls[1]["params"] == {"$expand": "all", "asOf": "2026-12-10T12:30:08Z",
                                       "api-version": "7.1"}
