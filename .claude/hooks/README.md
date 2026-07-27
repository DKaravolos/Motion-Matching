# Token usage tracking → Linear or GitHub

`track_tokens.py` runs as a Claude Code **Stop** and **SessionEnd** hook
(registered in `.claude/settings.json`). It sums the session's token usage from
the transcript and upserts a single comment on the matching issue with a
per-model breakdown and a rough cost estimate.

Pick where it posts with `TOKEN_TRACK_TARGET`:

| `TOKEN_TRACK_TARGET` | Posts to | Auth token |
| --- | --- | --- |
| `linear` (default) | a Linear work item (GraphQL API) | `LINEAR_API_KEY` |
| `github` | a GitHub issue/PR (REST API) | `GITHUB_TOKEN` |

Everything except "which issue?" resolution and the two API calls is shared
between targets: transcript parsing, cost math, the comment body, the
per-session ledger, and the idempotent upsert.

## How it works

- **Data source:** each session's transcript at
  `~/.claude/projects/<project>/<session_id>.jsonl`. Every assistant turn carries
  a `message.usage` block (`input_tokens`, `output_tokens`,
  `cache_creation_input_tokens`, `cache_read_input_tokens`).
- **Timing:** the **Stop** hook updates the comment after every response (live
  running total); the **SessionEnd** hook writes the final total and marks it
  `final`.
- **Idempotent:** the full total is recomputed from the transcript each run and
  written into one comment (tracked in a per-session ledger under
  `~/.claude/token-usage/`), so repeated runs never double-count. Switching the
  target for a session resets the tracked comment.
- **Non-blocking:** any failure logs to stderr and exits 0 — a hook problem can
  never stall Claude.

> Hooks are plain shell commands and cannot call MCP tools, so this talks to each
> service's HTTP API directly with a token from the environment.

## Setup

Set `TOKEN_TRACK_TARGET` and the matching token in the environment (on Claude
Code on the web, in the environment's variables so every session inherits them).

### Linear (default)

1. Create a Linear personal API key (Linear → Settings → Security & access →
   Personal API keys): `export LINEAR_API_KEY="lin_api_..."`.
2. Identify the work item — `LINEAR_ISSUE_ID` (e.g. `DKA-123`), or a Linear
   identifier in the git branch. Linear's own branch names (`you/dka-123-title`)
   match automatically.

### GitHub

1. `export TOKEN_TRACK_TARGET=github` and a token with `issues:write` (or `repo`)
   scope: `export GITHUB_TOKEN="ghp_..."` (`GH_TOKEN` also works).
2. Identify the issue:
   - **owner/repo** comes from the `origin` git remote automatically (override
     with `GITHUB_REPO=owner/repo`; GitHub Enterprise hosts work via
     `GITHUB_API_URL`).
   - **number** comes from `GITHUB_ISSUE` (`42`, or `owner/repo#42`), or from the
     branch name — GitHub's "create a branch" from an issue uses `<number>-slug`.
   - PRs are issues on GitHub, so pointing `GITHUB_ISSUE` at a PR number comments
     on the PR.

The hooks themselves are already wired up in `.claude/settings.json`.

## Verify / debug

```bash
export TOKEN_TRACK_DEBUG=1
tp=~/.claude/projects/<project>/<session_id>.jsonl
printf '{"session_id":"test","transcript_path":"%s","cwd":"'"$PWD"'","hook_event_name":"Stop"}' "$tp" \
  | TOKEN_TRACK_TARGET=github python3 .claude/hooks/track_tokens.py
```

With no token or no issue id it writes only the local ledger
(`~/.claude/token-usage/<session_id>.json`) and exits cleanly.

## Cost estimate

Costs use the `PRICING` table at the top of `track_tokens.py` (USD per 1M
tokens), with cache reads billed at ~0.1× input and cache writes at ~1.25×
input. Adjust it if you run different models or negotiated rates.
