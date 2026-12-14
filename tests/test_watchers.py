"""Watcher behaviour against a fake Azure DevOps client: baseline poll emits
nothing, later polls emit, and a failed emit keeps the cursor for a resend."""
from ado_plugin.ado import AdoError
from ado_plugin.config import Config, QueryWatch
from ado_plugin.pipelines import BuildWatcher
from ado_plugin.pullrequests import PullRequestWatcher
from ado_plugin.queries import QueryWatcher
from ado_plugin.workitems import MentionWatcher, WorkItemWatcher

CFG = Config(ado_org="myorg", projects=("Web",))


class FakeAdo:
    def __init__(self):
        self.wiql_queue = []     # per wiql call: a list of ids, or a whole WIQL answer
        self.wi = {}             # id -> work item dict
        self.pr_queue = []       # list of lists (one per pull_requests call)
        self.build_queue = []    # list of lists (one per builds call)
        self.queries = []        # every WIQL text, in call order
        self.query_projects = [] # the project of every WIQL call (None: the organisation)
        self.batch_reads = []    # the ids of every work_items call
        self.batch_fields = []   # ... and the fields it asked for
        self.comments = {}       # work item id -> its comments, newest first
        self.comment_reads = []  # (project, id, top) per work_item_comments call
        self.me_id = "me-guid"
        self.versions = {}       # comment id -> its versions
        self.version_reads = []  # (project, id, comment id) per versions call
        self.versions_fail = False
        self.saved = {}          # the saved query the queries API returns
        self.saved_reads = []    # (project, query) per saved_query call

    def me(self):
        return {"id": self.me_id, "providerDisplayName": "Me",
                "properties": {"Account": {"$value": "me@x"}}}

    def projects(self):
        return [{"name": "Web"}]

    def wiql(self, query, project=None):
        self.queries.append(query)
        self.query_projects.append(project)
        answer = self.wiql_queue.pop(0)
        if isinstance(answer, dict):
            return answer
        return {"workItems": [{"id": i} for i in answer]}

    def work_item_comments(self, project, id, top=10, continuation_token=None):
        read = (project, id, top)
        self.comment_reads.append(read if continuation_token is None else read + (continuation_token,))
        found = self.comments.get(id, [])
        if found and isinstance(found[0], list):      # pages: the token is the next one's index
            page = int(continuation_token or 0)
            more = str(page + 1) if page + 1 < len(found) else None
            return {"totalCount": sum(map(len, found)), "comments": found[page],
                    "continuationToken": more}
        return {"totalCount": len(found), "count": len(found), "comments": found}

    def saved_query(self, project, query):
        self.saved_reads.append((project, query))
        return self.saved

    def work_item_comment_versions(self, project, id, comment_id):
        self.version_reads.append((project, id, comment_id))
        if self.versions_fail:
            raise AdoError(500, "boom")
        return self.versions.get(comment_id, [])

    def work_items(self, ids, fields=None):
        self.batch_fields.append(list(fields or []))
        self.batch_reads.append(list(ids))
        return [self.wi[i] for i in ids if i in self.wi]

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


def test_work_item_watcher_looks_only_at_the_configured_projects():
    ado = FakeAdo()
    emit, _ = collector()
    w = WorkItemWatcher(Config(ado_org="myorg", projects=("Web", "Bob's")), ado, emit)
    ado.wiql_queue += [[], []]
    w.poll()                            # baseline
    w.poll()                            # changed since
    clause = " AND [System.TeamProject] IN ('Web', 'Bob''s') ORDER BY"
    assert clause in ado.queries[0] and "ChangedDate] >=" not in ado.queries[0]
    assert clause in ado.queries[1] and "ChangedDate] >=" in ado.queries[1]
    # without ADO_PROJECTS: every project, as before
    ado2 = FakeAdo()
    w2 = WorkItemWatcher(Config(ado_org="myorg"), ado2, emit)
    ado2.wiql_queue += [[], []]
    w2.poll()
    w2.poll()
    assert all("System.TeamProject" not in q for q in ado2.queries)
    assert ado2.queries[0] == ("SELECT [System.Id] FROM workitems WHERE [System.AssignedTo] = @Me "
                               "ORDER BY [System.ChangedDate] DESC")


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


