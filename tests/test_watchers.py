"""Watcher behaviour against a fake Azure DevOps client: baseline poll emits
nothing, later polls emit, and a failed emit keeps the cursor for a resend."""
from ado_plugin.config import Config
from ado_plugin.pipelines import BuildWatcher
from ado_plugin.pullrequests import PullRequestWatcher
from ado_plugin.workitems import MentionWatcher, WorkItemWatcher

CFG = Config(ado_org="myorg", projects=("Web",))


class FakeAdo:
    def __init__(self):
        self.wiql_queue = []     # list of lists of ids
        self.wi = {}             # id -> work item dict
        self.pr_queue = []       # list of lists (one per pull_requests call)
        self.build_queue = []    # list of lists (one per builds call)
        self.queries = []        # every WIQL text, in call order
        self.comments = {}       # work item id -> its comments, newest first
        self.comment_reads = []  # (project, id, top) per work_item_comments call
        self.me_id = "me-guid"

    def me(self):
        return {"id": self.me_id, "providerDisplayName": "Me",
                "properties": {"Account": {"$value": "me@x"}}}

    def projects(self):
        return [{"name": "Web"}]

    def wiql(self, query, project=None):
        self.queries.append(query)
        return {"workItems": [{"id": i} for i in self.wiql_queue.pop(0)]}

    def work_item_comments(self, project, id, top=10):
        self.comment_reads.append((project, id, top))
        found = self.comments.get(id, [])
        return {"totalCount": len(found), "count": len(found), "comments": found}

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


def _comment(cid, created, author="alex-guid", mentions=("ME-GUID",), text="@<ME-GUID> please look"):
    """A comment as the comments API lists it. A Markdown comment writes the
    mentioned person's id in upper case."""
    return {"id": cid, "text": text, "format": "markdown", "createdDate": created,
            "modifiedDate": created, "createdBy": {"id": author, "displayName": "Alex Weber"},
            "mentions": [{"artifactId": m, "artifactType": "Person", "commentId": cid}
                         for m in mentions]}


CURSOR = "2026-12-11T09:00:00Z"   # put in place of the baseline's "now"
BEFORE, AFTER = "2026-12-11T08:59:59Z", "2026-12-11T09:05:00.5Z"


def _mention_watcher(ado, ok=True, cfg=CFG):
    """A mention watcher after its baseline poll over item 1 (rev 1)."""
    emit, got = collector(ok)
    w = MentionWatcher(cfg, ado, emit)
    ado.wi = {1: _wi(1, 1)}
    ado.wiql_queue.append([1])
    w.poll()
    assert got == [] and ado.comment_reads == []      # the baseline reads no comments
    w._cursor = CURSOR
    return w, got


def test_mention_watcher_emits_one_event_per_new_comment_that_mentions_me():
    ado = FakeAdo()
    w, got = _mention_watcher(ado)
    assert "[System.Id] IN (@RecentMentions)" in ado.queries[0]
    # item 1 changed (rev 2): its newest comments are read
    ado.wi = {1: _wi(1, 2)}
    ado.wiql_queue.append([1])
    ado.comments[1] = [
        _comment(905, AFTER, author="me-guid"),                       # my own comment
        _comment(904, AFTER, mentions=("sam-guid",)),                 # mentions someone else
        _comment(903, AFTER, mentions=()),                            # mentions nobody
        _comment(902, AFTER),                                         # the one that counts
        _comment(901, BEFORE),                                        # older than the cursor
    ]
    w.poll()
    assert ado.comment_reads == [("Web", 1, 20)]
    assert len(got) == 1 and len(got[0]) == 1
    ev = got[0][0]
    assert ev["type"] == "workitem.mentioned" and ev["dedupe_key"] == "ado:wi:1:mention:902"
    assert ev["data"]["comment_id"] == 902 and ev["data"]["author"] == "Alex Weber"
    # the next poll sees the item changed again, but not the same comment twice
    # (also when the comment is still inside the window)
    assert w._cursor > CURSOR and 902 in w._sent
    w._cursor = CURSOR
    ado.wi = {1: _wi(1, 3)}
    ado.wiql_queue.append([1])
    w.poll()
    assert len(got) == 1 and len(ado.comment_reads) == 2


def test_mention_watcher_reads_comments_only_of_items_that_changed():
    ado = FakeAdo()
    w, got = _mention_watcher(ado)
    ado.comments[1] = [_comment(902, AFTER)]
    ado.wiql_queue.append([1])          # still in the window, same revision as at the baseline
    w.poll()
    assert ado.comment_reads == [] and got == []
    w._cursor = CURSOR
    # an item first seen after the baseline counts as changed
    ado.wi = {1: _wi(1, 1), 2: _wi(2, 5)}
    ado.comments[2] = [_comment(950, AFTER)]
    ado.wiql_queue.append([1, 2])
    w.poll()
    assert ado.comment_reads == [("Web", 2, 20)]
    assert [e["dedupe_key"] for e in got[0]] == ["ado:wi:2:mention:950"]


def test_mention_watcher_keeps_cursor_when_emit_fails():
    ado = FakeAdo()
    w, got = _mention_watcher(ado, ok=False)
    ado.wi = {1: _wi(1, 2)}
    ado.comments[1] = [_comment(902, AFTER)]
    ado.wiql_queue += [[1], [1]]
    w.poll()
    assert len(got) == 1 and w._cursor == CURSOR and 902 not in w._sent
    w.poll()                            # same item, same revision: read and sent again
    assert len(got) == 2 and got[1][0]["dedupe_key"] == "ado:wi:1:mention:902"


def test_mention_watcher_limits_the_query_to_the_configured_projects():
    ado = FakeAdo()
    cfg = Config(ado_org="myorg", projects=("Web", "Bob's"))
    _mention_watcher(ado, cfg=cfg)
    assert "AND [System.TeamProject] IN ('Web', 'Bob''s')" in ado.queries[0]
    ado2 = FakeAdo()
    _mention_watcher(ado2, cfg=Config(ado_org="myorg"))
    assert "System.TeamProject" not in ado2.queries[0]


def test_mention_watcher_compares_ids_without_regard_to_case():
    ado = FakeAdo()
    ado.me_id = "ME-Guid"               # however Azure DevOps writes the account's id
    w, got = _mention_watcher(ado)
    ado.wi = {1: _wi(1, 2)}
    ado.comments[1] = [_comment(902, AFTER, mentions=("me-GUID",)),
                       _comment(901, AFTER, author="Me-Guid")]        # my own, in another case
    ado.wiql_queue.append([1])
    w.poll()
    assert [e["dedupe_key"] for e in got[0]] == ["ado:wi:1:mention:902"]


def test_mention_watcher_needs_to_know_who_i_am():
    ado = FakeAdo()
    ado.me_id = ""
    w, got = _mention_watcher(ado)
    ado.wi = {1: _wi(1, 2)}
    ado.comments[1] = [_comment(902, AFTER, mentions=("",))]
    ado.wiql_queue.append([1])
    try:
        w.poll()
        assert False, "expected an error: no account id"
    except RuntimeError:
        pass
    assert got == [] and w._cursor == CURSOR
    ado.me_id = "me-guid"               # asked again on the next poll
    ado.comments[1] = [_comment(902, AFTER)]
    ado.wiql_queue.append([1])
    w.poll()
    assert len(got) == 1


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
