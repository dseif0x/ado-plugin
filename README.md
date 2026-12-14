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
| `ADO_PLUGIN_NAME` / `ADO_PLUGIN_TITLE` | `azuredevops` / `Azure DevOps` | manifest name/title |

### MCP tools

Account & projects: `ado_whoami`, `project_list`, `repo_list`.

Work items: `wi_my` (assigned to me), `wi_query` (raw WIQL), `wi_get`,
`wi_comments` (read), `wi_create`, `wi_update`, `wi_comment` (add).

Pull requests: `pr_list`, `pr_get`, `pr_threads`, `pr_comment`.

Pipelines / builds: `pipeline_runs`, `build_get`, `build_log`.

`wi_get` returns a short summary by default. Its options add to it:

| Option | Adds |
| --- | --- |
| `fields` | the named fields, by reference name (`System.Description`, `Custom.Release`, ...), under `fields`; a field the item doesn't have is `null`, a person is `{id, displayName, uniqueName}` |
| `relations` | `parent` (an id or `null`) and `children` (ids) |
| `as_of` | nothing: it reads the item as it was at that time (ISO-8601, UTC), e.g. a second before `Microsoft.VSTS.Common.StateChangeDate` to see the previous state |

`wi_query` runs raw WIQL and returns up to 200 results. With `project` the
query runs in that project and may use the `@project` macro; without it, it
covers the organisation.

| Query | Result |
| --- | --- |
| `FROM WorkItems` | a summary per item |
| `FROM WorkItems`, with `fields` | `{id, fields}` per item: only the named fields, by reference name |
| `FROM WorkItemLinks` | a row per link: `{source, target, rel}` (ids and the link type, e.g. `System.LinkTypes.Hierarchy-Forward`). A row without `source` is a source-side item by itself |
| `FROM WorkItemLinks`, with `fields` | the same rows, each with the `fields` of its target |

`wi_comments` returns an item's comments newest first (`top`, default 10) with
id, author and `author_id`, created/modified, `format` (`markdown` or `html`),
the text as stored and `mentions`. To find who a comment mentions, read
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
keeps working next to it. The plugin events are not affected. The mode only
hides tools: for a hard limit, also give the PAT read-only scopes.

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

Work items are found with a WIQL query on `[System.AssignedTo] = @Me`; pull
requests by listing active PRs with `searchCriteria.reviewerId` and
`searchCriteria.creatorId` per project; failed builds with
`statusFilter=completed&resultFilter=failed`.

Mentions are found with a WIQL query on `[System.Id] IN (@RecentMentions)` and
`[System.ChangedDate]` (in `ADO_PROJECTS`, if set). A hit only says that the item
has a comment mentioning me somewhere in the recent past and changed lately, so
for an item that changed since the last look the watcher reads its newest
comments and emits one `workitem.mentioned` per comment that was created since,
lists me in its `mentions` and isn't my own. While nothing changes that is two
requests per poll. A mention added by editing an older comment is not reported.
"Me" is the PAT's account, by the id `ado_whoami` shows. See the
[plugin contract](https://github.com/dseif0x/agents-operator/blob/main/docs/PLUGINS.md).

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

## Security

- The Azure DevOps PAT and the MCP bearer token live only in the Secret; the hub
  never sees the PAT.
- The MCP endpoint is guarded by the bearer token.
- Event content (titles, PR descriptions, commit messages) is untrusted; the hub
  wraps it as quoted data for agents.
