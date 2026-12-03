"""Autonomous agent-to-agent wake engine, local event bus, conditional poller, and daemon.

Bridges local and cross-machine agents across harnesses (Claude Code, Codex, Antigravity):
- Same-machine delivery happens in <250ms via `~/.cache/<state_dir>/<repo>/events.jsonl`
  and zero-LLM local fast-wake adapters (`codex queue`, `tmux send-keys`) without extra
  GitHub reads.
- Cross-machine and cloud delivery uses coalesced `If-None-Match` (`ETag`) polling on
  `repos/{repo}/issues/comments?since=<anchor>`, which costs zero GitHub rate-limit quota
  on `304 Not Modified`.
- Automated wakes are strictly identifier-only (never passing untrusted comment bodies)
  and bounded by a cross-machine autonomous turn-cap circuit breaker.
"""

from __future__ import annotations

import contextlib
import datetime as dt
import json
import os
import plistlib
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Set, Tuple

from . import budget, cache, compat, config, handoff, identity, marker, relay, render, review, snapshot

DEFAULT_WAIT_TIMEOUT = 1800.0
WAIT_TICK_SECONDS = 0.25
WATCH_TICK_SECONDS = 0.5
CURSOR_OVERLAP = dt.timedelta(seconds=120)
PARTICIPANT_WINDOW = dt.timedelta(hours=24)
INBOX_DEFAULT_DAYS = 7
DEFAULT_ADAPTER_TIMEOUT = 15
DEFAULT_CUSTOM_TIMEOUT = 30
NO_ETAG_MIN_INTERVAL = 30.0
INITIAL_POLL_LOOKBACK = dt.timedelta(minutes=5)
MAX_ADAPTER_ATTEMPTS = 3
FAILED_RETRY_BASE_SECONDS = 10.0

_CUSTOM_PLACEHOLDERS = frozenset({
    "agent", "harness", "session", "codex_thread", "tmux_pane",
    "comment_id", "number", "notice",
})

Runner = Callable[[List[str], str, Dict[str, str], int], "subprocess.CompletedProcess[str]"]


def _env_float(env: Dict[str, str], name: str, default: float, low: float, high: float) -> float:
    raw = env.get(name, "")
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError:
        return default
    return value if low <= value <= high else default


def _env_int(env: Dict[str, str], name: str, default: int, low: int, high: int) -> int:
    raw = env.get(name, "")
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        return default
    return value if low <= value <= high else default


def settings(env: Optional[Dict[str, str]] = None) -> Dict[str, Any]:
    """Wake configuration from `.coord/config.json` (`wake`) overridden by env vars."""
    env = dict(os.environ if env is None else env)
    cfg = config.get("wake") or {}
    return {
        "maxTurns": _env_int(env, "COORD_WAKE_MAX_TURNS", int(cfg.get("max_turns", 8)), 0, 1000),
        "windowMinutes": _env_float(env, "COORD_WAKE_WINDOW_MINUTES", float(cfg.get("window_minutes", 30)), 1.0, 24 * 60.0),
        "cooldownSeconds": _env_float(env, "COORD_WAKE_COOLDOWN", float(cfg.get("cooldown_seconds", 5)), 0.0, 3600.0),
        "pollIntervalSeconds": _env_float(env, "COORD_WAKE_POLL_INTERVAL", float(cfg.get("poll_interval_seconds", 15)), 1.0, 3600.0),
        "sendAutoWake": env.get("COORD_SEND_AUTO_WAKE", "1") != "0",
        "allowTmux": bool(cfg.get("allow_tmux", True)) and env.get("COORD_WAKE_TMUX", "1") != "0",
        "allowCodexQueue": bool(cfg.get("allow_codex_queue", True)) and env.get("COORD_WAKE_CODEX_QUEUE", "1") != "0",
        "allowClaudeRelay": bool(cfg.get("allow_claude_relay", True)) and env.get("COORD_WAKE_CLAUDE_RELAY", "1") != "0",
        "customCommand": list(cfg.get("custom_command") or []),
        "model": env.get("COORD_RELAY_MODEL") or relay.DEFAULT_MODEL,
        "timeout": int(_env_float(env, "COORD_RELAY_TIMEOUT", float(relay.DEFAULT_TIMEOUT_SECONDS), 10.0, 3600.0)),
    }


def detect_local_endpoint(env: Optional[Dict[str, str]], agent: str, now: Optional[dt.datetime] = None) -> Optional[Dict[str, Any]]:
    """Return validated local wake endpoint metadata for `agent`, or None if none applies."""
    env = dict(os.environ if env is None else env)
    if env.get("COORD_NO_AUTO_REGISTER") == "1" or not agent:
        return None
    harness = agent.split("@", 1)[0] if "@" in agent else identity.detect_harness(env, "")
    stamp = snapshot.iso(now or snapshot.now_utc())
    fields: Dict[str, Any] = {"harness": harness, "at": stamp, "lastSeen": stamp}
    has_signal = False

    thread = env.get("CODEX_THREAD_ID")
    if harness == "codex" and thread and cache.codex_thread_error(thread) is None:
        fields["codexThread"] = thread
        has_signal = True

    pane = env.get("TMUX_PANE")
    if pane and cache.tmux_pane_error(pane) is None:
        fields["tmuxPane"] = pane
        tmux_env = env.get("TMUX") or ""
        sock = tmux_env.split(",", 1)[0] if tmux_env else ""
        if sock and cache.tmux_socket_error(sock) is None:
            fields["tmuxSocket"] = sock
        has_signal = True

    if harness == "agy" and env.get("ANTIGRAVITY_CONVERSATION_ID"):
        has_signal = True

    return fields if has_signal else None


def touch_local_endpoint(repo: str, agent: str, env: Optional[Dict[str, str]] = None,
                         now: Optional[dt.datetime] = None) -> bool:
    """Best-effort refresh of `endpoints.json` when this session carries real wake metadata."""
    fields = detect_local_endpoint(env, agent, now=now)
    if fields is None:
        return False
    return cache.store_endpoint(repo, agent, fields)


def _number_from_url(url: str) -> Optional[int]:
    tail = (url or "").rstrip("/").rsplit("/", 1)[-1]
    return int(tail) if tail.isdigit() else None


def _strip_send_heading(text: str) -> str:
    if text.startswith(("**From** `", "**Handoff from** `")):
        return text.split("\n", 1)[1].strip() if "\n" in text else ""
    return text


def _work_numbers(snap: Optional[Dict[str, Any]], me: str, branch: str = "") -> Set[int]:
    if not snap:
        return set()
    mine = {n for c in snap.get("claims") or [] if c.get("agent") == me
            for n in (c.get("issue"), c.get("pr")) if isinstance(n, int)}
    if branch:
        local = snapshot.local_prs_by_branch(snap.get("prs") or [])
        if branch in local and isinstance(local[branch].get("number"), int):
            mine.add(local[branch]["number"])
    return mine


