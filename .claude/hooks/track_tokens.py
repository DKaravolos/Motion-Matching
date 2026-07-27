#!/usr/bin/env python3
"""Track Claude Code token usage per Linear work item.

Runs as a Stop and SessionEnd hook. On each invocation it:
  1. reads the hook payload from stdin (session_id, transcript_path, cwd, ...)
  2. sums token usage across the whole session transcript, grouped by model
  3. figures out which Linear issue this session belongs to
     (LINEAR_ISSUE_ID env var, else a Linear identifier parsed from the git branch)
  4. upserts a single comment on that issue with the running totals + rough cost

Design notes:
  - Hooks are plain shell commands and CANNOT call the Linear MCP tools, so this
    talks to Linear's GraphQL API directly with a personal API key (LINEAR_API_KEY).
  - The total is recomputed from the full transcript every run and written into one
    comment (tracked by a per-session ledger file), so re-running is idempotent and
    never double-counts.
  - It must never block Claude: every failure path logs to stderr and exits 0.

Environment:
  LINEAR_API_KEY   (required to write to Linear) - a Linear personal API key
  LINEAR_ISSUE_ID  (optional) - e.g. "DKA-123"; overrides branch detection
  TOKEN_TRACK_DEBUG (optional) - set to "1" to print debug info to stderr
"""

import json
import os
import re
import subprocess
import sys
import urllib.error
import urllib.request
from datetime import datetime, timezone

# --- Pricing: USD per 1,000,000 tokens (input, output). Keep in sync with the
#     models you actually run. Cache reads bill at ~0.1x input; cache writes at
#     ~1.25x input (5-minute TTL). Unknown models fall back to DEFAULT_PRICE. ---
PRICING = {
    "claude-opus-4-8": (5.0, 25.0),
    "claude-opus-4-7": (5.0, 25.0),
    "claude-opus-5": (5.0, 25.0),
    "claude-sonnet-5": (3.0, 15.0),
    "claude-sonnet-4-6": (3.0, 15.0),
    "claude-haiku-4-5": (1.0, 5.0),
    "claude-fable-5": (10.0, 50.0),
}
DEFAULT_PRICE = (5.0, 25.0)
CACHE_READ_MULT = 0.1
CACHE_WRITE_MULT = 1.25

LINEAR_API = "https://api.linear.app/graphql"
LEDGER_DIR = os.path.expanduser("~/.claude/token-usage")

DEBUG = os.environ.get("TOKEN_TRACK_DEBUG") == "1"


def log(*args):
    if DEBUG:
        print("[track_tokens]", *args, file=sys.stderr)


def price_for(model):
    if not model:
        return DEFAULT_PRICE
    if model in PRICING:
        return PRICING[model]
    # tolerate dated suffixes like claude-haiku-4-5-20251001
    for key, val in PRICING.items():
        if model.startswith(key):
            return val
    return DEFAULT_PRICE


