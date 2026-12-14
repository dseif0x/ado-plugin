from ado_plugin.config import QueryWatch
from ado_plugin.pipelines import build_failed_event, summary as build_summary
from ado_plugin.pullrequests import (pr_review_requested_event, pr_updated_event,
                                     summary as pr_summary)
from ado_plugin.queries import link_event, query_event
from ado_plugin.util import dedupe_key, now_iso, rfc3339, trim
from ado_plugin.workitems import (summary as wi_summary, work_item_assigned_event,
                                  work_item_mentioned_event, work_item_updated_event)

ORG = "myorg"


def test_dedupe_key_hashes_long_values():
    assert dedupe_key("ado:wi:", "123") == "ado:wi:123"
    long = dedupe_key("ado:wi:", "x" * 500)
    assert long.startswith("ado:wi:sha256:") and len(long) <= 200


def test_rfc3339_and_trim_and_now():
    assert rfc3339("2026-12-10T09:12:00Z") == "2026-12-10T09:12:00Z"
    assert rfc3339("2026-12-10T10:12:00.1234567+01:00") == "2026-12-10T09:12:00Z"
    assert rfc3339("not-a-date") == "not-a-date"
    assert trim("abcdef", 4) == "abc…"
    assert now_iso().endswith("Z")


WI = {
    "id": 1234, "rev": 7,
    "fields": {
        "System.Id": 1234, "System.Title": "Login page 500s", "System.WorkItemType": "Bug",
        "System.State": "Active", "System.AssignedTo": {"displayName": "Me", "uniqueName": "me@x"},
        "System.ChangedDate": "2026-12-11T08:00:00Z", "System.Rev": 7,
        "System.TeamProject": "Web", "System.Tags": "urgent",
    },
    "url": "https://dev.azure.com/myorg/_apis/wit/workItems/1234",
}


def test_work_item_summary_and_events():
    s = wi_summary(WI, ORG)
    assert s["id"] == 1234 and s["type"] == "Bug" and s["assigned_to"] == "Me"
    assert s["web_url"] == "https://dev.azure.com/myorg/Web/_workitems/edit/1234"

    assigned = work_item_assigned_event(WI, ORG)
    assert assigned["type"] == "workitem.assigned"
    assert assigned["dedupe_key"] == "ado:wi:assigned:1234"
    assert assigned["subject"] == "Bug 1234: Login page 500s"
    assert "State: Active" in assigned["text"]
    assert assigned["data"]["project"] == "Web"
    assert assigned["occurred_at"] == "2026-12-11T08:00:00Z"

    updated = work_item_updated_event(WI, ORG)
    assert updated["type"] == "workitem.updated"
    assert updated["dedupe_key"] == "ado:wi:1234:rev7"
    # a different revision yields a different dedupe key
    wi8 = {**WI, "fields": {**WI["fields"], "System.Rev": 8}}
    assert work_item_updated_event(wi8, ORG)["dedupe_key"] == "ado:wi:1234:rev8"


def test_work_item_mentioned_event():
    comment = {"id": 9002, "format": "html", "createdDate": "2026-12-11T10:02:11.5+01:00",
               "text": '<a href="#" data-vss-mention="version:2.0,me-guid">@Me</a> ' + "x" * 9000,
               "createdBy": {"id": "ALEX-GUID", "displayName": "Alex Weber"},
               "mentions": [{"artifactId": "me-guid", "artifactType": "Person"}]}
    ev = work_item_mentioned_event(WI, comment, ORG)
    assert ev["type"] == "workitem.mentioned"
    assert ev["dedupe_key"] == "ado:wi:1234:mention:9002"       # stable per comment
    assert ev["subject"] == "Mentioned in Bug 1234: Login page 500s"
    lines = ev["text"].split("\n")
    assert lines[0] == "Alex Weber mentioned me in Bug 1234: Login page 500s"
    assert "https://dev.azure.com/myorg/Web/_workitems/edit/1234" in lines
    assert lines[-1].startswith('<a href="#" data-vss-mention') and len(lines[-1]) == 8000
    assert ev["data"] == {"id": 1234, "title": "Login page 500s", "type": "Bug", "state": "Active",
                          "project": "Web", "comment_id": 9002, "author": "Alex Weber",
                          "author_id": "alex-guid", "created": "2026-12-11T10:02:11.5+01:00",
                          "format": "html", "edited": False,
                          "web_url": "https://dev.azure.com/myorg/Web/_workitems/edit/1234"}
    assert ev["occurred_at"] == "2026-12-11T09:02:11Z"          # the comment's time, RFC 3339
    assert len(ev["text"].encode()) < 64 * 1024                 # the hub's limit for text


