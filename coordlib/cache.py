"""Per-machine cache: the last board snapshot, each agent's inbox cursor, the last
GitHub API budget readings of each principal, and the mailbox issue numbers seen.

The snapshot is shared by every agent on one machine (same user), so ten
sessions polling the board within a minute cost GitHub one snapshot, not ten.
Nothing here is authoritative; deleting the directory loses only the inbox
cursors (the next inbox shows the last 7 days again) and the mailbox numbers
(the next board, inbox or mailbox send learns them again). The GitHub App's tokens are
cached elsewhere (apptoken.py), never here.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import tempfile
import time
from typing import Any, Callable, Dict, Iterator, List, Optional, Tuple
from urllib.parse import quote

from . import compat, config, review


def state_dir_name() -> str:
    """The per-user state directory name (config 'state_dir_name', default 'coord')."""
    return config.get("state_dir_name") or "coord"


def legacy_state_dir_names() -> List[str]:
    """Older names whose files are still read (never written): config 'legacy_state_dir_names'."""
    return [name for name in (config.get("legacy_state_dir_names") or []) if name != state_dir_name()]


def base_cache_dir(name: Optional[str] = None) -> str:
    """COORD_CACHE_DIR, else $XDG_CACHE_HOME, or %LOCALAPPDATA%/<name>/cache on Windows
    / ~/.cache/<name> on POSIX."""
    explicit = os.environ.get("COORD_CACHE_DIR")
    if explicit:
        return explicit
    dir_name = name or state_dir_name()
    xdg = os.environ.get("XDG_CACHE_HOME")
    if xdg:
        return os.path.join(xdg, dir_name)
    if compat.IS_WINDOWS and os.environ.get("LOCALAPPDATA"):
        return os.path.join(os.environ["LOCALAPPDATA"], dir_name, "cache")
    return os.path.join(os.path.expanduser("~/.cache"), dir_name)


def cache_dir(repo: str) -> str:
    # Preserve the shared budget.json path used by older clients wherever the
    # original separator identifies just one repo. Discard ambiguous cache keys.
    separator = "+" if "_" in repo else "_"
    owner, _, name = repo.lower().partition("/")
    return os.path.join(base_cache_dir(), quote(owner, safe="") + separator + quote(name, safe=""))


def _read(path: str) -> Optional[Dict[str, Any]]:
    """The file's JSON, or None. Anything a corrupt, truncated or absurdly deep file can
    raise (ValueError, RecursionError, MemoryError, …) is no data: the cache fails open."""
    try:
        with open(path, encoding="utf-8") as handle:
            data = json.load(handle)
            return data if isinstance(data, dict) else None
    except Exception:  # noqa: BLE001 - a cache read must never take a command down
        return None


def _write(path: str, data: Dict[str, Any]) -> None:
    """Atomic replace, so a concurrent reader sees the old file or the new one."""
    tmp = None
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), prefix=".tmp-")
        compat.chmod_private(fd, tmp)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(data, handle)
        compat.atomic_replace(tmp, path)
        tmp = None
    except Exception:  # noqa: BLE001 - a cache that cannot be written is a slower board, not an error
        pass
    finally:
        if tmp is not None:
            try:
                os.unlink(tmp)
            except OSError:
                pass


def snapshot_path(repo: str) -> str:
    return os.path.join(cache_dir(repo), "board.json")


def load_snapshot(repo: str, max_age_seconds: float) -> Optional[Dict[str, Any]]:
    path = snapshot_path(repo)
    try:
        age = time.time() - os.path.getmtime(path)
    except OSError:
        return None
    if age > max_age_seconds:
        return None
    data = _read(path)
    if data is None or _timestamp(data.get("generatedAt")) is None:
        return None
    data["cacheAgeSeconds"] = max(0, int(age))
    return data


def store_snapshot(repo: str, snapshot: Dict[str, Any]) -> None:
    _write(snapshot_path(repo), snapshot)


def invalidate_snapshot(repo: str) -> None:
    """Age the snapshot out of every `max_age` instead of deleting it. When the API budget
    is low, reads fall back to it at any age (cli.snapshot_despite_budget), and a `send`,
    which the guard always allows, must not take that fallback away."""
    try:
        os.utime(snapshot_path(repo), (0, 0))
    except OSError:
        pass


def mailboxes_path(repo: str) -> str:
    return os.path.join(cache_dir(repo), "mailboxes.json")


def load_mailboxes(repo: str) -> List[int]:
    """Mailbox issue numbers an `inbox` read or a `send` on this machine has seen (#1070)."""
    data = _read(mailboxes_path(repo))
    # Version 1 cached unauthenticated comment markers indefinitely. Discard it
    # so a forged marker seen before the author check cannot poison future sends.
    numbers = data.get("numbers") if isinstance(data, dict) and data.get("version") == 2 else None
    return [n for n in numbers if type(n) is int and n > 0] if isinstance(numbers, list) else []


def remember_mailboxes(repo: str, numbers: List[int]) -> None:
    """Add to the known mailbox numbers. Nothing ever leaves: a retired mailbox still has
    nobody working on it. Written only when something is new, so most reads cost no write."""
    new = {n for n in numbers if type(n) is int and n > 0}
    if new and new.difference(load_mailboxes(repo)):
        with _cache_lock(repo, "mailboxes.lock", 5.0) as acquired:
            if acquired:
                _write(mailboxes_path(repo), {"version": 2, "numbers": sorted(new.union(load_mailboxes(repo)))})


def budget_path(repo: str) -> str:
    """Alex's readings, as #1033 writes them. Every coord on the machine shares it."""
    return os.path.join(cache_dir(repo), "budget.json")


def app_budget_path(repo: str) -> str:
    """The app principals' readings, in a file of their own: a coord from before #1035
    replaces budget.json without a lock, so anything else kept there could be lost or
    rolled back between its read and its write (Codex on #1046)."""
    return os.path.join(cache_dir(repo), "budget-app.json")


USER = "user"
APP_PREFIX = "app:"
# Keys that are not Alex's readings but may be in budget.json: an early draft of #1035
# wrote {"version": 2, "user": {…}}, and earlier heads of #1046 kept each app principal
# there as "app:<installation>". No merged coord wrote either. They are ignored on read
# and dropped by the next write of Alex's readings; the app's readings are not moved to
# budget-app.json (its windows last an hour, so at most one hour's estimate starts afresh).
_DRAFT_KEYS = ("version", "user")


def load_principal(repo: str, principal: str) -> Dict[str, Any]:
    """One principal's last readings per resource, shared by every agent on the machine:
    Alex's from budget.json ({"core": {…}, "graphql": {…}}), an app principal's from
    budget-app.json ({"app:<installation>": {"core": {"windows": […]}, …}})."""
    if principal == USER:
        data = _read(budget_path(repo))
        readings = {key: value for key, value in data.items()
                    if not str(key).startswith(APP_PREFIX) and key not in _DRAFT_KEYS} if isinstance(data, dict) else {}
    else:
        data = _read(app_budget_path(repo))
        readings = data.get(principal) if isinstance(data, dict) else None
    if not isinstance(readings, dict):
        return {}  # a file of the wrong shape is no reading (budget.valid checks each one's fields)
    return {resource: reading for resource, reading in readings.items() if isinstance(reading, dict)}


def store_principal(repo: str, principal: str, readings: Dict[str, Any]) -> None:
    """Replace one principal's readings. Alex's go to budget.json exactly as #1033 writes
    them; an app principal's to budget-app.json, keeping every other app principal's."""
    if principal == USER:
        _write(budget_path(repo), {resource: reading for resource, reading in readings.items()
                                   if not str(resource).startswith(APP_PREFIX) and resource not in _DRAFT_KEYS})
        return
    data = _read(app_budget_path(repo))
    out = {key: value for key, value in data.items()
           if str(key).startswith(APP_PREFIX) and isinstance(value, dict)} if isinstance(data, dict) else {}
    out[principal] = readings
    _write(app_budget_path(repo), out)


def load_budget(repo: str) -> Dict[str, Any]:
    """Alex's (the `user` principal's) last reading per resource:
    {"core": {"remaining", "limit", "used", "reset", "at"}, "graphql": {…}}."""
    return load_principal(repo, USER)


def store_budget(repo: str, readings: Dict[str, Any]) -> None:
    store_principal(repo, USER, readings)


@contextlib.contextmanager
def budget_lock(repo: str, timeout_seconds: float = 5.0, principal: str = USER) -> Iterator[bool]:
    """Serialize read-modify-writes of one principal's file between processes, so one
    agent's reading cannot overwrite another's (the app principal keeps a maximum per
    window): budget.lock for Alex's, budget-app.lock for the app's. Best effort: a lock
    that cannot be had within the timeout is skipped, not waited on."""
    name = "budget.lock" if principal == USER else "budget-app.lock"
    with _cache_lock(repo, name, timeout_seconds) as acquired:
        yield acquired


@contextlib.contextmanager
def _cache_lock(repo: str, name: str, timeout_seconds: float) -> Iterator[bool]:
    fd = None
    acquired = False
    try:
        os.makedirs(cache_dir(repo), exist_ok=True)
        fd = os.open(os.path.join(cache_dir(repo), name), os.O_RDWR | os.O_CREAT, 0o600)
        deadline = time.monotonic() + timeout_seconds
        while True:
            try:
                compat.try_lock(fd)
                acquired = True
                break
            except OSError:
                if timeout_seconds <= 0 or time.monotonic() >= deadline:
                    break
                time.sleep(0.02)
    except OSError:
        pass
    try:
        yield acquired
    finally:
        if fd is not None:
            if acquired:
                compat.unlock(fd)
            os.close(fd)


def sessions_path(repo: str) -> str:
    return os.path.join(cache_dir(repo), "sessions.json")


_SESSION_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
_SESSION_ID = re.compile(r"[0-9a-fA-F]{8}-?[0-9a-fA-F]{4}-?[0-9a-fA-F]{4}-?[0-9a-fA-F]{4}-?[0-9a-fA-F]{12}")


def session_name_error(name: Any) -> Optional[str]:
    """Why `name` is not a harness session name, or None. One rule for registration, for
    every reader of the registry, and for the relay."""
    if not isinstance(name, str) or not _SESSION_NAME.fullmatch(name):
        return ("a session name is the name ListAgents prints after \"This session is\" "
                "(letters, digits, '.', '_', '-'; at most 64)")
    if _SESSION_ID.fullmatch(name):
        return "that is a session id, not a session name: register the name ListAgents prints"
    return None


def load_sessions(repo: str) -> Dict[str, Dict[str, Any]]:
    """coord identity -> {"name", "at"}: the harness session name each local session
    registered for itself. Only names: a sender messages the name and its harness
    resolves it, so nothing here is ever used as a session id."""
    data = _read(sessions_path(repo))
    agents = data.get("agents") if isinstance(data, dict) and data.get("version") == 1 else None
    if not isinstance(agents, dict):
        return {}
    return {agent: {"name": entry["name"], "at": _timestamp(entry.get("at"))}
            for agent, entry in agents.items()
            if isinstance(agent, str) and isinstance(entry, dict) and session_name_error(entry.get("name")) is None}


def store_session(repo: str, agent: str, name: Optional[str], at: str) -> bool:
    """Register (or with name None, forget) `agent`'s session name. False when the lock
    could not be had, so the caller can say the registry was not changed."""
    with _cache_lock(repo, "sessions.lock", 5.0) as acquired:
        if not acquired:
            return False
        agents = load_sessions(repo)
        if name is None:
            agents.pop(agent, None)
        else:
            agents[agent] = {"name": name, "at": at}
        _write(sessions_path(repo), {"version": 1, "agents": agents})
        return load_sessions(repo).get(agent, {}).get("name") == name


def acked_path(repo: str) -> str:
    return os.path.join(cache_dir(repo), "acked.json")


def load_acked(repo: str) -> Dict[str, Dict[str, Any]]:
    """Handoff id (as a string) -> the ack this machine posted or saw. Only positives are
    kept, and an ack is never withdrawn, so a hit is always true; a miss means "ask GitHub"."""
    data = _read(acked_path(repo))
    handoffs = data.get("handoffs") if isinstance(data, dict) and data.get("version") == 1 else None
    return {k: v for k, v in handoffs.items() if isinstance(v, dict)} if isinstance(handoffs, dict) else {}


def remember_acked(repo: str, handoff_id: int, record: Dict[str, Any]) -> None:
    with _cache_lock(repo, "acked.lock", 5.0) as acquired:
        if acquired:
            handoffs = load_acked(repo)
            handoffs.setdefault(str(handoff_id), record)
            _write(acked_path(repo), {"version": 1, "handoffs": handoffs})


def replace_acked(repo: str, handoff_id: int, record: Dict[str, Any]) -> None:
    """Overwrite this machine's record of who took a handoff (a taker that stood down)."""
    with _cache_lock(repo, "acked.lock", 5.0) as acquired:
        if acquired:
            handoffs = load_acked(repo)
            handoffs[str(handoff_id)] = record
            _write(acked_path(repo), {"version": 1, "handoffs": handoffs})


def _cursor_path(repo: str, agent: str) -> str:
    """Readable prefix plus a digest of the FULL id: `a+b` and `a_b` both read `a_b`, and
    two agents sharing a cursor would mark each other's messages read (Codex on #989)."""
    readable = re.sub(r"[^A-Za-z0-9._-]", "_", agent)[:60]
    digest = hashlib.sha256(agent.encode()).hexdigest()[:12]
    return os.path.join(cache_dir(repo), "inbox", f"{readable}-{digest}.json")


def _timestamp(value: Any) -> Optional[str]:
    if isinstance(value, str):
        try:
            if review.parse_time(value) is not None:
                return value
        except ValueError:
            pass
    return None


def load_cursor(repo: str, agent: str) -> Optional[str]:
    data = _read(_cursor_path(repo, agent))
    return _timestamp((data or {}).get("seenThrough"))


def load_seen_ids(repo: str, agent: str) -> List[int]:
    data = _read(_cursor_path(repo, agent))
    ids = (data or {}).get("seenIds")
    return [i for i in ids if type(i) is int and i != 0] if isinstance(ids, list) else []


def store_cursor(repo: str, agent: str, seen_through: str, seen_ids: Optional[List[int]] = None) -> None:
    """`seenIds`: the ids delivered in the overlap window before `seenThrough`. Readers
    look back that far and skip these, so a comment created in the same second as the
    cursor is neither lost nor shown twice (Codex on #989)."""
    _write(_cursor_path(repo, agent), {"seenThrough": seen_through, "seenIds": sorted(set(seen_ids or []))})


# MARK: - Autonomous wake caches (endpoints, listeners, events, poll, wake_state)

ENDPOINT_TTL_SECONDS = 7 * 86400
_HARNESS_NAME = re.compile(r"[A-Za-z0-9._-]{1,32}")
_CODEX_THREAD = re.compile(
    r"(?:[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
    r"|[A-Za-z0-9][A-Za-z0-9._-]{0,63})"
)
_TMUX_PANE = re.compile(r"%[0-9]{1,10}")


def codex_thread_error(value: Any) -> Optional[str]:
    if not isinstance(value, str) or not _CODEX_THREAD.fullmatch(value):
        return "expected a Codex thread UUID or safe thread name (letters, digits, '.', '_', '-'; max 64)"
    return None


def tmux_pane_error(value: Any) -> Optional[str]:
    if not isinstance(value, str) or not _TMUX_PANE.fullmatch(value):
        return "expected a tmux pane id such as %12"
    return None


def tmux_socket_error(value: Any) -> Optional[str]:
    if (
        not isinstance(value, str)
        or not value
        or value.startswith("-")
        or any(ch in value for ch in ("\x00", "\r", "\n"))
        or not os.path.isabs(value)
    ):
        return "expected an absolute tmux socket path without newlines or leading '-'"
    return None


def _sanitize_endpoint(entry: Any) -> Optional[Dict[str, Any]]:
    if not isinstance(entry, dict):
        return None
    harness = entry.get("harness")
    if not isinstance(harness, str) or not _HARNESS_NAME.fullmatch(harness):
        return None
    out: Dict[str, Any] = {"harness": harness}
    if "codexThread" in entry and entry["codexThread"] is not None:
        if codex_thread_error(entry["codexThread"]) is not None:
            return None
        out["codexThread"] = entry["codexThread"]
    if "tmuxPane" in entry and entry["tmuxPane"] is not None:
        if tmux_pane_error(entry["tmuxPane"]) is not None:
            return None
        out["tmuxPane"] = entry["tmuxPane"]
    if "tmuxSocket" in entry and entry["tmuxSocket"] is not None:
        if tmux_socket_error(entry["tmuxSocket"]) is not None:
            return None
        out["tmuxSocket"] = entry["tmuxSocket"]
    at = _timestamp(entry.get("at"))
    last_seen = _timestamp(entry.get("lastSeen")) or at
    if at:
        out["at"] = at
    if last_seen:
        out["lastSeen"] = last_seen
    return out


def endpoints_path(repo: str) -> str:
    return os.path.join(cache_dir(repo), "endpoints.json")


def load_endpoints(repo: str) -> Dict[str, Dict[str, Any]]:
    """coord identity -> validated local harness wake endpoint metadata."""
    data = _read(endpoints_path(repo))
    agents = data.get("agents") if isinstance(data, dict) and data.get("version") == 1 else None
    if not isinstance(agents, dict):
        return {}
    out: Dict[str, Dict[str, Any]] = {}
    for agent, entry in agents.items():
        if not isinstance(agent, str) or not agent:
            continue
        clean = _sanitize_endpoint(entry)
        if clean is not None:
            out[agent] = clean
    return out


def _epoch(timestamp: Optional[str]) -> Optional[float]:
    if not timestamp:
        return None
    try:
        parsed = review.parse_time(timestamp)
        return parsed.timestamp() if parsed is not None else None
    except (ValueError, OverflowError):
        return None


def store_endpoint(repo: str, agent: str, fields: Dict[str, Any]) -> bool:
    """Record or refresh validated wake endpoint metadata for `agent`."""
    candidate = _sanitize_endpoint(fields)
    if not isinstance(agent, str) or not agent or candidate is None:
        return False
    with _cache_lock(repo, "endpoints.lock", 5.0) as acquired:
        if not acquired:
            return False
        agents = load_endpoints(repo)
        existing = dict(agents.get(agent) or {})
        merged = dict(existing)
        merged["harness"] = candidate["harness"]
        for key in ("codexThread", "tmuxPane", "tmuxSocket"):
            if key in candidate:
                merged[key] = candidate[key]
        if "at" not in merged and candidate.get("at"):
            merged["at"] = candidate["at"]
        if candidate.get("lastSeen"):
            merged["lastSeen"] = candidate["lastSeen"]
        elif candidate.get("at"):
            merged["lastSeen"] = candidate["at"]
        agents[agent] = merged
        cutoff = (_epoch(merged.get("lastSeen")) or time.time()) - ENDPOINT_TTL_SECONDS
        pruned = {
            k: v for k, v in agents.items()
            if k == agent or (_epoch(v.get("lastSeen") or v.get("at")) or cutoff + 1) >= cutoff
        }
        _write(endpoints_path(repo), {"version": 1, "agents": pruned})
        return True


def forget_endpoint(repo: str, agent: str) -> bool:
    """Remove `agent` from endpoints.json."""
    with _cache_lock(repo, "endpoints.lock", 5.0) as acquired:
        if not acquired:
            return False
        agents = load_endpoints(repo)
        if agent in agents:
            agents.pop(agent, None)
            _write(endpoints_path(repo), {"version": 1, "agents": agents})
        return True


def listeners_path(repo: str) -> str:
    return os.path.join(cache_dir(repo), "listeners.json")


def _valid_listener(entry: Any) -> bool:
    if not isinstance(entry, dict):
        return False
    pid = entry.get("pid")
    agent = entry.get("agent")
    on = entry.get("on")
    if type(pid) is not int or pid <= 0 or not isinstance(agent, str) or not agent:
        return False
    if on is not None and (type(on) is not int or on <= 0):
        return False
    return compat.pid_alive(pid)


def load_listeners(repo: str) -> List[Dict[str, Any]]:
    """Active `coord wait` listener records on this machine (dead PIDs filtered out)."""
    data = _read(listeners_path(repo))
    rows = data.get("listeners") if isinstance(data, dict) and data.get("version") == 1 else None
    if not isinstance(rows, list):
        return []
    out: List[Dict[str, Any]] = []
    for row in rows:
        if _valid_listener(row):
            out.append({
                "pid": row["pid"],
                "agent": row["agent"],
                "on": row.get("on"),
                "from": row.get("from") if isinstance(row.get("from"), str) else None,
                "branch": row.get("branch") if isinstance(row.get("branch"), str) else "",
                "startedAt": _timestamp(row.get("startedAt")) or "",
            })
    return out


def register_listener(repo: str, agent: str, pid: int, on: Optional[int] = None,
                      branch: str = "", started_at: str = "", from_agent: Optional[str] = None) -> bool:
    if type(pid) is not int or pid <= 0 or not isinstance(agent, str) or not agent:
        return False
    with _cache_lock(repo, "listeners.lock", 5.0) as acquired:
        if not acquired:
            return False
        rows = [r for r in load_listeners(repo) if r["pid"] != pid]
        rows.append({
            "pid": pid,
            "agent": agent,
            "on": on,
            "from": from_agent,
            "branch": branch or "",
            "startedAt": started_at or "",
        })
        _write(listeners_path(repo), {"version": 1, "listeners": rows})
        return True


def unregister_listener(repo: str, pid: int) -> bool:
    with _cache_lock(repo, "listeners.lock", 5.0) as acquired:
        if not acquired:
            return False
        rows = load_listeners(repo)
        filtered = [r for r in rows if r["pid"] != pid]
        if len(filtered) != len(rows) or os.path.exists(listeners_path(repo)):
            _write(listeners_path(repo), {"version": 1, "listeners": filtered})
        return True


def events_path(repo: str) -> str:
    return os.path.join(cache_dir(repo), "events.jsonl")


EVENTS_MAX_LINES = 1000
EVENTS_KEEP_LINES = 500


def _read_events_unlocked(path: str) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    try:
        with open(path, encoding="utf-8") as handle:
            for line in handle:
                text = line.strip()
                if not text:
                    continue
                try:
                    item = json.loads(text)
                except (ValueError, RecursionError):
                    continue
                if isinstance(item, dict) and type(item.get("seq")) is int:
                    out.append(item)
    except FileNotFoundError:
        return []
    return out


def read_events(repo: str, after_seq: int = 0) -> List[Dict[str, Any]]:
    """Read events from the local event bus with `seq > after_seq`."""
    try:
        rows = _read_events_unlocked(events_path(repo))
    except OSError:
        return []
    return [row for row in rows if row["seq"] > after_seq]


def latest_event_seq(repo: str) -> int:
    return max((row["seq"] for row in read_events(repo)), default=0)


def append_event(repo: str, event: Dict[str, Any]) -> int:
    """Return the stored event's sequence, or zero on failure."""
    seq, _ = append_events(repo, [event])
    return seq


def append_events(repo: str, events: List[Dict[str, Any]]) -> Tuple[int, int]:
    """Return (last requested sequence, number inserted), or (0, 0) on failure.

    Read and deduplicate under one lock. A whole poll is published in one
    replacement so a partial batch cannot displace unread events on retry.
    """
    if not events:
        return 0, 0
    path = events_path(repo)
    try:
        with _cache_lock(repo, "events.lock", 5.0) as acquired:
            if not acquired:
                return 0, 0
            existing = _read_events_unlocked(path)
            by_id = {row["id"]: row["seq"] for row in existing if type(row.get("id")) is int}
            seq = max((row["seq"] for row in existing), default=0)
            added = []
            for event in events:
                event_id = event.get("id")
                if type(event_id) is int and event_id > 0:
                    if event_id in by_id:
                        last = by_id[event_id]
                        continue
                    by_id[event_id] = seq + 1
                seq += 1
                last = seq
                added.append(dict(event, seq=seq))
            if added:
                _write_events(path, existing, added)
            return last, len(added)
    except OSError:
        return 0, 0


def _write_events(path: str, existing: List[Dict[str, Any]], added: List[Dict[str, Any]]) -> None:
    if len(added) == 1 and len(existing) < EVENTS_MAX_LINES:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        with os.fdopen(fd, "a", encoding="utf-8") as handle:
            compat.chmod_private(fd, path)
            handle.write(json.dumps(added[0], separators=(",", ":")) + "\n")
            handle.flush()
            os.fsync(fd)
        return

    rows = existing + added
    if len(rows) > EVENTS_MAX_LINES:
        # Preserve as much of the incoming batch as fits in the bounded log.
        keep = min(EVENTS_MAX_LINES, max(EVENTS_KEEP_LINES, len(added)))
        rows = rows[-keep:]
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), prefix=".tmp-events-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            compat.chmod_private(fd, tmp)
            for row in rows:
                handle.write(json.dumps(row, separators=(",", ":")) + "\n")
            handle.flush()
            os.fsync(fd)
        compat.atomic_replace(tmp, path)
    finally:
        with contextlib.suppress(OSError):
            os.unlink(tmp)