def parse_transcript(path):
    """Return {model: {input, output, cache_creation, cache_read}} summed over the session."""
    totals = {}
    try:
        with open(path, "r", encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except json.JSONDecodeError:
                    continue
                msg = rec.get("message")
                if not isinstance(msg, dict):
                    continue
                usage = msg.get("usage")
                if not isinstance(usage, dict):
                    continue
                model = msg.get("model") or "unknown"
                acc = totals.setdefault(
                    model,
                    {"input": 0, "output": 0, "cache_creation": 0, "cache_read": 0},
                )
                acc["input"] += usage.get("input_tokens", 0) or 0
                acc["output"] += usage.get("output_tokens", 0) or 0
                acc["cache_creation"] += usage.get("cache_creation_input_tokens", 0) or 0
                acc["cache_read"] += usage.get("cache_read_input_tokens", 0) or 0
    except FileNotFoundError:
        log("transcript not found:", path)
    return totals


def cost_for(model, acc):
    in_rate, out_rate = price_for(model)
    return (
        acc["input"] * in_rate
        + acc["cache_creation"] * in_rate * CACHE_WRITE_MULT
        + acc["cache_read"] * in_rate * CACHE_READ_MULT
        + acc["output"] * out_rate
    ) / 1_000_000.0


def detect_issue_id(cwd):
    """LINEAR_ISSUE_ID env var, else a Linear identifier parsed from the git branch."""
    env_id = os.environ.get("LINEAR_ISSUE_ID", "").strip()
    if env_id:
        return env_id.upper()
    try:
        branch = subprocess.check_output(
            ["git", "-C", cwd or ".", "rev-parse", "--abbrev-ref", "HEAD"],
            stderr=subprocess.DEVNULL,
            text=True,
        ).strip()
    except (subprocess.CalledProcessError, FileNotFoundError):
        return None
    # Linear identifiers look like TEAM-123; branches embed them lowercased,
    # e.g. k.d.karavolos/dka-123-some-title
    m = re.search(r"(?<![A-Za-z0-9])([A-Za-z]{2,10}-\d+)(?![A-Za-z0-9])", branch)
    if m:
        return m.group(1).upper()
    log("no Linear identifier in branch:", branch)
    return None


def linear_request(api_key, query, variables):
    body = json.dumps({"query": query, "variables": variables}).encode("utf-8")
    req = urllib.request.Request(
        LINEAR_API,
        data=body,
        headers={"Authorization": api_key, "Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=15) as resp:
        payload = json.loads(resp.read().decode("utf-8"))
    if payload.get("errors"):
        raise RuntimeError(f"Linear API error: {payload['errors']}")
    return payload["data"]


def resolve_issue_uuid(api_key, identifier):
    """Linear's issue() query accepts the human identifier (e.g. DKA-123)."""
    data = linear_request(
        api_key,
        "query($id:String!){ issue(id:$id){ id identifier } }",
        {"id": identifier},
    )
    issue = data.get("issue")
    return issue["id"] if issue else None


def build_comment_body(session_id, totals, reason):
    grand = {"input": 0, "output": 0, "cache_creation": 0, "cache_read": 0}
    total_cost = 0.0
    rows = []
    for model in sorted(totals):
        acc = totals[model]
        for k in grand:
            grand[k] += acc[k]
        c = cost_for(model, acc)
        total_cost += c
        billed_in = acc["input"] + acc["cache_creation"] + acc["cache_read"]
        rows.append(
            f"| `{model}` | {billed_in:,} | {acc['output']:,} | {acc['cache_read']:,} | ${c:,.4f} |"
        )

    total_tokens = grand["input"] + grand["output"] + grand["cache_creation"] + grand["cache_read"]
    now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    status = "final" if reason == "SessionEnd" else "in progress"

    lines = [
        f"<!-- claude-token-usage:{session_id} -->",
        "**🪙 Claude Code token usage**",
        "",
        f"| Model | Input (billed) | Output | of which cached | Est. cost |",
        f"| --- | ---: | ---: | ---: | ---: |",
        *rows,
        f"| **Total** | **{grand['input'] + grand['cache_creation'] + grand['cache_read']:,}** | **{grand['output']:,}** | **{grand['cache_read']:,}** | **${total_cost:,.4f}** |",
        "",
        f"Total tokens: **{total_tokens:,}** · Session `{session_id[:8]}` · {status} · updated {now}",
    ]
    return "\n".join(lines)


def upsert_comment(api_key, issue_uuid, ledger, session_id, totals, reason):
    body = build_comment_body(session_id, totals, reason)
    comment_id = ledger.get("comment_id")
    if comment_id:
        try:
            linear_request(
                api_key,
                "mutation($id:String!,$body:String!){ commentUpdate(id:$id, input:{body:$body}){ success } }",
                {"id": comment_id, "body": body},
            )
            return comment_id
        except Exception as e:  # comment may have been deleted; fall through to create
            log("commentUpdate failed, creating new:", e)
    data = linear_request(
        api_key,
        "mutation($issueId:String!,$body:String!){ commentCreate(input:{issueId:$issueId, body:$body}){ comment{ id } } }",
        {"issueId": issue_uuid, "body": body},
    )
    return data["commentCreate"]["comment"]["id"]


def main():
    try:
        raw = sys.stdin.read()
        hook = json.loads(raw) if raw.strip() else {}
    except json.JSONDecodeError:
        hook = {}

    session_id = hook.get("session_id", "unknown")
    transcript_path = hook.get("transcript_path", "")
    cwd = hook.get("cwd") or os.environ.get("CLAUDE_PROJECT_DIR") or os.getcwd()
    reason = hook.get("hook_event_name", "Stop")

    if not transcript_path:
        log("no transcript_path in payload; nothing to do")
        return

    totals = parse_transcript(transcript_path)
    if not totals:
        log("no usage found in transcript")
        return

    # Always keep a local ledger, even if we can't reach Linear.
    os.makedirs(LEDGER_DIR, exist_ok=True)
    ledger_path = os.path.join(LEDGER_DIR, f"{session_id}.json")
    try:
        with open(ledger_path, "r", encoding="utf-8") as fh:
            ledger = json.load(fh)
    except (FileNotFoundError, json.JSONDecodeError):
        ledger = {}

    issue_id = detect_issue_id(cwd)
    ledger.update(
        {
            "session_id": session_id,
            "issue_id": issue_id,
            "totals": totals,
            "reason": reason,
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }
    )

    api_key = os.environ.get("LINEAR_API_KEY", "").strip()
    if issue_id and api_key:
        try:
            uuid = ledger.get("issue_uuid")
            if not uuid:
                uuid = resolve_issue_uuid(api_key, issue_id)
                ledger["issue_uuid"] = uuid
            if uuid:
                ledger["comment_id"] = upsert_comment(
                    api_key, uuid, ledger, session_id, totals, reason
                )
                log("upserted comment on", issue_id)
            else:
                log("could not resolve Linear issue:", issue_id)
        except Exception as e:
            log("Linear update failed:", e)
    else:
        if not issue_id:
            log("no Linear issue id (set LINEAR_ISSUE_ID or use a Linear branch name)")
        if not api_key:
            log("LINEAR_API_KEY not set; wrote local ledger only")

    try:
        with open(ledger_path, "w", encoding="utf-8") as fh:
            json.dump(ledger, fh, indent=2)
    except OSError as e:
        log("could not write ledger:", e)


if __name__ == "__main__":
    try:
        main()
    except Exception as e:  # never block Claude on a hook error
        log("unexpected error:", e)
    sys.exit(0)
