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


def test_work_item_comments_asks_for_the_newest_first():
    ado, http = client()
    http.answers.append({"totalCount": 0, "count": 0, "comments": []})
    assert ado.work_item_comments("Web", 7, top=3)["comments"] == []
    call = http.calls[0]
    assert call["method"] == "GET"
    assert call["url"] == "https://dev.azure.com/myorg/Web/_apis/wit/workItems/7/comments"
    assert call["params"] == {"$top": 3, "order": "desc", "api-version": "7.1-preview.4"}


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