def poll_path(repo: str) -> str:
    return os.path.join(cache_dir(repo), "poll.json")


def _default_poll_state() -> Dict[str, Any]:
    return {
        "version": 1,
        "anchor": None,
        "coveredSince": None,
        "etag": None,
        "lastPollAt": 0.0,
        "lastCommentId": 0,
        "pollCount": 0,
        "notModifiedCount": 0,
        "etagSupported": True,
    }


def load_poll_state(repo: str) -> Dict[str, Any]:
    data = _read(poll_path(repo))
    base = _default_poll_state()
    if not isinstance(data, dict) or data.get("version") != 1:
        return base
    anchor = _timestamp(data.get("anchor"))
    etag = data.get("etag") if isinstance(data.get("etag"), str) and data.get("etag") else None
    last_poll = data.get("lastPollAt")
    last_id = data.get("lastCommentId")
    poll_count = data.get("pollCount")
    not_mod = data.get("notModifiedCount")
    etag_supported = data.get("etagSupported")
    base["anchor"] = anchor
    base["coveredSince"] = _timestamp(data.get("coveredSince"))
    base["etag"] = etag
    if isinstance(last_poll, (int, float)) and not isinstance(last_poll, bool):
        base["lastPollAt"] = float(last_poll)
    if type(last_id) is int and last_id >= 0:
        base["lastCommentId"] = last_id
    if type(poll_count) is int and poll_count >= 0:
        base["pollCount"] = poll_count
    if type(not_mod) is int and not_mod >= 0:
        base["notModifiedCount"] = not_mod
    if type(etag_supported) is bool:
        base["etagSupported"] = etag_supported
    return base