def test_query_events():
    watch = QueryWatch(name="stale-features", wiql="q", title="Waits too long")
    ev = query_event(watch, WI, ORG)
    assert ev["type"] == "workitem.query.stale-features"
    assert ev["dedupe_key"] == "ado:wiql:stale-features:1234:rev7"
    assert ev["subject"] == "Waits too long: Bug 1234: Login page 500s"
    assert ev["text"].split("\n")[:2] == ['Query "Waits too long": newly matches',
                                          "Bug 1234: Login page 500s"]
    assert ev["data"]["query"] == "stale-features" and ev["data"]["reason"] == "entered"
    assert ev["data"]["id"] == 1234 and ev["data"]["state"] == "Active"
    assert ev["occurred_at"] == "2026-12-11T08:00:00Z"

    changed = query_event(QueryWatch(name="mine", wiql="q"), WI, ORG, "changed")
    assert changed["subject"] == "mine: Bug 1234: Login page 500s"      # no title: the name
    assert changed["text"].startswith('Query "mine": changed while matching\n')
    assert changed["data"]["reason"] == "changed"

    # extra fields: lines in the text for those with a value, and data.fields with "_" for "."
    rich = {**WI, "fields": {**WI["fields"], "Custom.Release": "M1", "System.ChangedBy": {
        "displayName": "Alex Weber", "uniqueName": "alex@x", "id": "aaaa-1111", "imageUrl": "x"},
        "System.Description": "d" * 9000}}
    more = QueryWatch(name="m", wiql="q", fields=("Custom.Release", "System.ChangedBy",
                                                   "Custom.Team", "System.Description"))
    ev = query_event(more, rich, ORG)
    assert ev["data"]["fields"] == {
        "Custom_Release": "M1", "Custom_Team": None, "System_Description": "d" * 3999 + "…",
        "System_ChangedBy": {"id": "aaaa-1111", "displayName": "Alex Weber", "uniqueName": "alex@x"}}
    tail = ev["text"].split("\n")[-3:]
    assert tail[:2] == ["Custom.Release: M1", "System.ChangedBy: Alex Weber"]
    assert tail[2].startswith("System.Description: ddd") and "Custom.Team" not in ev["text"]
    assert "fields" not in query_event(watch, rich, ORG)["data"]         # none asked for

    parent = {"id": 1200, "rev": 3, "fields": {"System.Title": "Login", "System.State": "In QA",
                                                "System.WorkItemType": "Feature"}}
    link = link_event(watch, parent, WI, "System.LinkTypes.Hierarchy-Forward", ORG)
    assert link["dedupe_key"] == "ado:wiql:stale-features:1200-1234:rev7"
    assert link["subject"] == "Waits too long: Bug 1234: Login page 500s"
    assert link["text"].split("\n")[:2] == [
        'Query "Waits too long": new link',
        "Linked from Feature 1200: Login (System.LinkTypes.Hierarchy-Forward)"]
    assert link["data"]["id"] == 1234 and link["data"]["rel"] == "System.LinkTypes.Hierarchy-Forward"
    assert link["data"]["source"] == {"id": 1200, "title": "Login", "type": "Feature",
                                      "state": "In QA"}
    assert link_event(more, parent, rich, "x", ORG)["data"]["fields"]["Custom_Release"] == "M1"


PR = {
    "pullRequestId": 42, "title": "Add retry to the uploader", "status": "active",
    "createdBy": {"displayName": "Alex Weber"},
    "sourceRefName": "refs/heads/retry", "targetRefName": "refs/heads/main",
    "creationDate": "2026-12-10T12:00:00Z",
    "lastMergeSourceCommit": {"commitId": "9fceb02f"},
    "repository": {"name": "app", "project": {"name": "Web"}},
}


def test_pull_request_summary_and_events():
    s = pr_summary(PR, ORG)
    assert s["id"] == 42 and s["repo"] == "app" and s["project"] == "Web"
    assert s["web_url"] == "https://dev.azure.com/myorg/Web/_git/app/pullrequest/42"

    rr = pr_review_requested_event(PR, ORG)
    assert rr["type"] == "pullrequest.review_requested"
    assert rr["dedupe_key"] == "ado:pr:42:reviewer"
    assert rr["subject"] == "PR !42: Add retry to the uploader"
    assert rr["data"]["author"] == "Alex Weber"
    assert rr["occurred_at"] == "2026-12-10T12:00:00Z"

    up = pr_updated_event(PR, ORG)
    assert up["type"] == "pullrequest.updated"
    assert up["dedupe_key"] == "ado:pr:42:9fceb02f"


BUILD = {
    "id": 5678, "buildNumber": "20261211.3", "status": "completed", "result": "failed",
    "sourceBranch": "refs/heads/main", "finishTime": "2026-12-11T08:05:00Z",
    "definition": {"name": "app-ci"}, "project": {"name": "Web"},
    "_links": {"web": {"href": "https://dev.azure.com/myorg/Web/_build/results?buildId=5678"}},
}


def test_build_failed_event():
    s = build_summary(BUILD)
    assert s["definition"] == "app-ci" and s["project"] == "Web"
    ev = build_failed_event(BUILD, ORG)
    assert ev["type"] == "build.failed"
    assert ev["dedupe_key"] == "ado:build:5678"
    assert ev["subject"] == "Build failed: app-ci #20261211.3"
    assert ev["data"]["result"] == "failed"
    assert ev["data"]["web_url"].endswith("buildId=5678")
    assert ev["occurred_at"] == "2026-12-11T08:05:00Z"