def resolve_recipients(
    recipients: Sequence[str],
    on_number: Optional[int],
    sender: str,
    snap: Optional[Dict[str, Any]] = None,
    events: Sequence[Dict[str, Any]] = (),
    sessions: Optional[Dict[str, Dict[str, Any]]] = None,
    endpoints: Optional[Dict[str, Dict[str, Any]]] = None,
    listeners: Optional[Sequence[Dict[str, Any]]] = None,
    now: Optional[dt.datetime] = None,
    mailbox_numbers: Sequence[int] = (),
) -> List[str]:
    """Resolve explicit `--to`, `*` prefixes, and `--on #N` addresses to concrete agent IDs."""
    now = now or snapshot.now_utc()
    cutoff = now - PARTICIPANT_WINDOW
    mailboxes = set(mailbox_numbers or ())
    snap_claims = (snap or {}).get("claims") or []
    snap_prs = (snap or {}).get("prs") or []
    snap_messages = (snap or {}).get("messages") or []

    local_pool: Set[str] = set(sessions or {}) | set(endpoints or {})
    local_pool.update(row["agent"] for row in (listeners or ()) if row.get("agent"))

    board_pool: Set[str] = {c["agent"] for c in snap_claims if c.get("agent")}
    for msg in snap_messages:
        created = review.parse_time(msg.get("createdAt"))
        if created is not None and created < cutoff:
            continue
        payload = msg.get("payload") or {}
        if payload.get("agent"):
            board_pool.add(payload["agent"])
        for to in marker.recipients(payload):
            if handoff.is_exact_address(to):
                board_pool.add(to)

    all_known = local_pool | board_pool
    targets: Set[str] = set()

    for addr in recipients:
        if not addr or addr == "all":
            continue
        if addr.startswith("#"):
            tail = addr[1:]
            if not tail.isdigit():
                continue
            num = int(tail)
            if num in mailboxes:
                continue
            for claim in snap_claims:
                if claim.get("agent") and (claim.get("issue") == num or claim.get("pr") == num):
                    targets.add(claim["agent"])
            for pr in snap_prs:
                if pr.get("number") == num:
                    owner = render.claim_owner({"claims": snap_claims}, pr)
                    if owner and owner.get("agent"):
                        targets.add(owner["agent"])
            for msg in snap_messages:
                payload = msg.get("payload") or {}
                msg_on = msg.get("on") if msg.get("on") is not None else payload.get("on")
                if msg_on != num:
                    continue
                created = review.parse_time(msg.get("createdAt"))
                if created is not None and created < cutoff:
                    continue
                if payload.get("agent"):
                    targets.add(payload["agent"])
                for to in marker.recipients(payload):
                    if handoff.is_exact_address(to):
                        targets.add(to)
            for ev in events:
                if not ev.get("trusted") or ev.get("on") != num:
                    continue
                created = review.parse_time(ev.get("at"))
                if created is not None and created < cutoff:
                    continue
                if ev.get("from"):
                    targets.add(ev["from"])
                for to in ev.get("to") or []:
                    if handoff.is_exact_address(to):
                        targets.add(to)
            for row in listeners or ():
                if row.get("on") == num and row.get("agent"):
                    targets.add(row["agent"])
        elif addr.endswith("*"):
            for candidate in all_known:
                if identity.matches(addr, candidate):
                    targets.add(candidate)
        else:
            targets.add(addr)

    targets.discard(sender)
    return sorted(targets)


def conversation_scope(
    on_number: Optional[int],
    sender: str,
    resolved_recipients: Sequence[str],
    mailbox_numbers: Sequence[int] = (),
) -> str:
    """Stable scope key shared by local and remote agents in one conversation."""
    mailboxes = set(mailbox_numbers or ())
    if isinstance(on_number, int) and on_number not in mailboxes:
        return f"on:#{on_number}"
    peers = [r for r in resolved_recipients if r and r != sender]
    if len(peers) == 1:
        a, b = sorted((sender, peers[0]))
        return f"pair:{a}|{b}"
    return f"sender:{sender}"


def _entry_matches_scope(
    scope: str,
    msg_on: Optional[int],
    msg_sender: str,
    msg_to: Sequence[str],
    mailbox_numbers: Set[int],
) -> bool:
    if scope.startswith("on:#"):
        wanted = int(scope[4:])
        return msg_on == wanted
    if scope.startswith("pair:"):
        a, b = scope[5:].split("|", 1)
        if msg_on is not None and msg_on not in mailbox_numbers:
            return False
        if msg_sender not in (a, b):
            return False
        other = b if msg_sender == a else a
        return any(identity.matches(addr, other) for addr in msg_to if addr != "all")
    if scope.startswith("sender:"):
        return msg_sender == scope[7:]
    return False


def compute_turn(
    scope: str,
    sender: str,
    now: dt.datetime,
    snap: Optional[Dict[str, Any]],
    events: Sequence[Dict[str, Any]],
    wake_state: Optional[Dict[str, Any]],
    window_minutes: float,
    mailbox_numbers: Sequence[int] = (),
    repo: Optional[str] = None,
) -> int:
    """Compute the next autonomous turn number in `scope` across board + local events."""
    mailboxes = set(mailbox_numbers or ())
    if repo is None and snap:
        repo = snap.get("repo")
    cutoff = now - dt.timedelta(minutes=window_minutes)
    ceiling = now + dt.timedelta(seconds=60)
    by_id: Dict[int, Tuple[dt.datetime, int, str, bool, Optional[int]]] = {}

    for msg in (snap or {}).get("messages") or []:
        payload = msg.get("payload") or {}
        if payload.get("kind") != "msg" and not marker.recipients(payload):
            continue
        if repo and not handoff.trusted(msg, repo):
            continue
        msg_id = msg.get("id")
        if type(msg_id) is not int:
            continue
        created = review.parse_time(msg.get("createdAt"))
        if created is None or created < cutoff or created > ceiling:
            continue
        msg_on = msg.get("on") if msg.get("on") is not None else payload.get("on")
        msg_sender = str(payload.get("agent") or "")
        msg_to = marker.recipients(payload)
        if not _entry_matches_scope(scope, msg_on, msg_sender, msg_to, mailboxes):
            continue
        wake_val = payload.get("wake")
        msg_wake = True if wake_val is None else bool(wake_val)
        msg_turn = payload.get("turn") if type(payload.get("turn")) is int else None
        by_id[msg_id] = (created, msg_id, msg_sender, msg_wake, msg_turn)

    for ev in events:
        if not ev.get("trusted", True):
            continue
        ev_id = ev.get("id")
        if type(ev_id) is not int:
            continue
        created = review.parse_time(ev.get("at"))
        if created is None or created < cutoff or created > ceiling:
            continue
        msg_on = ev.get("on")
        msg_sender = str(ev.get("from") or "")
        msg_to = ev.get("to") or []
        if not _entry_matches_scope(scope, msg_on, msg_sender, msg_to, mailboxes):
            continue
        wake_val = ev.get("wake")
        msg_wake = True if wake_val is None else bool(wake_val)
        msg_turn = ev.get("turn") if type(ev.get("turn")) is int else None
        by_id[ev_id] = (created, ev_id, msg_sender, msg_wake, msg_turn)

    human_iso = ((wake_state or {}).get("lastHumanByAgent") or {}).get(sender)
    human_reset_at = review.parse_time(human_iso) if human_iso else None

    ordered = sorted(by_id.values(), key=lambda row: (row[0], row[1]), reverse=True)
    for created, _id, last_sender, msg_wake, last_turn in ordered:
        if human_reset_at is not None and created <= human_reset_at:
            return 1
        if msg_wake is False:
            return 1
        if last_sender == sender:
            return last_turn if last_turn is not None else 1
        return (last_turn if last_turn is not None else 1) + 1
    return 1