def _comment(cid, created, author="alex-guid", mentions=("ME-GUID",), text="@<ME-GUID> please look",
             modified=None, version=1):
    """A comment as the comments API lists it. A Markdown comment writes the
    mentioned person's id in upper case."""
    return {"id": cid, "text": text, "format": "markdown", "createdDate": created,
            "version": version,
            "modifiedDate": modified or created, "createdBy": {"id": author, "displayName": "Alex Weber"},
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


def _version(n, modified, text):
    return {"version": n, "modifiedDate": modified, "text": text}


def test_mention_watcher_reports_a_mention_added_by_editing_an_older_comment():
    ado = FakeAdo()
    w, got = _mention_watcher(ado)
    ado.wi = {1: _wi(1, 2)}
    ado.wiql_queue.append([1])
    ado.comments[1] = [
        _comment(804, BEFORE, modified=AFTER, version=3),     # got the mention in an earlier edit
        _comment(803, BEFORE, modified=AFTER, version=3),     # the edit added the mention
        _comment(802, BEFORE, modified=AFTER, version=2),     # mentioned me before the edit too
        _comment(801, BEFORE),                                # old and untouched
        _comment(800, BEFORE, modified=AFTER, version=2, mentions=("sam-guid",)),
    ]
    ado.versions = {
        803: [_version(3, AFTER, "@<ME-GUID> please look"), _version(1, BEFORE, "please look"),
              _version(2, BEFORE, "please look, someone")],
        802: [_version(1, BEFORE, "@<ME-GUID> plaese look"), _version(2, AFTER, "@<ME-GUID> please look")],
        # the last version from before the cursor decides, not the first
        804: [_version(1, BEFORE, "please look"), _version(2, BEFORE, "@<ME-GUID> plaese look"),
              _version(3, AFTER, "@<ME-GUID> please look")],
    }
    w.poll()
    # only edited comments that name me are looked up
    assert ado.version_reads == [("Web", 1, 804), ("Web", 1, 803), ("Web", 1, 802)]
    assert [e["dedupe_key"] for e in got[0]] == ["ado:wi:1:mention:803"]
    ev = got[0][0]
    assert ev["data"]["edited"] is True and "Edited: " + AFTER in ev["text"]
    assert ev["occurred_at"] == "2026-12-11T09:05:00Z"               # when it was edited


def test_mention_watcher_does_not_report_an_edit_it_cannot_check():
    ado = FakeAdo()
    w, got = _mention_watcher(ado)
    ado.wi = {1: _wi(1, 2)}
    ado.wiql_queue.append([1])
    ado.comments[1] = [_comment(902, AFTER), _comment(803, BEFORE, modified=AFTER, version=2)]
    ado.versions_fail = True
    w.poll()                                                          # the new comment still goes out
    assert [e["dedupe_key"] for e in got[0]] == ["ado:wi:1:mention:902"]
    assert got[0][0]["data"]["edited"] is False
    # no version from before the cursor (or none at all): not reported either
    ado.versions_fail = False
    ado.versions = {803: [_version(2, AFTER, "please look")]}
    w._cursor = CURSOR
    ado.wi = {1: _wi(1, 3)}
    ado.wiql_queue.append([1])
    w.poll()
    assert len(got) == 1


def test_mention_watcher_reads_older_pages_while_a_page_is_all_new():
    ado = FakeAdo()
    w, got = _mention_watcher(ado)
    ado.wi = {1: _wi(1, 2), 2: _wi(2, 2)}
    ado.wiql_queue.append([1, 2])
    quiet = [_comment(600 + i, AFTER, mentions=()) for i in range(20)]
    # item 1: two pages of new comments, the mention on the second; a third page is not read,
    # as the second already reaches back before the cursor
    ado.comments[1] = [quiet, [_comment(550, AFTER), _comment(549, BEFORE, mentions=())],
                       [_comment(500, BEFORE)]]
    # item 2: nothing but new comments: reading stops after five pages
    ado.comments[2] = [quiet] * 8
    w.poll()
    assert ado.comment_reads == [("Web", 1, 20), ("Web", 1, 20, "1"),
                                 ("Web", 2, 20), ("Web", 2, 20, "1"), ("Web", 2, 20, "2"),
                                 ("Web", 2, 20, "3"), ("Web", 2, 20, "4")]
    assert [e["dedupe_key"] for e in got[0]] == ["ado:wi:1:mention:550"]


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


STALE = QueryWatch(name="stale", wiql="SELECT [System.Id] FROM WorkItems WHERE ...",
                   title="Waits too long")


def _query_watcher(ado, watch=STALE, ok=True):
    emit, got = collector(ok)
    return QueryWatcher(watch, CFG, ado, emit), got


def test_query_watcher_baseline_then_an_event_per_item_that_newly_matches():
    ado = FakeAdo()
    w, got = _query_watcher(ado)
    assert w.name == "query watcher stale" and w.poll_seconds == 300
    ado.wiql_queue.append([1, 2])
    w.poll()                                  # baseline: 1 and 2 match already
    assert got == [] and ado.batch_reads == []
    ado.wi = {3: _wi(3, 4)}
    ado.wiql_queue.append([1, 2, 3])
    w.poll()
    assert ado.batch_reads == [[3]]           # only the new item is read
    assert [(e["type"], e["dedupe_key"]) for e in got[0]] == [
        ("workitem.query.stale", "ado:wiql:stale:3:rev4")]
    assert got[0][0]["data"]["reason"] == "entered"
    ado.wiql_queue.append([1, 2, 3])
    w.poll()                                  # nothing new
    assert len(got) == 1 and ado.batch_reads == [[3]]
    assert ado.query_projects == [None, None, None]


def test_query_watcher_reports_an_item_again_when_it_comes_back():
    ado = FakeAdo()
    w, got = _query_watcher(ado)
    ado.wi = {1: _wi(1, 1)}
    ado.wiql_queue += [[], [1], [], [1]]
    w.poll()                                  # baseline: nothing matches
    w.poll()                                  # 1 matches
    w.poll()                                  # 1 left the result
    ado.wi = {1: _wi(1, 3)}                   # ... changed, and matches again
    w.poll()
    assert [e["dedupe_key"] for batch in got for e in batch] == [
        "ado:wiql:stale:1:rev1", "ado:wiql:stale:1:rev3"]


def test_query_watcher_on_change_reports_a_matching_item_that_changed():
    ado = FakeAdo()
    watch = QueryWatch(name="mine", wiql="q", on="change", poll_seconds=120, project="Web")
    w, got = _query_watcher(ado, watch)
    assert w.poll_seconds == 120
    ado.wi = {1: _wi(1, 1), 2: _wi(2, 1)}
    ado.wiql_queue += [[1, 2], [1, 2], [1, 2, 3]]
    w.poll()                                  # baseline reads the revisions
    assert got == [] and ado.batch_reads == [[1, 2]]
    w.poll()                                  # same revisions: nothing
    assert got == []
    ado.wi = {1: _wi(1, 2), 2: _wi(2, 1), 3: _wi(3, 9)}
    w.poll()
    assert {(e["dedupe_key"], e["data"]["reason"]) for e in got[0]} == {
        ("ado:wiql:mine:1:rev2", "changed"), ("ado:wiql:mine:3:rev9", "entered")}
    assert ado.query_projects == ["Web", "Web", "Web"]   # the query runs in its project
    # the default, `enter`, says nothing about a change
    ado2 = FakeAdo()
    w2, got2 = _query_watcher(ado2)
    ado2.wi = {1: _wi(1, 1)}
    ado2.wiql_queue += [[1], [1]]
    w2.poll()
    ado2.wi = {1: _wi(1, 2)}
    w2.poll()
    assert got2 == []


def test_query_watcher_keeps_what_it_knows_when_emit_fails():
    ado = FakeAdo()
    w, got = _query_watcher(ado, ok=False)
    ado.wi = {1: _wi(1, 1)}
    ado.wiql_queue += [[], [1], [1]]
    w.poll()
    w.poll()
    assert len(got) == 1 and w._known == {}
    w.poll()                                  # sent again
    assert len(got) == 2 and got[1][0]["dedupe_key"] == "ado:wiql:stale:1:rev1"


def _links(*pairs):
    """The answer of a link query: each source by itself, then its links."""
    rows = [{"rel": None, "source": None, "target": {"id": s}} for s in dict.fromkeys(p[0] for p in pairs)]
    rows += [{"rel": "System.LinkTypes.Hierarchy-Forward", "source": {"id": s}, "target": {"id": t}}
             for s, t in pairs]
    return {"queryType": "oneHop", "queryResultType": "workItemLink", "workItemRelations": rows}


def test_query_watcher_watches_a_link_query_by_its_pairs():
    ado = FakeAdo()
    watch = QueryWatch(name="new-work", wiql="SELECT [System.Id] FROM WorkItemLinks ...", on="change")
    w, got = _query_watcher(ado, watch)
    ado.wiql_queue.append(_links((10, 11)))
    w.poll()                                  # baseline
    assert got == [] and ado.batch_reads == []
    ado.wi = {10: _wi(10, 3), 11: _wi(11, 2), 12: _wi(12, 5)}
    ado.wiql_queue.append(_links((10, 11), (10, 12)))
    w.poll()
    assert ado.batch_reads == [[10, 12]]      # the new pair's two items
    assert len(got[0]) == 1                   # the source by itself is no event
    ev = got[0][0]
    assert ev["type"] == "workitem.query.new-work"
    assert ev["dedupe_key"] == "ado:wiql:new-work:10-12:rev5"
    assert ev["data"]["id"] == 12 and ev["data"]["source"]["id"] == 10
    assert ev["data"]["rel"] == "System.LinkTypes.Hierarchy-Forward"
    # a changed target is no event for a link query, whatever `on` says
    ado.wi[12] = _wi(12, 6)
    ado.wiql_queue.append(_links((10, 11), (10, 12)))
    w.poll()
    assert len(got) == 1
    # a link query that finds nothing is still a link query
    ado.wiql_queue += [{"queryResultType": "workItemLink", "workItemRelations": []},
                       _links((10, 12))]
    w.poll()
    w.poll()
    assert len(got) == 2 and got[1][0]["dedupe_key"] == "ado:wiql:new-work:10-12:rev6"


def test_query_watcher_reads_only_real_items_for_a_link_of_a_new_source():
    ado = FakeAdo()
    w, got = _query_watcher(ado, QueryWatch(name="new-work", wiql="q"))
    ado.wiql_queue += [_links((10, 11)), _links((10, 11), (20, 21))]
    ado.wi = {20: _wi(20, 1), 21: _wi(21, 1)}
    w.poll()
    w.poll()                                  # source 20 is new, and so is its row by itself
    assert ado.batch_reads == [[20, 21]]      # no read for the row without source
    assert [e["dedupe_key"] for e in got[0]] == ["ado:wiql:new-work:20-21:rev1"]


def test_query_watcher_does_not_watch_a_query_with_too_many_results():
    ado = FakeAdo()
    w, got = _query_watcher(ado, QueryWatch(name="all", wiql="q", on="change"))
    ado.wi = {i: _wi(i, 1) for i in range(1, 1002)}
    ado.wiql_queue.append(list(range(1, 1002)))            # 1001 results
    w.poll()
    assert not w._baseline_done and ado.batch_reads == []
    ado.wiql_queue.append(list(range(1, 451)))             # narrowed: 450
    w.poll()
    assert w._baseline_done and got == []
    assert [len(ids) for ids in ado.batch_reads] == [200, 200, 50]   # the batch API's limit


def test_query_watcher_reads_and_reports_the_extra_fields():
    ado = FakeAdo()
    watch = QueryWatch(name="release", wiql="q", fields=("Custom.Release", "system.state"))
    w, got = _query_watcher(ado, watch)
    item = _wi(1, 2)
    item["fields"]["Custom.Release"] = "M1"
    ado.wi = {1: item}
    ado.wiql_queue += [[], [1]]
    w.poll()
    w.poll()
    asked = ado.batch_fields[0]
    assert asked[-1] == "Custom.Release" and "System.Title" in asked
    assert [f.lower() for f in asked].count("system.state") == 1     # not asked for twice
    assert got[0][0]["data"]["fields"] == {"Custom_Release": "M1", "system_state": "Active"}


def test_query_watcher_runs_a_saved_query_and_rebaselines_when_it_changes():
    ado = FakeAdo()
    watch = QueryWatch(name="team", saved="Shared Queries/Web team/Stale", project="Web")
    w, got = _query_watcher(ado, watch)
    ado.saved = {"isFolder": False, "wiql": "SELECT [System.Id] FROM WorkItems WHERE A"}
    ado.wi = {1: _wi(1, 1), 2: _wi(2, 1), 3: _wi(3, 1)}
    ado.wiql_queue += [[1], [1, 2]]
    w.poll()                                  # baseline
    w.poll()                                  # 2 newly matches
    assert ado.saved_reads == [("Web", "Shared Queries/Web team/Stale")] * 2
    assert ado.queries == [ado.saved["wiql"]] * 2 and ado.query_projects == ["Web", "Web"]
    assert [e["dedupe_key"] for e in got[0]] == ["ado:wiql:team:2:rev1"]
    # someone edits the query in Azure DevOps: what it matches now is the new baseline
    ado.saved = {"isFolder": False, "wiql": "SELECT [System.Id] FROM WorkItems WHERE B"}
    ado.wiql_queue += [[2, 3], [2, 3, 1]]
    w.poll()
    assert len(got) == 1 and ado.queries[-1].endswith("WHERE B")
    w.poll()                                  # and from there on as usual
    assert [e["dedupe_key"] for e in got[1]] == ["ado:wiql:team:1:rev1"]


def test_query_watcher_fails_on_a_folder_or_a_query_without_wiql():
    for saved in ({"isFolder": True, "wiql": "q"}, {"isFolder": False}):
        ado = FakeAdo()
        ado.saved = saved
        w, got = _query_watcher(ado, QueryWatch(name="team", saved="x", project="Web"))
        try:
            w.poll()
            assert False, "expected an error"
        except RuntimeError:
            pass
        assert ado.queries == [] and not w._baseline_done
