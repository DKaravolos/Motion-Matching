#!/usr/bin/env python3
"""Track Claude Code token usage per issue, on Linear or GitHub.

Runs as a Stop and SessionEnd hook. On each invocation it:
  1. reads the hook payload from stdin (session_id, transcript_path, cwd, ...)
  2. sums token usage across the whole session transcript, grouped by model
  3. figures out which issue this session belongs to (env var, else the git branch)
  4. upserts a single comment on that issue with running totals + rough cost

The target is chosen with TOKEN_TRACK_TARGET (default "linear"):
  linear  -> comment on a Linear work item via its GraphQL API   (LINEAR_API_KEY)
  github  -> comment on a GitHub issue/PR via the REST API        (GITHUB_TOKEN)

Everything except the "which issue?" resolution and the two API calls is shared
between targets: transcript parsing, cost math, the comment body, the per-session
ledger, and the idempotent upsert.

Design notes:
  - Hooks are plain shell commands and CANNOT call MCP tools, so this talks to
    each service's HTTP API directly with a token from the environment.
  - The total is recomputed from the full transcript every run and written into
    one comment (tracked by a per-session ledger), so re-running never double-counts.
  - It must never block Claude: every failure path logs to stderr and exits 0.

Environment:
  TOKEN_TRACK_TARGET  "linear" (default) | "github"
  TOKEN_TRACK_DEBUG   "1" to print debug info to stderr

  Linear:  LINEAR_API_KEY (required to write), LINEAR_ISSUE_ID (optional, e.g. DKA-123)
  GitHub:  GITHUB_TOKEN   (required to write), GITHUB_ISSUE (optional, e.g. 42 or owner/repo#42),
           GITHUB_REPO    (optional, owner/repo override), GITHUB_API_URL (optional, for GHE)
"""

import json
import os
import re
import subprocess
import sys
import urllib.error
import urllib.request
from datetime import datetime, timezone

# --- Pricing: USD per 1,000,000 tokens (input, output). Cache reads bill at
#     ~0.1x input; cache writes at ~1.25x input (5-minute TTL). Unknown models
#     fall back to DEFAULT_PRICE. ---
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

LEDGER_DIR = os.path.expanduser("~/.claude/token-usage")
DEBUG = os.environ.get("TOKEN_TRACK_DEBUG") == "1"


def log(*args):
    if DEBUG:
        print("[track_tokens]", *args, file=sys.stderr)


# --------------------------------------------------------------------------- #
# Shared: transcript parsing, cost, comment body
# --------------------------------------------------------------------------- #

def price_for(model):
    if not model:
        return DEFAULT_PRICE
    if model in PRICING:
        return PRICING[model]
    for key, val in PRICING.items():  # tolerate dated suffixes
        if model.startswith(key):
            return val
    return DEFAULT_PRICE


def parse_transcript(path):
    """{model: {input, output, cache_creation, cache_read}} summed over the session."""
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
    billed_in = grand["input"] + grand["cache_creation"] + grand["cache_read"]
    now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    status = "final" if reason == "SessionEnd" else "in progress"

    lines = [
        f"<!-- claude-token-usage:{session_id} -->",
        "**🪙 Claude Code token usage**",
        "",
        "| Model | Input (billed) | Output | of which cached | Est. cost |",
        "| --- | ---: | ---: | ---: | ---: |",
        *rows,
        f"| **Total** | **{billed_in:,}** | **{grand['output']:,}** | **{grand['cache_read']:,}** | **${total_cost:,.4f}** |",
        "",
        f"Total tokens: **{total_tokens:,}** · Session `{session_id[:8]}` · {status} · updated {now}",
    ]
    return "\n".join(lines)


def git_branch(cwd):
    try:
        return subprocess.check_output(
            ["git", "-C", cwd or ".", "rev-parse", "--abbrev-ref", "HEAD"],
            stderr=subprocess.DEVNULL,
            text=True,
        ).strip()
    except (subprocess.CalledProcessError, FileNotFoundError):
        return ""


# --------------------------------------------------------------------------- #
# Backends
# --------------------------------------------------------------------------- #

