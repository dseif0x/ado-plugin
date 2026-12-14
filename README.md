# ado-plugin

An Azure DevOps **MCP server** — work items, pull requests and pipelines over
the Azure DevOps REST API — that is also an **[agents-operator](https://github.com/dseif0x/agents-operator)
plugin**: it polls Azure DevOps and pushes events to the hub (work items assigned
to me, pull requests I review or own, failed pipeline runs) so routines can act
on them. Without the plugin settings it is a plain MCP server.

## Authentication: a Personal Access Token

Both halves authenticate to Azure DevOps with a **Personal Access Token (PAT)**,
sent as HTTP Basic with an empty username and the PAT as the password
(`Authorization: Basic base64(":" + PAT)`). Create one at
`https://dev.azure.com/<org>/_usersSettings/tokens` with at least:

- **Work Items** — Read & Write
- **Code** — Read & Write (pull requests)
- **Build** — Read

With `ADO_PLUGIN_READ_ONLY` set (see below), Read is enough for all three.

The REST base is `https://dev.azure.com/{org}`, API version `7.1`. The MCP
endpoint itself is guarded by a separate static bearer token (`MCP_BEARER_TOKEN`).

Validate the PAT without starting the server:

```
ADO_ORG=myorg ADO_PAT=xxxx python -m ado_plugin check
# -> authenticated as <you>; PAT OK — N project(s) visible.
```

## Running

```
ADO_ORG=myorg ADO_PAT=xxxx MCP_BEARER_TOKEN=$(openssl rand -hex 24) \
  python -m ado_plugin          # MCP server at :8080/mcp   health: /healthz
```

Requests need `Authorization: Bearer <MCP_BEARER_TOKEN>`; `/healthz` is open.

### Environment

| Variable | Default | Meaning |
| --- | --- | --- |
| `ADO_ORG` | — (required) | the Azure DevOps organisation |
| `ADO_PAT` | — (required to serve) | the Personal Access Token |
| `MCP_BEARER_TOKEN` | — (required to serve) | guards the MCP endpoint |
| `ADO_PROJECTS` | — (all projects) | CSV of projects the plugin watchers look at |
| `ADO_PLUGIN_DISABLED_TOOLS` | — | CSV of tools to hide, e.g. `wi_create` |
| `ADO_PLUGIN_READ_ONLY` | — (off) | `true` hides every tool that writes |
| `HOST` / `PORT` | `0.0.0.0` / `8080` | listen address |
| `AGENTS_OPERATOR_URL` | — | the hub's base URL (plugin mode) |
| `AGENTS_OPERATOR_PLUGIN_TOKEN` | — | the plugin token (plugin mode) |
| `PLUGIN_MCP_URL` | — | the URL sessions reach `/mcp` at (announced in the manifest) |
| `PLUGIN_EVENTS` | `workitems,pullrequests,pipelines` | which event families to watch; `mentions` is opt-in |
| `PLUGIN_WORKITEMS_POLL_SECONDS` | `60` | work-item poll interval |
| `PLUGIN_MENTIONS_POLL_SECONDS` | `60` | mention poll interval |
| `PLUGIN_PULLREQUESTS_POLL_SECONDS` | `60` | pull-request poll interval |
| `PLUGIN_PIPELINES_POLL_SECONDS` | `120` | pipeline poll interval |
| `PLUGIN_WIQL_WATCHERS` | — | your own WIQL queries as events (JSON, see below) |
| `PLUGIN_WIQL_POLL_SECONDS` | `300` | poll interval of those queries, unless one sets its own |
| `ADO_PLUGIN_NAME` / `ADO_PLUGIN_TITLE` | `azuredevops` / `Azure DevOps` | manifest name/title |

### MCP tools

Account & projects: `ado_whoami`, `project_list`, `repo_list`.

Work items: `wi_my` (assigned to me), `wi_query` (raw WIQL), `wi_saved_query`
(a query saved in Azure DevOps, by id or path), `wi_get`,
`wi_comments` (read), `wi_create`, `wi_update`, `wi_comment` (add).

Pull requests: `pr_list`, `pr_get`, `pr_threads`, `pr_comment`.

Pipelines / builds: `pipeline_runs`, `build_get`, `build_log`.

`wi_get` returns a short summary by default. Its options add to it:

| Option | Adds |
| --- | --- |
| `fields` | the named fields, by reference name (`System.Description`, `Custom.Release`, ...), under `fields`; a field the item doesn't have is `null`, a person is `{id, displayName, uniqueName}` |
| `relations` | `parent` (an id or `null`), `children` (ids) and `links`: every other link, `{type, rel, id}` for a work item (Related, ...), `{type, rel, url}` for a pull request, commit or attachment |
| `as_of` | nothing: it reads the item as it was at that time (ISO-8601, UTC), e.g. a second before `Microsoft.VSTS.Common.StateChangeDate` to see the previous state |

`wi_query` runs raw WIQL and returns up to `top` results (default 200, at most
1000). With `project` the query runs in that project and may use the `@project`
macro; without it, it covers the organisation. `team` (with `project`) is for a
team's macros such as `@CurrentIteration`. `time_precision` compares date fields
by the second, so a query may name a time of day; by default WIQL compares days
and refuses a time.

| Query | Result |
| --- | --- |
| `FROM WorkItems` | a summary per item |
| `FROM WorkItems`, with `fields` | `{id, fields}` per item: only the named fields, by reference name |
| `FROM WorkItemLinks` | a row per link: `{source, target, rel}` (ids and the link type, e.g. `System.LinkTypes.Hierarchy-Forward`). A row without `source` is a source-side item by itself |
| `FROM WorkItemLinks`, with `fields` | the same rows, each with the `fields` of its target |

`wi_saved_query(project, query)` runs a query saved in Azure DevOps, named by
its id or its path (`Shared Queries/Web team/Open bugs`): it reads the query's
WIQL and answers like `wi_query`, with the same options. So a team can keep its
queries where it edits them, and a link query works the same way.

`wi_comments` returns an item's comments newest first (`top`, default 10) with
id, author and `author_id`, created/modified, `format` (`markdown` or `html`),
the text as stored and `mentions`. When there are older comments, the answer's
`continuation_token` reads the next page. To find who a comment mentions, read
`mentions` (`type` `Person`, `id` lower-cased like `author_id`) instead of
parsing the text: the two formats write a mention differently.

Hide any tool with `ADO_PLUGIN_DISABLED_TOOLS` (comma-separated).

**Read-only mode:** `ADO_PLUGIN_READ_ONLY=true` hides every tool that changes
something in Azure DevOps (today `wi_create`, `wi_update`, `wi_comment`,
`pr_comment`), for an agent that should only look. Any value other than empty,
`0`, `false`, `no` or `off` turns it on. Each tool is marked as reading or
writing where it is defined (`@read_tool` / `@write_tool` in `server.py`) and
announces that mark as the MCP `readOnlyHint`; the mode goes by the mark, not by
tool names, so a writing tool added later is covered. `ADO_PLUGIN_DISABLED_TOOLS`
keeps working next to it. The plugin events are not affected. Behind the hidden
tools the REST client refuses every writing call as well (its writing methods
are marked the same way, and it sends nothing but GET and POST), so a tool
marked wrongly still can't write. For a limit outside this process, also give
the PAT read-only scopes.

## Plugin mode (agents-operator)

Set `AGENTS_OPERATOR_URL` and `AGENTS_OPERATOR_PLUGIN_TOKEN` and the server also
registers as the plugin `azuredevops` and pushes events. Each watcher runs in a
daemon thread, baselines on its first poll (so a restart doesn't replay old
items) and advances its cursor only after the hub has the events; delivery is at
least once, made harmless by stable `dedupe_key`s.

| Event type | When | `dedupe_key` |
| --- | --- | --- |
| `workitem.assigned` | a work item newly assigned to me | `ado:wi:assigned:<id>` |
| `workitem.updated` | a work item assigned to me changed | `ado:wi:<id>:rev<System.Rev>` |
| `workitem.mentioned` | someone else mentioned me in a new comment on a work item (`PLUGIN_EVENTS` with `mentions`) | `ado:wi:<id>:mention:<commentId>` |
| `pullrequest.review_requested` | an active PR where I'm a reviewer, first seen | `ado:pr:<prId>:reviewer` |
| `pullrequest.updated` | a PR I review/own got a new source commit | `ado:pr:<prId>:<lastMergeSourceCommit.commitId>` |
| `build.failed` | a completed pipeline/build run failed | `ado:build:<buildId>` |

Work items are found with a WIQL query on `[System.AssignedTo] = @Me` (in
`ADO_PROJECTS`, if set); pull
requests by listing active PRs with `searchCriteria.reviewerId` and
`searchCriteria.creatorId` per project; failed builds with
`statusFilter=completed&resultFilter=failed`.

Mentions are found with a WIQL query on `[System.Id] IN (@RecentMentions)` and
`[System.ChangedDate]` (in `ADO_PROJECTS`, if set). A hit only says that the item
has a comment mentioning me somewhere in the recent past and changed lately, so
for an item that changed since the last look the watcher reads its newest
comments and emits one `workitem.mentioned` per comment that was created since,
lists me in its `mentions` and isn't my own. While nothing changes that is two
requests per poll. An older comment that was edited since counts as well when
the edit added the mention (the watcher compares with the comment's last version
from before; `data.edited` says so). It reads further pages of comments while a
page is all new, up to 100 comments per item and poll.
"Me" is the PAT's account, by the id `ado_whoami` shows. See the
[plugin contract](https://github.com/dseif0x/agents-operator/blob/main/docs/PLUGINS.md).

### Your own queries as events

`PLUGIN_WIQL_WATCHERS` turns WIQL queries into event types of their own, for
what the built-in events don't cover ("a feature of mine waits for more than two
weeks", "a bug without a parent was created"). It is a JSON list:

```json
[
  {"name": "stale-features", "title": "Feature waits too long", "project": "Web",
   "wiql": "SELECT [System.Id] FROM WorkItems WHERE [System.TeamProject] = @project AND [System.WorkItemType] = 'Feature' AND [System.State] = 'Defined' AND [Microsoft.VSTS.Common.StateChangeDate] < @Today - 14"},
  {"name": "my-features", "on": "change", "poll_seconds": 120,
   "wiql": "SELECT [System.Id] FROM WorkItems WHERE [System.WorkItemType] = 'Feature' AND [System.CreatedBy] = @Me"}
]
```

| Key | Required | Meaning |
| --- | --- | --- |
| `name` | yes | `a-z`, `0-9`, `-`, up to 40; the event type is `workitem.query.<name>` |
| `wiql` | yes, or `saved` | the query; WIQL writes its strings in single quotes, so it sits well in JSON |
| `saved` | instead of `wiql` | the id or path of a query saved in `project` (`Shared Queries/Web team/Stale features`). It is read at every poll, so the team edits it in Azure DevOps; a changed query starts with a new baseline |
| `title` | no | shown in the routine dialog and in the event's subject (default: the name) |
| `project` | no | run the query in this project, which `@project` needs (default: the organisation) |
| `on` | no | `enter` (default): an event when an item newly matches. `change`: also when a matching item changes |
| `poll_seconds` | no | this query's interval (default `PLUGIN_WIQL_POLL_SECONDS`) |
| `fields` | no | more fields for the event, by reference name, e.g. `["Custom.Release", "System.AreaPath"]` |

Each query runs in a thread of its own and baselines on its first poll: what
matches then is not reported. After that an item that newly matches is one
event, `dedupe_key` `ado:wiql:<name>:<id>:rev<System.Rev>`; one that leaves the
result and matches again later is reported again. The event carries the item's
summary like `workitem.assigned`, plus `data.query` (the name) and `data.reason`
(`entered` or `changed`); the agent reads more with `wi_get`.

With `fields` the event also carries those fields of the item: as
`<reference name>: <value>` lines at the end of the text, and under
`data.fields` with the dots of the name written as `_`
(`data.fields.Custom_Release`), so a routine can filter on them and use them as
placeholders. For a link they are the target's fields.

A link query (`FROM WorkItemLinks`) is watched by its pairs: one event per new
link, about the target, with the source in the text and in `data.source` and
the link type in `data.rel` (`dedupe_key`
`ado:wiql:<name>:<source>-<target>:rev<target's System.Rev>`). `on: change` has
no effect there.

At most 40 queries, and a query that matches more than 1000 items is not watched
(a warning in the log says so): narrow it. A mistake in the JSON ends the start
with a message that names the entry.

## Deployment

Reference manifests are in `deploy/` (namespace `mcp`, a Deployment, a Service
and a NetworkPolicy; `secret.example.yaml` for the env). In a GitOps repo the
image is pinned by digest and the Secret is a SealedSecret. No volume is needed:
the PAT and tokens come from the Secret and nothing is written to disk.

## Development

```
PYTHONPATH=/tmp/pipboot/pipenv python3 -m pip install --target /tmp/adodeps -r requirements.txt pytest
PYTHONPATH=/tmp/adodeps:. python3 -m pytest -q
```

The tests need no network and no Azure DevOps. `.github/workflows/test.yml` runs
them on every pull request and on `main`, on Python 3.11 to 3.14.

## Security

- The Azure DevOps PAT and the MCP bearer token live only in the Secret; the hub
  never sees the PAT.
- The MCP endpoint is guarded by the bearer token.
- Event content (titles, PR descriptions, commit messages) is untrusted; the hub
  wraps it as quoted data for agents.
