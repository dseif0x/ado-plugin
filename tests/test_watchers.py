"""Watcher behaviour against a fake Azure DevOps client: baseline poll emits
nothing, later polls emit, and a failed emit keeps the cursor for a resend."""
from ado_plugin.config import Config
from ado_plugin.pipelines import BuildWatcher
from ado_plugin.pullrequests import PullRequestWatcher
from ado_plugin.workitems import WorkItemWatcher

CFG = Config(ado_org="myorg", projects=("Web",))


class FakeAdo:
    def __init__(self):
        self.wiql_queue = []     # list of lists of ids
        self.wi = {}             # id -> work item dict
        self.pr_queue = []       # list of lists (one per pull_requests call)
        self.build_queue = []    # list of lists (one per builds call)

    def me(self):
        return {"id": "me-guid", "providerDisplayName": "Me",
                "properties": {"Account": {"$value": "me@x"}}}

    def projects(self):
        return [{"name": "Web"}]

    def wiql(self, query, project=None):
        return {"workItems": [{"id": i} for i in self.wiql_queue.pop(0)]}

    def work_items(self, ids, fields=None):
        return [self.wi[i] for i in ids]

    def pull_requests(self, project, params):
        return self.pr_queue.pop(0)

    def builds(self, project, params):
        return self.build_queue.pop(0)


def collector(ok=True):
    got = []

    def emit(events):
        got.append(events)
        return ok
    return emit, got


def _wi(wid, rev):
    return {"id": wid, "rev": rev, "url": "",
            "fields": {"System.Id": wid, "System.Title": "T", "System.WorkItemType": "Bug",
                       "System.State": "Active", "System.AssignedTo": {"displayName": "Me"},
                       "System.ChangedDate": "2026-12-11T08:00:00Z", "System.Rev": rev,
                       "System.TeamProject": "Web", "System.Tags": ""}}


def test_work_item_watcher_baseline_then_assigned_and_updated():
    ado = FakeAdo()
    emit, got = collector()
    w = WorkItemWatcher(CFG, ado, emit)
    # baseline: id 1 already assigned, nothing emitted
    ado.wi = {1: _wi(1, 1)}
    ado.wiql_queue.append([1])
    w.poll()
    assert got == [] and 1 in w._known
    # next: id 1 changed (rev 2 -> updated), id 2 new (assigned)
    ado.wi = {1: _wi(1, 2), 2: _wi(2, 1)}
    ado.wiql_queue.append([1, 2])
    w.poll()
    kinds = {e["type"] for e in got[0]}
    assert kinds == {"workitem.updated", "workitem.assigned"}
    assert 2 in w._known and w._revs[1] == 2


def test_work_item_watcher_keeps_cursor_when_emit_fails():
    ado = FakeAdo()
    emit, got = collector(ok=False)
    w = WorkItemWatcher(CFG, ado, emit)
    ado.wi = {}
    ado.wiql_queue.append([])   # baseline empty
    w.poll()
    cursor0 = w._cursor
    ado.wi = {2: _wi(2, 1)}
    ado.wiql_queue.append([2])
    w.poll()
    assert len(got) == 1          # tried to emit
    assert 2 not in w._known      # kept: will resend next poll
    assert w._cursor == cursor0   # cursor unchanged on a failed emit


def _pr(pid, commit):
    return {"pullRequestId": pid, "title": "T", "status": "active",
            "createdBy": {"displayName": "Alex"},
            "sourceRefName": "refs/heads/x", "targetRefName": "refs/heads/main",
            "creationDate": "2026-12-10T12:00:00Z",
            "lastMergeSourceCommit": {"commitId": commit},
            "repository": {"name": "app", "project": {"name": "Web"}}}


def test_pull_request_watcher_baseline_then_review_and_update():
    ado = FakeAdo()
    emit, got = collector()
    w = PullRequestWatcher(CFG, ado, emit)
    # baseline: PR 42 known (reviewer call, then empty creator call)
    ado.pr_queue += [[_pr(42, "c1")], []]
    w.poll()
    assert got == [] and 42 in w._seen
    # next: PR 42 got a new commit (updated), PR 43 is a new review request
    ado.pr_queue += [[_pr(42, "c2"), _pr(43, "c1")], []]
    w.poll()
    kinds = {e["type"] for e in got[0]}
    assert kinds == {"pullrequest.updated", "pullrequest.review_requested"}


def _build(bid, finished="2026-12-11T08:05:00Z"):
    return {"id": bid, "buildNumber": f"n{bid}", "status": "completed", "result": "failed",
            "sourceBranch": "refs/heads/main", "finishTime": finished,
            "definition": {"name": "ci"}, "project": {"name": "Web"},
            "_links": {"web": {"href": f"https://x/{bid}"}}}


def test_build_watcher_baseline_then_failed():
    ado = FakeAdo()
    emit, got = collector()
    w = BuildWatcher(CFG, ado, emit)
    w.poll()  # baseline: records the cursor, no query
    assert got == [] and w._baseline_done
    ado.build_queue.append([_build(5678)])
    w.poll()
    assert len(got) == 1 and got[0][0]["dedupe_key"] == "ado:build:5678"
    assert 5678 in w._seen


def test_build_watcher_keeps_seen_when_emit_fails():
    ado = FakeAdo()
    emit, got = collector(ok=False)
    w = BuildWatcher(CFG, ado, emit)
    w.poll()  # baseline
    cursor0 = w._cursor
    ado.build_queue.append([_build(5678)])
    w.poll()
    assert len(got) == 1
    assert 5678 not in w._seen      # kept for a resend
    assert w._cursor == cursor0
