# Token usage tracking → Linear

`track_tokens.py` runs as a Claude Code **Stop** and **SessionEnd** hook
(registered in `.claude/settings.json`). It sums the session's token usage from
the transcript and upserts a single comment on the matching Linear work item
with a per-model breakdown and a rough cost estimate.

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
  `~/.claude/token-usage/`), so repeated runs never double-count.
- **Non-blocking:** any failure logs to stderr and exits 0 — a hook problem can
  never stall Claude.

> Hooks are plain shell commands and cannot call the Linear MCP tools, so this
> talks to Linear's GraphQL API directly with a personal API key.

## Setup

1. **Create a Linear API key** (Linear → Settings → Security & access → Personal
   API keys) and expose it to Claude Code sessions:

   ```bash
   export LINEAR_API_KEY="lin_api_..."
   ```

   On Claude Code on the web, set it in the environment's variables so every
   session inherits it.

2. **Tell the hook which work item a session belongs to** (checked in order):
   - `LINEAR_ISSUE_ID` env var (e.g. `DKA-123`), or
   - a Linear identifier in the git branch name — Linear's own branch names
     (`you/dka-123-title`) match automatically.

That's it — the hooks are already wired up in `.claude/settings.json`.

## Verify / debug

```bash
export TOKEN_TRACK_DEBUG=1
tp=~/.claude/projects/<project>/<session_id>.jsonl
printf '{"session_id":"test","transcript_path":"%s","cwd":"'"$PWD"'","hook_event_name":"Stop"}' "$tp" \
  | python3 .claude/hooks/track_tokens.py
```

With no key or no issue id it writes only the local ledger
(`~/.claude/token-usage/<session_id>.json`) and exits cleanly.

## Cost estimate

Costs use the price table at the top of `track_tokens.py` (USD per 1M tokens),
with cache reads billed at ~0.1× input and cache writes at ~1.25× input. Adjust
the `PRICING` dict if you run different models or negotiated rates.