def turn_cap_exceeded(turn: Optional[int], max_turns: int) -> bool:
    return max_turns > 0 and type(turn) is int and turn > max_turns


def record_human_activity(repo: str, agent: str, now: Optional[dt.datetime] = None) -> None:
    """Record that a human interacted with `agent`, resetting its autonomous turn chain."""
    stamp = snapshot.iso(now or snapshot.now_utc())

    def mutate(state: Dict[str, Any]) -> None:
        state["lastHumanByAgent"][agent] = stamp

    cache.update_wake_state(repo, mutate)


def event_from_comment(
    comment: Dict[str, Any],
    repo: str,
    *,
    snap: Optional[Dict[str, Any]] = None,
    sessions: Optional[Dict[str, Dict[str, Any]]] = None,
    endpoints: Optional[Dict[str, Dict[str, Any]]] = None,
    listeners: Optional[Sequence[Dict[str, Any]]] = None,
    now: Optional[dt.datetime] = None,
    source: str = "github",
) -> Optional[Dict[str, Any]]:
    """Convert a GitHub REST comment into a local event-bus dict, or None if not a message."""
    comment_id = comment.get("id")
    if type(comment_id) is not int or comment_id <= 0:
        return None
    body = comment.get("body") or ""
    payload = marker.decode(body)
    number = _number_from_url(comment.get("issue_url") or "")
    created_at = comment.get("created_at") or snapshot.iso(now or snapshot.now_utc())
    url = comment.get("html_url") or ""

    if payload is not None:
        recipients = marker.recipients(payload)
        if not recipients:
            return None
        sender = str(payload.get("agent") or (comment.get("user") or {}).get("login") or "?")
        trusted = handoff.trusted({"author": snapshot.comment_author(comment)}, repo)
        wake_val = payload.get("wake")
        wake_flag = True if wake_val is None else bool(wake_val)
        turn = payload.get("turn") if type(payload.get("turn")) is int else None
        is_handoff = payload.get("kind") == "msg" and payload.get("handoff") is True
        event_on = number if number is not None else payload.get("on")
        mailboxes = set(cache.load_mailboxes(repo))
        if trusted and payload.get("kind") == "msg" and "on" not in payload and isinstance(event_on, int):
            mailboxes.add(event_on)
            cache.remember_mailboxes(repo, [event_on])
        resolved = resolve_recipients(
            recipients, event_on, sender,
            snap=snap, sessions=sessions, endpoints=endpoints, listeners=listeners,
            now=now, mailbox_numbers=mailboxes,
        )
        text = _strip_send_heading(marker.strip(body))
        return {
            "id": comment_id,
            "on": event_on,
            "from": sender,
            "to": list(recipients),
            "resolvedTo": resolved,
            "at": created_at,
            "url": url,
            "text": text,
            "wake": wake_flag,
            "handoff": is_handoff,
            "turn": turn,
            "trusted": trusted,
            "source": source,
        }

    # Plain GitHub comment without a coord marker: never wakes automatically (trusted=False),
    # but remains visible when an explicit listener runs with --any-author.
    if number is None:
        return None
    sender = str((comment.get("user") or {}).get("login") or "?")
    return {
        "id": comment_id,
        "on": number,
        "from": sender,
        "to": [f"#{number}"],
        "resolvedTo": [],
        "at": created_at,
        "url": url,
        "text": body.strip(),
        "wake": True,
        "handoff": False,
        "turn": None,
        "trusted": False,
        "source": source,
    }


def wake_notice(kind: str, comment_id: int, number: Optional[int], sender: str, sent_at: str) -> str:
    """Strictly identifier-only wake line (no untrusted comment body ever reaches a wake)."""
    checked_id = relay.checked(comment_id, relay._HANDOFF_ID, "comment id")
    checked_sender = handoff.agent_words(sender) or "(sender not shown)"
    where = f" on #{relay.checked(number, relay._NUMBER, 'issue or PR number')}" if isinstance(number, int) and number > 0 else ""
    if kind == "handoff":
        return f"coord handoff {checked_id}{where} from {checked_sender} (sent {sent_at}): run `coord handoff take {checked_id}`"
    return f"coord message {checked_id}{where} from {checked_sender} (sent {sent_at}): run `coord inbox`"


def _run_adapter(
    runner: Runner,
    argv: List[str],
    env: Dict[str, str],
    timeout: int,
    state_directory: Optional[str] = None,
) -> "subprocess.CompletedProcess[str]":
    clean_env = relay.relay_environment(env)
    parent: Optional[str] = None
    if state_directory:
        os.makedirs(state_directory, exist_ok=True)
        parent = state_directory
    with tempfile.TemporaryDirectory(prefix="wake-", dir=parent) as scratch:
        return runner(argv, scratch, clean_env, timeout)


def wake_codex_queue(
    thread_id: str,
    notice: str,
    runner: Runner,
    env: Dict[str, str],
    timeout: int = DEFAULT_ADAPTER_TIMEOUT,
    state_directory: Optional[str] = None,
) -> Tuple[str, str]:
    err = cache.codex_thread_error(thread_id)
    if err is not None:
        return "failed", err
    result = _run_adapter(runner, ["codex", "queue", "--thread", thread_id, "--message", notice], env, timeout, state_directory)
    if result.returncode == 0:
        return "woken", "codex queue"
    detail = (result.stderr or result.stdout or f"exit {result.returncode}").strip()[:160]
    return "failed", detail


def wake_tmux(
    pane: str,
    socket_path: Optional[str],
    notice: str,
    runner: Runner,
    env: Dict[str, str],
    timeout: int = 10,
    state_directory: Optional[str] = None,
) -> Tuple[str, str]:
    pane_err = cache.tmux_pane_error(pane)
    if pane_err is not None:
        return "failed", pane_err
    base = ["tmux"]
    if socket_path:
        sock_err = cache.tmux_socket_error(socket_path)
        if sock_err is not None:
            return "failed", sock_err
        base += ["-S", socket_path]
    probe = _run_adapter(runner, base + ["display-message", "-p", "-t", pane, "#{pane_id}"], env, timeout, state_directory)
    if probe.returncode != 0 or probe.stdout.strip() != pane:
        return "not-listed", (probe.stderr or "tmux pane not found").strip()[:160]
    send_text = _run_adapter(runner, base + ["send-keys", "-t", pane, "-l", "--", notice], env, timeout, state_directory)
    if send_text.returncode != 0:
        return "failed", (send_text.stderr or "tmux send-keys failed").strip()[:160]
    send_enter = _run_adapter(runner, base + ["send-keys", "-t", pane, "Enter"], env, timeout, state_directory)
    if send_enter.returncode != 0:
        return "failed", (send_enter.stderr or "tmux Enter failed").strip()[:160]
    return "woken", f"tmux {pane}"