def save_poll_state(repo: str, state: Dict[str, Any]) -> None:
    clean = _default_poll_state()
    for key in clean:
        if key != "version" and key in state:
            clean[key] = state[key]
    _write(poll_path(repo), clean)


@contextlib.contextmanager
def poll_lock(repo: str, timeout_seconds: float = 0.0) -> Iterator[bool]:
    """Coalesce conditional GitHub polling across processes on this machine."""
    with _cache_lock(repo, "poll.lock", timeout_seconds) as acquired:
        yield acquired


@contextlib.contextmanager
def routing_lock(repo: str) -> Iterator[bool]:
    """Coalesce ownership refreshes without blocking the local bus or comment polls."""
    with _cache_lock(repo, "routing.lock", 0.0) as acquired:
        yield acquired


def wake_state_path(repo: str) -> str:
    return os.path.join(cache_dir(repo), "wake_state.json")


def _default_wake_state() -> Dict[str, Any]:
    return {
        "version": 1,
        "woken": {},
        "lastWakeByAgent": {},
        "lastHumanByAgent": {},
        "stopDelivered": {},
    }


def load_wake_state(repo: str) -> Dict[str, Any]:
    data = _read(wake_state_path(repo))
    base = _default_wake_state()
    if not isinstance(data, dict) or data.get("version") != 1:
        return base
    for key in ("woken", "lastWakeByAgent", "lastHumanByAgent", "stopDelivered"):
        if isinstance(data.get(key), dict):
            base[key] = dict(data[key])
    return base


def update_wake_state(repo: str, mutator: Callable[[Dict[str, Any]], Any]) -> Dict[str, Any]:
    with _cache_lock(repo, "wake_state.lock", 5.0) as acquired:
        state = load_wake_state(repo)
        if not acquired:
            return state
        mutator(state)
        state["version"] = 1
        _write(wake_state_path(repo), state)
        return state