class LinearBackend:
    name = "linear"
    key_env = "LINEAR_API_KEY"
    API = "https://api.linear.app/graphql"

    def get_key(self):
        return os.environ.get(self.key_env, "").strip()

    def detect_ref(self, cwd, ledger):
        """LINEAR_ISSUE_ID env var, else a Linear identifier from the git branch."""
        env_id = os.environ.get("LINEAR_ISSUE_ID", "").strip()
        if env_id:
            return env_id.upper()
        branch = git_branch(cwd)
        # Linear identifiers look like TEAM-123; branches embed them lowercased,
        # e.g. k.d.karavolos/dka-123-some-title
        m = re.search(r"(?<![A-Za-z0-9])([A-Za-z]{2,10}-\d+)(?![A-Za-z0-9])", branch)
        if m:
            return m.group(1).upper()
        log("no Linear identifier in branch:", branch or "(none)")
        return None

    def _graphql(self, key, query, variables):
        data = json.dumps({"query": query, "variables": variables}).encode("utf-8")
        req = urllib.request.Request(
            self.API,
            data=data,
            headers={"Authorization": key, "Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=15) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
        if payload.get("errors"):
            raise RuntimeError(f"Linear API error: {payload['errors']}")
        return payload["data"]

    def ensure_resolved(self, key, ledger):
        """Linear's issue() query accepts the human identifier (e.g. DKA-123)."""
        if ledger.get("issue_uuid"):
            return True
        data = self._graphql(
            key,
            "query($id:String!){ issue(id:$id){ id } }",
            {"id": ledger["issue_ref"]},
        )
        issue = data.get("issue")
        if not issue:
            return False
        ledger["issue_uuid"] = issue["id"]
        return True

    def update_comment(self, key, ledger, comment_id, body):
        data = self._graphql(
            key,
            "mutation($id:String!,$body:String!){ commentUpdate(id:$id, input:{body:$body}){ success } }",
            {"id": comment_id, "body": body},
        )
        return bool(data.get("commentUpdate", {}).get("success"))

    def create_comment(self, key, ledger, body):
        data = self._graphql(
            key,
            "mutation($issueId:String!,$body:String!){ commentCreate(input:{issueId:$issueId, body:$body}){ comment{ id } } }",
            {"issueId": ledger["issue_uuid"], "body": body},
        )
        return data["commentCreate"]["comment"]["id"]


class GitHubBackend:
    name = "github"
    key_env = "GITHUB_TOKEN"

    def get_key(self):
        return (
            os.environ.get(self.key_env, "").strip()
            or os.environ.get("GH_TOKEN", "").strip()
        )

    def _api_base(self):
        return os.environ.get("GITHUB_API_URL", "https://api.github.com").rstrip("/")

    def _repo_from_git(self, cwd):
        try:
            url = subprocess.check_output(
                ["git", "-C", cwd or ".", "remote", "get-url", "origin"],
                stderr=subprocess.DEVNULL,
                text=True,
            ).strip()
        except (subprocess.CalledProcessError, FileNotFoundError):
            return None, None
        # Take the final owner/repo path segments — works for github.com
        # (git@github.com:owner/repo.git, https://github.com/owner/repo) and for
        # GitHub Enterprise hosts, which GITHUB_API_URL exists to support.
        m = re.search(r"[:/]([^/:]+)/([^/:]+?)(?:\.git)?/?$", url)
        if m:
            return m.group(1), m.group(2)
        log("could not parse owner/repo from remote:", url)
        return None, None

    def detect_ref(self, cwd, ledger):
        """owner/repo from the git remote (or GITHUB_REPO); issue number from
        GITHUB_ISSUE or the git branch (GitHub names issue branches <number>-slug)."""
        owner = repo = number = None

        issue_env = os.environ.get("GITHUB_ISSUE", "").strip()
        repo_env = os.environ.get("GITHUB_REPO", "").strip()

        if repo_env and "/" in repo_env:
            owner, repo = repo_env.split("/", 1)

        if issue_env:
            m = re.match(r"(?:([^/#\s]+)/([^/#\s]+)#)?(\d+)$", issue_env)
            if m:
                if m.group(1):
                    owner, repo = m.group(1), m.group(2)
                number = m.group(3)
            else:
                log("GITHUB_ISSUE not understood:", issue_env)

        if owner is None or repo is None:
            o, r = self._repo_from_git(cwd)
            owner = owner or o
            repo = repo or r

        if number is None:
            branch = git_branch(cwd)
            m = re.search(r"(?:^|/)(\d+)-", branch)
            if m:
                number = m.group(1)
            else:
                log("no issue number in branch:", branch or "(none)")

        if not (owner and repo and number):
            return None

        ledger["owner"], ledger["repo"], ledger["number"] = owner, repo, number
        return f"{owner}/{repo}#{number}"

    def ensure_resolved(self, key, ledger):
        # Nothing to look up — owner/repo/number fully address the issue.
        return all(ledger.get(k) for k in ("owner", "repo", "number"))

    def _request(self, key, method, url, body=None):
        data = json.dumps(body).encode("utf-8") if body is not None else None
        req = urllib.request.Request(
            url,
            data=data,
            method=method,
            headers={
                "Authorization": f"Bearer {key}",
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
                "User-Agent": "claude-code-token-tracker",
                "Content-Type": "application/json",
            },
        )
        with urllib.request.urlopen(req, timeout=15) as resp:
            raw = resp.read().decode("utf-8")
        return json.loads(raw) if raw else {}

    def update_comment(self, key, ledger, comment_id, body):
        url = f"{self._api_base()}/repos/{ledger['owner']}/{ledger['repo']}/issues/comments/{comment_id}"
        try:
            self._request(key, "PATCH", url, {"body": body})
            return True
        except urllib.error.HTTPError as e:
            if e.code == 404:  # comment deleted; caller will re-create
                return False
            raise

    def create_comment(self, key, ledger, body):
        url = f"{self._api_base()}/repos/{ledger['owner']}/{ledger['repo']}/issues/{ledger['number']}/comments"
        data = self._request(key, "POST", url, {"body": body})
        return data.get("id")


def make_backend(target):
    if target == "github":
        return GitHubBackend()
    if target not in ("linear", ""):
        log("unknown TOKEN_TRACK_TARGET:", target, "- defaulting to linear")
    return LinearBackend()


def upsert_comment(backend, key, ledger, body):
    """Update the tracked comment if we have one, else create it."""
    comment_id = ledger.get("comment_id")
    if comment_id:
        try:
            if backend.update_comment(key, ledger, comment_id, body):
                return comment_id
            log("tracked comment missing; creating a new one")
        except Exception as e:
            log("update failed, creating new:", e)
    return backend.create_comment(key, ledger, body)


# --------------------------------------------------------------------------- #
# Main
# --------------------------------------------------------------------------- #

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

    target = os.environ.get("TOKEN_TRACK_TARGET", "linear").strip().lower()
    backend = make_backend(target)

    # Keep a local ledger regardless of whether we can reach the service.
    os.makedirs(LEDGER_DIR, exist_ok=True)
    ledger_path = os.path.join(LEDGER_DIR, f"{session_id}.json")
    try:
        with open(ledger_path, "r", encoding="utf-8") as fh:
            ledger = json.load(fh)
    except (FileNotFoundError, json.JSONDecodeError):
        ledger = {}

    # A ledger is target-specific; reset resolution if the target changed.
    if ledger.get("target") != backend.name:
        for k in ("issue_uuid", "comment_id", "owner", "repo", "number"):
            ledger.pop(k, None)

    ref = backend.detect_ref(cwd, ledger)
    ledger.update(
        {
            "session_id": session_id,
            "target": backend.name,
            "issue_ref": ref,
            "totals": totals,
            "reason": reason,
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }
    )

    key = backend.get_key()
    if ref and key:
        try:
            if backend.ensure_resolved(key, ledger):
                body = build_comment_body(session_id, totals, reason)
                ledger["comment_id"] = upsert_comment(backend, key, ledger, body)
                log(f"upserted {backend.name} comment on {ref}")
            else:
                log(f"could not resolve {backend.name} issue:", ref)
        except Exception as e:
            log(f"{backend.name} update failed:", e)
    else:
        if not ref:
            hint = (
                "set LINEAR_ISSUE_ID or use a Linear branch name"
                if backend.name == "linear"
                else "set GITHUB_ISSUE or use a <number>-slug branch on a GitHub remote"
            )
            log(f"no {backend.name} issue id ({hint})")
        if not key:
            log(f"{backend.key_env} not set; wrote local ledger only")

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