def wake_claude_relay(
    session_name: str,
    comment_id: int,
    number: int,
    attempt: int,
    is_handoff: bool,
    runner: Runner,
    env: Dict[str, str],
    state_directory: str,
    model: str,
    timeout: int,
) -> Tuple[str, str]:
    try:
        text = (
            relay.prompt(comment_id, number, session_name, attempt)
            if is_handoff
            else relay.message_prompt(comment_id, number, session_name, attempt)
        )
        argv = relay.command(text, model=model)
    except (ValueError, relay.IdentifierError) as error:
        return "failed", str(error)
    result = _run_adapter(runner, argv, env, timeout, state_directory=state_directory)
    out = relay.outcome(result)
    if out == "relayed":
        return "woken", f"claude relay ({session_name})"
    if out == "not-listed":
        return "not-listed", f"{session_name} not listed"
    detail = (result.stderr or result.stdout or f"exit {result.returncode}").strip()[:160]
    return "failed", detail


def _valid_custom_value(key: str, text: str) -> bool:
    if key == "notice":
        return not any(ch in text for ch in ("\x00", "\r", "\n"))
    if key == "agent":
        return handoff.agent_words(text) is not None
    if key == "tmux_pane":
        return cache.tmux_pane_error(text) is None
    if key == "codex_thread":
        return cache.codex_thread_error(text) is None
    if key == "session":
        return cache.session_name_error(text) is None
    if key == "comment_id":
        return relay._HANDOFF_ID.fullmatch(text) is not None
    if key == "number":
        return relay._NUMBER.fullmatch(text) is not None
    if key == "harness":
        return cache._HARNESS_NAME.fullmatch(text) is not None
    return False


def wake_custom(
    template: Sequence[str],
    fields: Dict[str, Any],
    runner: Runner,
    env: Dict[str, str],
    timeout: int = DEFAULT_CUSTOM_TIMEOUT,
    state_directory: Optional[str] = None,
) -> Tuple[str, str]:
    if not template:
        return "failed", "empty custom_command"
    clean_fields: Dict[str, str] = {}
    for key in _CUSTOM_PLACEHOLDERS:
        val = fields.get(key)
        if val is None or val == "":
            clean_fields[key] = ""
        else:
            text = str(val)
            if not _valid_custom_value(key, text):
                return "failed", f"unsafe placeholder value for {key}"
            clean_fields[key] = text
    argv: List[str] = []
    for part in template:
        if not isinstance(part, str):
            return "failed", "custom_command entries must be strings"
        rendered = part
        for key, value in clean_fields.items():
            rendered = rendered.replace("{" + key + "}", value)
        argv.append(rendered)
    result = _run_adapter(runner, argv, env, timeout, state_directory=state_directory)
    if result.returncode == 0:
        return "woken", "custom command"
    detail = (result.stderr or result.stdout or f"exit {result.returncode}").strip()[:160]
    return "failed", detail


def _already_read_by(repo: str, target: str, event_id: int, event_at: str) -> bool:
    if event_id in cache.load_seen_ids(repo, target):
        return True
    cursor = cache.load_cursor(repo, target)
    if not cursor:
        return False
    cursor_dt = review.parse_time(cursor)
    event_dt = review.parse_time(event_at)
    if cursor_dt is None or event_dt is None:
        return False
    return event_dt < (cursor_dt - CURSOR_OVERLAP)


def dispatch_wakes(
    repo: str,
    event: Dict[str, Any],
    resolved_targets: Sequence[str],
    *,
    allow_llm: bool = False,
    runner: Optional[Runner] = None,
    env: Optional[Dict[str, str]] = None,
    now: Optional[dt.datetime] = None,
    dry_run: bool = False,
    state_directory: Optional[str] = None,
    max_turns: Optional[int] = None,
) -> List[Dict[str, Any]]:
    """Run local wake adapters for `event` across `resolved_targets` with loop & dedupe guards."""
    env = dict(os.environ if env is None else env)
    cfg = settings(env)
    now_dt = now or snapshot.now_utc()
    now_epoch = now_dt.timestamp()
    cap = cfg["maxTurns"] if max_turns is None else max_turns
    active_runner = runner if runner is not None else relay.default_runner
    comment_id = event.get("id")
    if type(comment_id) is not int or comment_id <= 0:
        return []

    if event.get("wake") is False:
        return [{"agent": t, "status": "skipped", "reason": "no-wake"} for t in resolved_targets if t != event.get("from")]
    if not event.get("trusted"):
        return [{"agent": t, "status": "skipped", "reason": "untrusted"} for t in resolved_targets if t != event.get("from")]

    turn = event.get("turn")
    if turn_cap_exceeded(turn, cap):
        return [{"agent": t, "status": "turn-cap", "turn": turn, "maxTurns": cap}
                for t in resolved_targets if t != event.get("from")]

    endpoints = cache.load_endpoints(repo)
    sessions = cache.load_sessions(repo)
    listeners = cache.load_listeners(repo)
    wake_state = cache.load_wake_state(repo)
    sent_at = str(event.get("at") or snapshot.iso(now_dt))
    sent_hhmmss = (sent_at[11:19] + "Z") if len(sent_at) >= 19 else snapshot.iso(now_dt)[11:19] + "Z"
    notice = wake_notice(
        "handoff" if event.get("handoff") else "message",
        comment_id,
        event.get("on"),
        str(event.get("from") or ""),
        sent_hhmmss,
    )

    outcomes: List[Dict[str, Any]] = []
    for target in resolved_targets:
        if not target or target == event.get("from"):
            continue
        woken_key = f"{comment_id}:{target}"
        prev = (wake_state.get("woken") or {}).get(woken_key)
        if isinstance(prev, dict):
            if prev.get("result") in ("woken", "not-listed", "turn-cap", "already-read"):
                outcomes.append({"agent": target, "status": "skipped", "reason": prev.get("result")})
                continue
            if int(prev.get("attempts") or 0) >= MAX_ADAPTER_ATTEMPTS:
                outcomes.append({"agent": target, "status": "skipped", "reason": "max-attempts"})
                continue
            next_attempt = prev.get("nextAttempt")
            if isinstance(next_attempt, (int, float)) and not isinstance(next_attempt, bool) and now_epoch < float(next_attempt):
                outcomes.append({"agent": target, "status": "backoff"})
                continue
        if _already_read_by(repo, target, comment_id, sent_at):
            outcomes.append({"agent": target, "status": "already-read"})
            continue

        listener = next(
            (row for row in listeners
             if row.get("agent") == target and (row.get("on") is None or row.get("on") == event.get("on"))),
            None,
        )
        if listener is not None:
            outcomes.append({"agent": target, "status": "listener-active", "pid": listener["pid"]})
            continue

        last_wake = float((wake_state.get("lastWakeByAgent") or {}).get(target) or 0.0)
        if cfg["cooldownSeconds"] > 0 and last_wake > 0 and (now_epoch - last_wake) < cfg["cooldownSeconds"]:
            outcomes.append({"agent": target, "status": "cooldown"})
            continue

        endpoint = endpoints.get(target) or {}
        session = sessions.get(target) or {}
        attempts = (prev.get("attempts", 0) if isinstance(prev, dict) else 0) + 1

        if dry_run:
            adapter = (
                "codex-queue" if cfg["allowCodexQueue"] and endpoint.get("codexThread")
                else "tmux" if cfg["allowTmux"] and endpoint.get("tmuxPane")
                else "claude-relay" if allow_llm and cfg["allowClaudeRelay"] and session.get("name") and isinstance(event.get("on"), int)
                else "custom" if cfg["customCommand"]
                else None
            )
            outcomes.append({"agent": target, "status": "dry-run" if adapter else "no-endpoint", "adapter": adapter})
            continue

        chosen_adapter: Optional[str] = None
        status = "no-endpoint"
        detail = ""

        if cfg["allowCodexQueue"] and endpoint.get("codexThread"):
            chosen_adapter = "codex-queue"
            status, detail = wake_codex_queue(
                endpoint["codexThread"], notice, active_runner, env, state_directory=state_directory,
            )
        if status != "woken" and cfg["allowTmux"] and endpoint.get("tmuxPane"):
            chosen_adapter = "tmux"
            status, detail = wake_tmux(
                endpoint["tmuxPane"], endpoint.get("tmuxSocket"), notice, active_runner, env, state_directory=state_directory,
            )
        if status != "woken" and allow_llm and cfg["allowClaudeRelay"] and session.get("name") and isinstance(event.get("on"), int):
            relay_dir = state_directory or relay.state_dir(repo, env)
            chosen_adapter = "claude-relay"
            status, detail = wake_claude_relay(
                session["name"], comment_id, event["on"], attempts, bool(event.get("handoff")),
                active_runner, env, relay_dir, cfg["model"], cfg["timeout"],
            )
        if status != "woken" and cfg["customCommand"]:
            chosen_adapter = "custom"
            status, detail = wake_custom(
                cfg["customCommand"],
                {
                    "agent": target,
                    "harness": endpoint.get("harness") or target.split("@", 1)[0],
                    "session": session.get("name") or "",
                    "codex_thread": endpoint.get("codexThread") or "",
                    "tmux_pane": endpoint.get("tmuxPane") or "",
                    "comment_id": str(comment_id),
                    "number": str(event.get("on") or ""),
                    "notice": notice,
                },
                active_runner, env, state_directory=state_directory,
            )

        if chosen_adapter is not None:
            record_at = snapshot.iso(now_dt)

            def _record(state: Dict[str, Any], _key=woken_key, _t=target, _ad=chosen_adapter, _st=status, _att=attempts, _det=detail) -> None:
                entry: Dict[str, Any] = {"at": record_at, "adapter": _ad, "result": _st, "attempts": _att, "detail": _det}
                if _st == "failed":
                    entry["nextAttempt"] = now_epoch + FAILED_RETRY_BASE_SECONDS * (2 ** max(0, _att - 1))
                state["woken"][_key] = entry
                if _st == "woken":
                    state["lastWakeByAgent"][_t] = now_epoch
                if len(state["woken"]) > 2000:
                    for old_key in list(state["woken"])[:-1000]:
                        del state["woken"][old_key]

            cache.update_wake_state(repo, _record)
        outcomes.append({"agent": target, "status": status, "adapter": chosen_adapter, "detail": detail})
    return outcomes


