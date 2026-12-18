# omnara-utils

`omnara-export` copies [Omnara](https://omnara.com) **agents** and **projects** to disk. It is read-only: it
only sends `GET` requests. There is no import or restore command.

## Setup

Needs [uv](https://docs.astral.sh/uv/) and Python 3.13 or newer.

```bash
uv sync
uv run omnara-export --help
```

The token is `$OMNARA_TOKEN`, else the `token` key of `~/.config/omnara/config.json`. The `org_id` and
`project_id` in that file are deliberately never used: name the organization yourself.

## Use

`--org`, `--project` and `--agent` take an ID or an exact name. Set these to your own values first:

```bash
export OMNARA_ORG_ID=org_...   # or pass --org to each command
PROJECT="My project"
AGENT="agt_..."
```

```bash
uv run omnara-export projects                                    # every project in the organization
uv run omnara-export projects --project "$PROJECT" --out ../omnara-backup
uv run omnara-export agents                                      # every agent in the organization
uv run omnara-export agents --project "$PROJECT" --include-archived
uv run omnara-export agents --agent "$AGENT"
```

| Flag | Meaning |
|---|---|
| `--org ORG` | Organization (default `$OMNARA_ORG_ID`; with neither, the available ones are listed) |
| `--project PROJ` | Limit to this project; repeatable. Default: every project |
| `--agent AGENT` | `agents` only: limit to this agent; repeatable. Its subagents are not added |
| `--include-archived` | Include archived agents. Not needed for an archived agent named by ID |
| `--out DIR` | A new or empty directory (default `./omnara-export-<UTC time>`). Anything else is refused |

Subagents are always included (the API hides them from its agent list unless asked). An ambiguous or unknown
name is an error that lists the candidates.

| Exit | Meaning |
|---|---|
| 0 | Complete |
| 1 | Finished or stopped part-way: some items failed. Listed on stderr and in `manifest.json` |
| 2 | Bad usage or refusal (unknown or ambiguous name, non-empty `--out`, no organization). Nothing written |
| 3 | API, auth or disk failure before anything useful could be exported |

**An export is complete only if `manifest.json` says `"complete": true`.** Complete means everything the
token can see: a project-scoped token may not see every project. An interrupted run leaves it
`false`. A list file that could not be read to the end says `"complete": false` itself.

`$OMNARA_API` overrides `https://api.omnara.com/v1` (https required, except loopback).

## Output

Directories are `0700` and files `0600`. Directory names are `<name>__<id>`, so equal names never collide.

```text
manifest.json                     version, time, API base, scope, options, counts, items, errors
org/                              projects only: what configs refer to by name
  org.json  model-provider-configs.json  machines.json  machine-pools.json
  models/<provider>__<id>.json
projects/<name>__<id>/
  project.json
  agents/<name>__<id>/
    agent.json                    the agent, its machine IDs and MCP connections
    config.record.json            current config as the API returns it (verbatim source included)
    config.yaml                   the definition
    config.compiled.json
  agent-profiles/<name>__<id>/    projects only from here down
    profile.json  config.record.json  config.yaml  config.compiled.json
  cron-triggers.json  integrations.json  secrets.json  skills.json  memory-stores.json
  model-grants.json  machine-grants.json  machine-pool-grants.json
  skills/<name>__<id>.json        SKILL.md text and the file list
  memory-stores/<name>__<id>/
    store.json
    files/<path>                  file contents
```

`config.yaml` is the saved source byte for byte when it was YAML. A JSON source is converted to YAML. A
config saved without a source gets the one the API generates from the compiled definition.
An agent with no current config has no config files, and `"config": null` in its manifest item.

## Handle exports as secrets

Secret **values** are never exported: `secrets.json` holds metadata only. But several plain-text fields
are returned by the API exactly as stored, and are written **unredacted** so that the export stays usable:

- agent config definitions: `env_overlay` of machine sources, provider options, instructions
- model provider configs: `headers`; machines: `env`; machine pools: `default_machine_env`,
  provider options and config
- cron message templates and memory files

If a credential was typed into any of these, it is in the export. Do not commit or share an export
without reading it.

## Not exported

- Agent event logs and conversation transcripts
- Secret values, API keys, tokens, members, invitations, budgets, usage reports
- Skill packages: only `SKILL.md` and the file names and sizes (the API serves no other contents)
- Artifacts, tool calls, interactions, queued inputs, turn traces
- Event webhooks, OTel exporters, integration subscriptions, actors
- Earlier config versions, memory file history, and empty memory directories
- Organization-level agents or resources outside any project in scope

The export is not a snapshot: changes made while it runs may or may not be in it.

## Development

```bash
mise run test
mise run lint
```