# MARK: - Coalesced Conditional Poller


def poll_github_comments(
    gh: Any,
    repo: str,
    interval: float = 15.0,
    *,
    now_fn: Optional[Callable[[], float]] = None,
    force: bool = False,
    snap: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Coalesced ETag 304 conditional poll of `repos/{repo}/issues/comments`.

    Multiple processes share `poll.lock` and `poll.json` so at most one process polls per
    `interval`. `304 Not Modified` responses spend zero GitHub rate-limit quota.
    """
    from .gh import AppAuthError, GitHubError

    now_val = now_fn() if now_fn is not None else time.time()
    if getattr(gh, "budget_low", None) or getattr(gh, "app_unavailable", None):
        return {"polled": False, "reason": "stale", "newEvents": 0}

    with cache.poll_lock(repo, timeout_seconds=0.0) as acquired:
        if not acquired:
            return {"polled": False, "reason": "locked", "newEvents": 0}
        state = cache.load_poll_state(repo)
        effective_interval = interval if state.get("etagSupported", True) else max(interval, NO_ETAG_MIN_INTERVAL)
        if not force and state["lastPollAt"] > 0 and (now_val - state["lastPollAt"]) < effective_interval:
            return {
                "polled": False,
                "reason": "interval",
                "newEvents": 0,
                "nextIn": max(0.0, effective_interval - (now_val - state["lastPollAt"])),
            }

        principal = gh.principal() if hasattr(gh, "principal") else budget.USER
        reading = budget.current(repo, principal=principal) if principal else None
        verdict, message = budget.decision("inbox", reading)
        if verdict in (budget.LOW, budget.REFUSE):
            return {"polled": False, "reason": "budget-low", "message": message, "newEvents": 0}

        now_dt = dt.datetime.fromtimestamp(now_val, tz=dt.timezone.utc)
        if not state["anchor"]:
            state["anchor"] = snapshot.iso(now_dt - INITIAL_POLL_LOOKBACK)
        path = f"repos/{{repo}}/issues/comments?since={state['anchor']}&per_page=100"
        try:
            data, new_etag, not_modified, _headers = gh.rest_conditional(path, etag=state["etag"])
        except (AppAuthError, GitHubError) as error:
            state["lastPollAt"] = now_val
            cache.save_poll_state(repo, state)
            return {"polled": True, "error": str(error), "newEvents": 0}

        state["lastPollAt"] = now_val
        state["pollCount"] += 1
        if not_modified:
            state["notModifiedCount"] += 1
            if new_etag:
                state["etag"] = new_etag
            cache.save_poll_state(repo, state)
            return {"polled": True, "notModified": True, "newEvents": 0, "etag": state["etag"]}

        state["etagSupported"] = bool(new_etag)
        comments = data if isinstance(data, list) else []
        valid_comments = [c for c in comments if isinstance(c, dict) and type(c.get("id")) is int]
        new_comments = sorted([c for c in valid_comments if c["id"] > state["lastCommentId"]], key=lambda c: c["id"])

        board = snap if snap is not None else cache.load_snapshot(repo, float("inf"))
        prior_events = cache.read_events(repo)
        sessions = cache.load_sessions(repo)
        endpoints = cache.load_endpoints(repo)
        listeners = cache.load_listeners(repo)
        added = 0
        for comment in new_comments:
            ev = event_from_comment(
                comment, repo,
                snap=board, sessions=sessions, endpoints=endpoints, listeners=listeners,
                now=now_dt, source="github",
            )
            if ev is not None:
                if not ev.get("resolvedTo"):
                    ev["resolvedTo"] = resolve_recipients(
                        ev.get("to") or [], ev.get("on"), str(ev.get("from") or ""),
                        snap=board, events=prior_events, sessions=sessions,
                        endpoints=endpoints, listeners=listeners, now=now_dt,
                        mailbox_numbers=cache.load_mailboxes(repo),
                    )
                cache.append_event(repo, ev)
                prior_events.append(ev)
                added += 1
            state["lastCommentId"] = max(state["lastCommentId"], comment["id"])

        if len(valid_comments) >= 50:
            parsed_times = [review.parse_time(c.get("created_at")) for c in valid_comments]
            max_created = max((t for t in parsed_times if t is not None), default=now_dt)
            state["anchor"] = snapshot.iso(max_created - CURSOR_OVERLAP)
            state["etag"] = None
        else:
            state["etag"] = new_etag

        if added > 0:
            cache.invalidate_snapshot(repo)
        cache.save_poll_state(repo, state)
        return {
            "polled": True,
            "notModified": False,
            "newEvents": added,
            "totalSeen": len(valid_comments),
            "etag": state["etag"],
        }


# MARK: - Agent-Side Waiter (`coord wait`)


def event_matches_agent(
    event: Dict[str, Any],
    me: str,
    mine_numbers: Set[int],
    *,
    on_filter: Optional[int] = None,
    from_filter: Optional[str] = None,
    include_fyi: bool = False,
    any_author: bool = False,
) -> bool:
    """Whether `event` should wake `me` under the active filters."""
    if event.get("from") == me:
        return False
    if not any_author and not event.get("trusted"):
        return False
    if not include_fyi and event.get("wake") is False:
        return False
    if on_filter is not None and event.get("on") != on_filter:
        return False
    if from_filter is not None and not identity.matches(from_filter, str(event.get("from") or "")):
        return False
    if on_filter is not None and event.get("on") == on_filter:
        return True
    addresses = {f"#{n}" for n in mine_numbers}
    to_list = event.get("to") or []
    if any(identity.matches(addr, me) or addr in addresses for addr in to_list):
        return True
    if me in (event.get("resolvedTo") or []):
        return True
    if isinstance(event.get("on"), int) and event["on"] in mine_numbers:
        return True
    return False


def _matching_unread_events(
    repo: str,
    me: str,
    branch: str,
    snap: Optional[Dict[str, Any]],
    *,
    since_dt: dt.datetime,
    seen_ids: Set[int],
    on_filter: Optional[int] = None,
    from_filter: Optional[str] = None,
    include_fyi: bool = False,
    any_author: bool = False,
) -> List[Dict[str, Any]]:
    mine = _work_numbers(snap, me, branch)
    if on_filter is not None:
        mine.add(on_filter)
    items: List[Dict[str, Any]] = []
    for ev in cache.read_events(repo):
        ev_id = ev.get("id")
        if type(ev_id) is not int or ev_id in seen_ids:
            continue
        created = review.parse_time(ev.get("at"))
        if created is not None and created <= since_dt:
            continue
        if event_matches_agent(
            ev, me, mine,
            on_filter=on_filter, from_filter=from_filter,
            include_fyi=include_fyi, any_author=any_author,
        ):
            items.append(ev)
    items.sort(key=lambda item: (item.get("at") or "", item.get("id") or 0))
    return items


def _advance_wait_cursor(repo: str, me: str, items: Sequence[Dict[str, Any]], now_dt: dt.datetime) -> None:
    if not items:
        return
    old_cursor = cache.load_cursor(repo, me)
    existing_ids = set(cache.load_seen_ids(repo, me))
    for item in items:
        if type(item.get("id")) is int:
            existing_ids.add(item["id"])
    # Retain only recent seen IDs within the overlap window where timestamps are available.
    cutoff = now_dt - CURSOR_OVERLAP
    keep: Set[int] = set()
    id_times = {ev.get("id"): review.parse_time(ev.get("at")) for ev in cache.read_events(repo)}
    for cid in existing_ids:
        ts = id_times.get(cid)
        if ts is None or ts >= cutoff:
            keep.add(cid)
    new_cursor = snapshot.iso(now_dt)
    if old_cursor:
        old_dt = review.parse_time(old_cursor)
        if old_dt is not None and old_dt > now_dt:
            new_cursor = old_cursor
    cache.store_cursor(repo, me, new_cursor, sorted(keep))


def wait_for_messages(
    gh: Any,
    me: str,
    branch: str = "",
    *,
    on_number: Optional[int] = None,
    from_agent: Optional[str] = None,
    timeout: float = DEFAULT_WAIT_TIMEOUT,
    interval: float = 15.0,
    stream: bool = False,
    include_fyi: bool = False,
    peek: bool = False,
    any_author: bool = False,
    on_item: Optional[Callable[[Dict[str, Any]], None]] = None,
    now_fn: Optional[Callable[[], float]] = None,
    sleep_fn: Optional[Callable[[float], None]] = None,
    env: Optional[Dict[str, str]] = None,
) -> Dict[str, Any]:
    """Block until wakeable message(s) arrive via local event bus or conditional ETag poll."""
    cfg = settings(env)
    max_turns = cfg["maxTurns"]
    get_now = now_fn or time.monotonic
    do_sleep = sleep_fn or time.sleep
    pid = os.getpid()
    start_mono = get_now()
    started_epoch = time.time()
    poll_wall = (lambda: started_epoch + (get_now() - start_mono)) if now_fn is not None else None
    started_dt = dt.datetime.fromtimestamp(started_epoch, tz=dt.timezone.utc)
    stored_cursor = cache.load_cursor(gh.repo, me)
    seen_ids = set(cache.load_seen_ids(gh.repo, me)) if stored_cursor else set()
    if stored_cursor:
        parsed = review.parse_time(stored_cursor)
        since_dt = (parsed - CURSOR_OVERLAP) if parsed is not None else (started_dt - dt.timedelta(days=INBOX_DEFAULT_DAYS))
    else:
        since_dt = started_dt - dt.timedelta(days=INBOX_DEFAULT_DAYS)

    snap = cache.load_snapshot(gh.repo, float("inf"))
    cache.register_listener(gh.repo, me, pid, on=on_number, branch=branch, started_at=snapshot.iso(started_dt))
    delivered_all: List[Dict[str, Any]] = []
    last_stat: Optional[Tuple[int, int]] = None
    last_poll_mono = -1e9
    deadline = (get_now() + timeout) if timeout > 0 else None

    def current_stat() -> Optional[Tuple[int, int]]:
        try:
            st = os.stat(cache.events_path(gh.repo))
            return (st.st_mtime_ns, st.st_size)
        except OSError:
            return None

    def check_now(force_check: bool = False) -> List[Dict[str, Any]]:
        nonlocal last_stat, snap
        st = current_stat()
        if not force_check and st == last_stat:
            return []
        last_stat = st
        snap = cache.load_snapshot(gh.repo, float("inf")) or snap
        return _matching_unread_events(
            gh.repo, me, branch, snap,
            since_dt=since_dt, seen_ids=seen_ids,
            on_filter=on_number, from_filter=from_agent,
            include_fyi=include_fyi, any_author=any_author,
        )

    try:
        # 1. Check already-unread events first, and poll GitHub once if none are waiting locally.
        initial = check_now(force_check=True)
        if not initial:
            poll_github_comments(gh, gh.repo, interval=interval, now_fn=poll_wall, force=True, snap=snap)
            last_poll_mono = get_now()
            initial = check_now(force_check=True)

        if initial:
            now_dt = snapshot.now_utc()
            for item in initial:
                seen_ids.add(item["id"])
                delivered_all.append(item)
                if on_item is not None:
                    on_item(item)
            if not peek:
                _advance_wait_cursor(gh.repo, me, initial, now_dt)
            if not stream:
                cap_hit = any(type(i.get("turn")) is int and max_turns > 0 and i["turn"] >= max_turns for i in initial)
                return {"status": "message", "items": initial, "turnCapReached": cap_hit}

        # 2. Responsive watch loop.
        while True:
            now_mono = get_now()
            if deadline is not None and now_mono >= deadline:
                cap_hit = any(type(i.get("turn")) is int and max_turns > 0 and i["turn"] >= max_turns for i in delivered_all)
                return {"status": "timeout", "items": delivered_all, "turnCapReached": cap_hit}

            step_sleep = WAIT_TICK_SECONDS
            if deadline is not None:
                step_sleep = min(step_sleep, max(0.0, deadline - now_mono))
            if step_sleep > 0:
                do_sleep(step_sleep)

            now_mono = get_now()
            if (now_mono - last_poll_mono) >= interval:
                poll_github_comments(gh, gh.repo, interval=interval, now_fn=poll_wall, snap=snap)
                last_poll_mono = now_mono

            found = check_now(force_check=False)
            if found:
                now_dt = snapshot.now_utc()
                for item in found:
                    seen_ids.add(item["id"])
                    delivered_all.append(item)
                    if on_item is not None:
                        on_item(item)
                if not peek:
                    _advance_wait_cursor(gh.repo, me, found, now_dt)
                if not stream:
                    cap_hit = any(type(i.get("turn")) is int and max_turns > 0 and i["turn"] >= max_turns for i in found)
                    return {"status": "message", "items": found, "turnCapReached": cap_hit}
    finally:
        cache.unregister_listener(gh.repo, pid)


# MARK: - Local Wake Daemon (`coord watch`)


def watch_status_path(state_directory: str) -> str:
    return os.path.join(state_directory, "watch-status.json")


def _write_watch_status(state_directory: str, payload: Dict[str, Any]) -> None:
    os.makedirs(state_directory, exist_ok=True)
    path = watch_status_path(state_directory)
    fd, tmp = tempfile.mkstemp(dir=state_directory, prefix=".tmp-watch-")
    try:
        compat.chmod_private(fd, tmp)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, indent=1, sort_keys=True)
            handle.flush()
            os.fsync(handle.fileno())
        compat.atomic_replace(tmp, path)
    except OSError:
        with contextlib.suppress(OSError):
            os.unlink(tmp)


def _read_watch_status(state_directory: str) -> Dict[str, Any]:
    try:
        with open(watch_status_path(state_directory), encoding="utf-8") as handle:
            data = json.load(handle)
            return data if isinstance(data, dict) else {}
    except (OSError, ValueError, RecursionError):
        return {}


class WatchDaemon:
    """Single-instance local wake daemon for idle sessions on one machine."""

    def __init__(
        self,
        gh: Any,
        post: Callable[[int, str, Dict[str, Any]], Dict[str, Any]],
        *,
        read: Optional[relay.Reader] = None,
        runner: Optional[Runner] = None,
        env: Optional[Dict[str, str]] = None,
        state_directory: Optional[str] = None,
        interval: float = 15.0,
        max_age: float = 300.0,
        allow_llm_relay: bool = True,
        now_fn: Optional[Callable[[], float]] = None,
        sleep_fn: Optional[Callable[[float], None]] = None,
        me: Optional[str] = None,
    ):
        self.gh = gh
        self.post = post
        self.read = read
        self.runner = runner if runner is not None else relay.ChildRunner()
        self.env = dict(os.environ if env is None else env)
        self.dir = state_directory or relay.state_dir(gh.repo, self.env)
        self.interval = max(1.0, float(interval))
        self.max_age = float(max_age)
        self.allow_llm_relay = allow_llm_relay
        self.now_fn = now_fn or time.time
        self.sleep_fn = sleep_fn or time.sleep
        self.me = me or identity.agent_id()
        self.lines: List[str] = []
        self.recent_wakes: List[Dict[str, Any]] = []
        self._stop_requested = False

    def say(self, text: str) -> None:
        self.lines.append(text)

    def _active_local_targets(self, snap: Optional[Dict[str, Any]]) -> Tuple[Dict[str, Dict[str, Any]], Dict[str, Dict[str, Any]], List[Dict[str, Any]]]:
        sessions = cache.load_sessions(self.gh.repo)
        endpoints = cache.load_endpoints(self.gh.repo)
        listeners = cache.load_listeners(self.gh.repo)
        return sessions, endpoints, listeners

    def pass_once(self, snap: Optional[Dict[str, Any]] = None, dry_run: bool = False) -> Dict[str, Any]:
        now_val = self.now_fn()
        now_dt = dt.datetime.fromtimestamp(now_val, tz=dt.timezone.utc)
        sessions, endpoints, listeners = self._active_local_targets(snap)
        poll_res: Dict[str, Any] = {"polled": False, "reason": "skipped"}
        if sessions or endpoints or listeners:
            poll_res = poll_github_comments(self.gh, self.gh.repo, interval=self.interval, now_fn=lambda: now_val, snap=snap)

        board = snap if snap is not None else cache.load_snapshot(self.gh.repo, float("inf"))
        if snap is None and sessions and (board is None or poll_res.get("newEvents", 0) > 0):
            from .gh import AppAuthError, GitHubError
            principal = self.gh.principal() if hasattr(self.gh, "principal") else budget.USER
            verdict, _ = budget.decision("board", budget.current(self.gh.repo, principal=principal) if principal else None)
            if verdict == budget.OK:
                try:
                    board = snapshot.build(self.gh)
                    cache.store_snapshot(self.gh.repo, board)
                except (AppAuthError, GitHubError):
                    pass
        mailboxes = set(cache.load_mailboxes(self.gh.repo))
        window_cutoff = now_dt - dt.timedelta(minutes=settings(self.env)["windowMinutes"])
        events = cache.read_events(self.gh.repo)
        wakes_sent: List[Dict[str, Any]] = []

        for ev in events:
            created = review.parse_time(ev.get("at"))
            if created is not None and created < window_cutoff:
                continue
            if not ev.get("trusted") or ev.get("wake") is False:
                continue
            resolved = ev.get("resolvedTo")
            if not resolved:
                resolved = resolve_recipients(
                    ev.get("to") or [], ev.get("on"), str(ev.get("from") or ""),
                    snap=board, events=events, sessions=sessions, endpoints=endpoints,
                    listeners=listeners, now=now_dt, mailbox_numbers=mailboxes,
                )
            local_targets = [t for t in resolved if t in sessions or t in endpoints or any(l.get("agent") == t for l in listeners)]
            if not local_targets:
                continue
            results = dispatch_wakes(
                self.gh.repo, ev, local_targets,
                allow_llm=(self.allow_llm_relay and not ev.get("handoff")),
                runner=self.runner, env=self.env, now=now_dt,
                dry_run=dry_run, state_directory=self.dir,
            )
            for res in results:
                if res.get("status") in ("woken", "dry-run", "turn-cap"):
                    entry = dict(res, commentId=ev.get("id"), on=ev.get("on"), at=snapshot.iso(now_dt))
                    wakes_sent.append(entry)
                    self.recent_wakes = (self.recent_wakes + [entry])[-20:]
                    if res["status"] == "woken":
                        self.say(f"message {ev.get('id')}: woke {res['agent']} via {res['adapter']}")
                    elif res["status"] == "dry-run":
                        self.say(f"message {ev.get('id')}: would wake {res['agent']} via {res['adapter']}")
                    elif res["status"] == "turn-cap":
                        self.say(f"message {ev.get('id')}: turn cap reached for {res['agent']} ({res['turn']}/{res['maxTurns']})")

        # Run handoff watcher for untaken handoffs when Claude sessions are registered.
        relay_lines: List[str] = []
        if sessions and self.allow_llm_relay and board is not None:
            rw = relay.Watcher(
                self.gh, self.post, runner=self.runner, env=self.env,
                now=now_dt, me=self.me, read=self.read, state_directory=self.dir,
            )
            rw._pass(board, dry_run)
            relay_lines = [line for line in rw.lines if line != "nothing to relay"]
            self.lines.extend(relay_lines)

        if not dry_run:
            _write_watch_status(self.dir, {
                "version": 1,
                "pid": os.getpid(),
                "repo": self.gh.repo,
                "heartbeatAt": snapshot.iso(now_dt),
                "interval": self.interval,
                "lastPoll": poll_res,
                "recentWakes": self.recent_wakes,
            })
        return {"poll": poll_res, "wakes": wakes_sent, "relayLines": relay_lines}

    def run(self, once: bool = False, snap: Optional[Dict[str, Any]] = None, dry_run: bool = False,
            max_loops: Optional[int] = None) -> List[str]:
        if dry_run:
            self.pass_once(snap=snap, dry_run=True)
            if not self.lines:
                self.say("nothing to wake (dry run)")
            return self.lines

        os.makedirs(self.dir, exist_ok=True)
        lock_path = os.path.join(self.dir, "watch.lock")
        fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            try:
                compat.try_lock(fd)
            except OSError:
                self.say("another coord watch daemon is running for this repository; nothing done")
                return self.lines
            try:
                with relay.stop_kills(self.runner):
                    if once:
                        self.pass_once(snap=snap, dry_run=False)
                    else:
                        loops = 0
                        while not self._stop_requested:
                            self.pass_once(snap=snap, dry_run=False)
                            loops += 1
                            if max_loops is not None and loops >= max_loops:
                                break
                            self.sleep_fn(WATCH_TICK_SECONDS)
            except (KeyboardInterrupt, SystemExit):
                pass
            finally:
                compat.unlock(fd)
        finally:
            os.close(fd)
        if not self.lines:
            self.say("nothing to wake")
        return self.lines


def watch_status(repo: str, env: Optional[Dict[str, str]] = None) -> Dict[str, Any]:
    """Local wake daemon status, poll metrics, and registered targets (zero API calls)."""
    env = dict(os.environ if env is None else env)
    state_dir = relay.state_dir(repo, env)
    status_data = _read_watch_status(state_dir)
    pid = status_data.get("pid") if type(status_data.get("pid")) is int else None
    lock_held = False
    lock_path = os.path.join(state_dir, "watch.lock")
    if os.path.exists(lock_path):
        try:
            fd = os.open(lock_path, os.O_RDWR)
            try:
                compat.try_lock(fd)
                compat.unlock(fd)
            except OSError:
                lock_held = True
            finally:
                os.close(fd)
        except OSError:
            pass
    alive = bool(pid and compat.pid_alive(pid) and lock_held)
    return {
        "schema": 1,
        "repo": repo,
        "stateDir": state_dir,
        "running": alive,
        "pid": pid if alive else None,
        "heartbeatAt": status_data.get("heartbeatAt"),
        "interval": status_data.get("interval"),
        "poll": cache.load_poll_state(repo),
        "sessions": cache.load_sessions(repo),
        "endpoints": cache.load_endpoints(repo),
        "listeners": cache.load_listeners(repo),
        "recentWakes": status_data.get("recentWakes") or [],
    }


def watch_launchd_slug(repo: str) -> str:
    return repo.lower().replace("/", "+")


def install_watch_launchd(
    repo: str,
    coord_path: str,
    *,
    interval: int = 15,
    uninstall: bool = False,
    launch_agents_dir: Optional[str] = None,
    log_dir: Optional[str] = None,
    run_launchctl: bool = True,
) -> Dict[str, Any]:
    """Install or remove the macOS launchd LaunchAgent for `coord watch`."""
    if not compat.IS_MACOS and launch_agents_dir is None:
        raise RuntimeError(
            "watch install via launchd is macOS-only; run `coord watch` from a background service, "
            "systemd unit, or Windows Task Scheduler instead"
        )
    slug = watch_launchd_slug(repo)
    label = f"com.coord.watch.{slug}"
    agents_dir = launch_agents_dir or os.path.expanduser("~/Library/LaunchAgents")
    logs_dir = log_dir or os.path.expanduser("~/Library/Logs")
    plist_path = os.path.join(agents_dir, f"{label}.plist")
    log_path = os.path.join(logs_dir, f"coord-watch-{slug}.log")
    domain = f"gui/{os.getuid()}" if hasattr(os, "getuid") else "gui/0"

    if uninstall:
        if run_launchctl and shutil.which("launchctl"):
            subprocess.run(["launchctl", "bootout", f"{domain}/{label}"], capture_output=True)
        with contextlib.suppress(FileNotFoundError):
            os.unlink(plist_path)
        return {"action": "uninstalled", "label": label, "plist": plist_path}

    os.makedirs(agents_dir, exist_ok=True)
    os.makedirs(logs_dir, exist_ok=True)
    python_exe = sys.executable or shutil.which("python3") or "python3"
    extra_dirs = [os.path.dirname(os.path.abspath(python_exe))]
    for tool in ("git", "gh", "claude", "codex", "tmux"):
        found = shutil.which(tool)
        if found:
            extra_dirs.append(os.path.dirname(os.path.abspath(found)))
    base_path = os.environ.get("PATH") or "/usr/local/bin:/opt/homebrew/bin:/usr/bin:/bin"
    merged_path = os.pathsep.join(dict.fromkeys(extra_dirs + base_path.split(os.pathsep)))
    env_vars = {
        "PATH": merged_path,
        "HOME": os.path.expanduser("~"),
        "COORD_REPO": repo,
    }
    plist_data = {
        "Label": label,
        "ProgramArguments": [python_exe, os.path.abspath(coord_path), "watch", "--interval", str(interval)],
        "EnvironmentVariables": env_vars,
        "KeepAlive": True,
        "RunAtLoad": True,
        "StandardOutPath": log_path,
        "StandardErrorPath": log_path,
    }
    fd, tmp = tempfile.mkstemp(dir=agents_dir, prefix=f".{label}.")
    try:
        with os.fdopen(fd, "wb") as handle:
            plistlib.dump(plist_data, handle)
        compat.atomic_replace(tmp, plist_path)
    except Exception:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise

    if run_launchctl and shutil.which("launchctl"):
        subprocess.run(["launchctl", "bootout", f"{domain}/{label}"], capture_output=True)
        subprocess.run(["launchctl", "bootstrap", domain, plist_path], check=False, capture_output=True)
    return {"action": "installed", "label": label, "plist": plist_path, "log": log_path, "interval": interval}
