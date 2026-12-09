"""Codex CLI (codex-cli 0.116.0) adapter.

Storage:
  ~/.codex/sessions/YYYY/MM/DD/rollout-<ts>-<session-uuid>.jsonl
Each line: {"timestamp","type","payload"}. The first line is `session_meta`
with payload.id (session UUID) and payload.cwd. Conversation content lives in
`response_item` lines (payload.type = message/function_call/...).

Inject:
  headless: `codex exec resume <id> <prompt> --dangerously-bypass-approvals-and-sandbox
            --skip-git-repo-check` (appends to the same rollout file).
  live (tmux): send-keys into the running `codex resume` pane.
"""
from __future__ import annotations

import glob
import hashlib
import json
import logging
import os
import re
import sqlite3
import subprocess
import time
from contextlib import closing
from pathlib import Path
from typing import Any

from .base import AgentAdapter, context_limit_for
from . import live

log = logging.getLogger(__name__)

CODEX_BIN = os.environ.get("COPILOT_BRIDGE_CODEX_BIN", "codex")
CODEX_HOME = os.path.expanduser(os.environ.get("CODEX_HOME", "~/.codex"))
SESSIONS_DIR = os.path.join(CODEX_HOME, "sessions")
SESSION_INDEX = os.path.join(CODEX_HOME, "session_index.jsonl")
RESUME_TIMEOUT = int(os.environ.get("COPILOT_BRIDGE_RESUME_TIMEOUT", "600"))
# Codex's default keymap (codex-rs/tui/src/keymap.rs): composer.submit is bound
# to plain Enter, and editor.insert_newline is bound to Ctrl+J (among others).
# So `Enter` submits the draft and `C-j` inserts a newline — the opposite of
# what a terminal convention might suggest. Sending C-j as the "submit" key
# just inserts a newline and the message never sends.
CODEX_SUBMIT_KEY = os.environ.get("COPILOT_BRIDGE_CODEX_SUBMIT_KEY", "Enter")
CODEX_NEWLINE_KEY = os.environ.get("COPILOT_BRIDGE_CODEX_NEWLINE_KEY", "C-j")

MAX_CONTENT_LEN = 4000
TRUNCATE_HEAD = 3800
ONLINE_RECENT_SEC = 60


def _is_internal_session(meta: dict[str, Any]) -> bool:
    source = meta.get("source")
    if isinstance(source, dict) and ("subagent" in source or "internal" in source):
        return True
    if meta.get("thread_source") in ("subagent", "guardian_review", "memory_consolidation"):
        return True

    # The mining and BEV reviewers start a fresh ordinary exec in a Python
    # TemporaryDirectory for each attempt. It has no parent-thread marker.
    cwd = meta.get("cwd")
    return (source == "exec" and isinstance(cwd, str)
            and re.fullmatch(r"/tmp/(?:mining-review|cue-bev)-[a-z0-9_]{8}/?", cwd) is not None)


def _indexed_review_sessions(since: int) -> dict[str, tuple[str, str, str, int]] | None:
    """Use the optional local Codex index to avoid opening every review transcript."""
    db = Path(CODEX_HOME, "state_5.sqlite").absolute()
    try:
        with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True, timeout=1)) as conn:
            # A sequential pass avoids random reads on the first large network-volume scan.
            table = "threads" if since else "threads NOT INDEXED"
            rows = conn.execute(
                f"SELECT rollout_path, id, cwd, substr(title, 1, 80), updated_at FROM {table} "
                "WHERE updated_at >= ? AND +source = 'exec' "
                "AND (cwd GLOB '/tmp/mining-review-*' OR cwd GLOB '/tmp/cue-bev-*')",
                (since,),
            )
            return {path: (sid, cwd, title, updated) for path, sid, cwd, title, updated in rows
                    if _is_internal_session({"source": "exec", "cwd": cwd})}
    except sqlite3.Error:
        # Older installs or a busy index: session_meta remains authoritative.
        return None


def _truncate(text: str) -> str:
    text = text.replace("\x00", "")
    if len(text) <= MAX_CONTENT_LEN:
        return text
    return text[:TRUNCATE_HEAD] + "\n…[truncated]"


def _short_args(args: Any, limit: int = 200) -> str:
    s = json.dumps(args, ensure_ascii=False) if not isinstance(args, str) else args
    if len(s) > limit:
        s = s[:limit] + "…"
    return s


def _mtime_iso(mtime: float) -> str:
    if not mtime:
        return ""
    import datetime as _dt
    return _dt.datetime.fromtimestamp(mtime, _dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _now_iso_ns() -> str:
    import datetime as _dt
    return _dt.datetime.now(_dt.timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")


def _read_session_index() -> dict[str, dict[str, Any]]:
    rows: dict[str, dict[str, Any]] = {}
    try:
        with open(SESSION_INDEX, "r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    row = json.loads(line)
                except json.JSONDecodeError:
                    continue
                sid = row.get("id") or row.get("session_id")
                if sid:
                    rows[str(sid)] = row
    except FileNotFoundError:
        pass
    except OSError as exc:
        log.warning("failed to read codex session index %s: %s", SESSION_INDEX, exc)
    return rows


def _thread_name(row: dict[str, Any] | None) -> str | None:
    if not row:
        return None
    name = row.get("thread_name") or row.get("name") or row.get("title")
    if isinstance(name, str) and name.strip():
        return name.strip()
    return None


def _write_session_index_title(session_id: str, name: str) -> bool:
    rows: list[dict[str, Any]] = []
    found = False
    try:
        with open(SESSION_INDEX, "r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    row = json.loads(line)
                except json.JSONDecodeError:
                    continue
                sid = row.get("id") or row.get("session_id")
                if sid == session_id:
                    row["id"] = session_id
                    row["thread_name"] = name
                    row["updated_at"] = _now_iso_ns()
                    found = True
                rows.append(row)
    except FileNotFoundError:
        pass
    except OSError as exc:
        log.warning("failed to read codex session index for update: %s", exc)
        return False

    if not found:
        rows.append({"id": session_id, "thread_name": name, "updated_at": _now_iso_ns()})

    tmp = f"{SESSION_INDEX}.tmp"
    try:
        os.makedirs(os.path.dirname(SESSION_INDEX), exist_ok=True)
        with open(tmp, "w", encoding="utf-8") as fh:
            for row in rows:
                fh.write(json.dumps(row, ensure_ascii=False, separators=(",", ":")) + "\n")
        os.replace(tmp, SESSION_INDEX)
        return True
    except OSError as exc:
        log.error("codex set_title failed for %s: %s", session_id, exc)
        try:
            os.unlink(tmp)
        except OSError:
            pass
        return False


class CodexAdapter(AgentAdapter):
    key = "codex"
    label = "Codex"

    def __init__(self) -> None:
        self._scan_cache: dict[str, dict[str, Any]] = {}
        self._cwd_newest: dict[str, str] = {}  # realpath(cwd) -> newest sid
        self._scan_ts: float = 0.0
        self._review_index: dict[str, tuple[str, str, str, int]] = {}
        self._review_index_since = 0

    # ---- scan -------------------------------------------------------------

    def _scan(self, force: bool = False) -> dict[str, dict[str, Any]]:
        now = time.time()
        if not force and self._scan_cache and (now - self._scan_ts) < 30:
            return self._scan_cache

        out: dict[str, dict[str, Any]] = {}
        cwd_newest: dict[str, str] = {}
        session_index = _read_session_index()
        # Query only changed rows after startup. Old rollout paths remain stable.
        updates = _indexed_review_sessions(self._review_index_since)
        if updates is not None:
            self._review_index.update(updates)
            self._review_index_since = int(now) - 1
        files = glob.glob(os.path.join(SESSIONS_DIR, "*", "*", "*", "*.jsonl"))
        for fpath in files:
            review = self._review_index.get(fpath)
            if review:
                sid, cwd, title, updated = review
                out[sid] = {"cwd": cwd, "title": _thread_name(session_index.get(sid)) or title,
                            "is_internal": True, "path": fpath, "mtime": updated}
                continue
            try:
                st = os.stat(fpath)
            except OSError:
                continue
            # parse session_meta (first line) for id + cwd; cheap title from
            # the first real user message in the head.
            cached = self._scan_cache.get(_sid_from_path(fpath))
            sid = None
            meta = None
            # We need the sid to key the cache; read first line.
            try:
                with open(fpath, "r", encoding="utf-8", errors="replace") as fh:
                    first = fh.readline().strip()
            except OSError:
                continue
            try:
                ev = json.loads(first)
            except json.JSONDecodeError:
                continue
            payload = ev.get("payload") or {}
            sid = payload.get("id")
            if not sid:
                continue
            cached = self._scan_cache.get(sid)
            idx_title = _thread_name(session_index.get(sid))
            if (cached and cached.get("size") == st.st_size
                    and cached.get("mtime") == st.st_mtime):
                meta = dict(cached)
                if idx_title:
                    meta["title"] = idx_title
                out[sid] = meta
            else:
                meta = self._parse_meta(fpath, payload)
                if idx_title:
                    meta["title"] = idx_title
                meta["path"] = fpath
                meta["mtime"] = st.st_mtime
                meta["size"] = st.st_size
                out[sid] = meta
            # track newest session per cwd (for live disambiguation)
            cwd = out[sid].get("cwd")
            if cwd:
                try:
                    key = os.path.realpath(cwd)
                except OSError:
                    continue
                cur = cwd_newest.get(key)
                if cur is None or out[sid]["mtime"] > out.get(cur, {}).get("mtime", 0):
                    cwd_newest[key] = sid

        self._scan_cache = out
        self._cwd_newest = cwd_newest
        self._scan_ts = time.time()
        return out

    def _parse_meta(self, fpath: str, meta_payload: dict[str, Any]) -> dict[str, Any]:
        cwd = meta_payload.get("cwd")
        title: str | None = None
        first_user: str | None = None
        try:
            with open(fpath, "r", encoding="utf-8", errors="replace") as fh:
                for _ in range(2000):
                    line = fh.readline()
                    if not line:
                        break
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        ev = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if ev.get("type") != "response_item":
                        continue
                    p = ev.get("payload") or {}
                    if not isinstance(p, dict):
                        continue
                    pt = p.get("type")
                    role = p.get("role")
                    if pt in ("message", "user_message", "agent_message") and role in ("user", None):
                        text = _first_text(p.get("content"))
                        if text and not text.startswith("<environment_context>") \
                                and not text.startswith("<permissions") \
                                and not text.startswith("<user_instructions"):
                            first_user = text.strip()
                            break
        except OSError as exc:
            log.warning("failed to read %s: %s", fpath, exc)
        title = (first_user or "")[:80] or None
        return {"cwd": cwd, "title": title, "is_internal": _is_internal_session(meta_payload)}

    # ---- indexing ---------------------------------------------------------

    def initial_sessions(self) -> list[dict[str, Any]]:
        """Make interactive sessions available while the full filesystem scan runs."""
        db = Path(CODEX_HOME, "state_5.sqlite").absolute()
        root = Path(SESSIONS_DIR).resolve()
        titles = _read_session_index()
        try:
            with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True, timeout=1)) as conn:
                rows = conn.execute(
                    "SELECT id, rollout_path, cwd, substr(title, 1, 80), updated_at FROM threads "
                    "WHERE archived=0 AND source IN ('cli','vscode') "
                    "AND coalesce(thread_source,'') NOT IN ('subagent','guardian_review','memory_consolidation') "
                    "ORDER BY updated_at DESC LIMIT 40"
                ).fetchall()
        except sqlite3.Error:
            return []
        result = []
        for sid, path, cwd, title, updated in rows:
            if not path:
                continue
            transcript = Path(path).resolve()
            if transcript.is_relative_to(root) and transcript.is_file():
                result.append({"id": sid, "cwd": cwd, "summary": _thread_name(titles.get(sid)) or title,
                               "events_path": str(transcript), "updated_at": _mtime_iso(updated),
                               "online": time.time() - updated < ONLINE_RECENT_SEC})
        return result

    def list_sessions(self) -> list[dict[str, Any]]:
        scan = self._scan()
        now = time.time()
        out: list[dict[str, Any]] = []
        for sid, m in scan.items():
            mtime = m.get("mtime", 0)
            online = not m["is_internal"] and self._is_live(sid, m)
            out.append({
                "id": sid,
                "cwd": m.get("cwd"),
                "summary": m.get("title"),
                "events_path": m["path"],
                "is_internal": m["is_internal"],
                "updated_at": _mtime_iso(mtime),
                "online": online or (now - mtime) < ONLINE_RECENT_SEC,
                "pid": None,
            })
        return out

    def _is_live(self, session_id: str, m: dict[str, Any]) -> bool:
        """Live iff an interactive codex proc runs with cwd == this session's
        cwd AND this session is the newest one with that cwd (else another
        session in the same cwd is the active one)."""
        cwd = m.get("cwd")
        if not cwd:
            return False
        try:
            key = os.path.realpath(cwd)
        except OSError:
            return False
        if self._cwd_newest.get(key) != session_id:
            return False
        return live.find_live_pid_for_cwd("codex", cwd) is not None

    def is_online(self, session_id: str) -> bool:
        m = self._scan().get(session_id)
        if not m:
            return False
        if self._is_live(session_id, m):
            return True
        return (time.time() - m.get("mtime", 0)) < ONLINE_RECENT_SEC

    def get_cwd(self, session_id: str) -> str | None:
        m = self._scan(force=True).get(session_id)
        return m.get("cwd") if m else None

    def live_pane(self, session_id: str) -> str | None:
        m = self._scan().get(session_id) or {}
        if not self._is_live(session_id, m):
            return None
        pid = live.find_live_pid_for_cwd("codex", m.get("cwd"))
        return live.tmux_pane_for_pid(pid) if pid else None

    # ---- tailing ----------------------------------------------------------

    def discover_tail_ids(self) -> list[str]:
        return sorted(self._scan().keys())

    def events_path(self, session_id: str) -> str:
        m = self._scan().get(session_id)
        return m["path"] if m else ""

    def new_ctx(self) -> dict[str, Any]:
        return {}

    def map_event(self, event: dict[str, Any], ctx: dict[str, Any]) -> list[tuple[str, str]]:
        etype = event.get("type")
        if etype != "response_item":
            return []  # session_meta / event_msg / turn_context -> skip
        p = event.get("payload")
        if not isinstance(p, dict):
            return []
        pt = p.get("type")

        if pt == "message":
            role = p.get("role")
            text = _first_text(p.get("content"))
            if not text:
                return []
            if role == "user":
                # Skip codex-injected metadata wrappers.
                stripped = text.strip()
                if stripped.startswith("<environment_context>") \
                        or stripped.startswith("<permissions") \
                        or stripped.startswith("<user_instructions"):
                    return []
                return [("user", _truncate(text))]
            if role == "assistant":
                return [("assistant", _truncate(text))]
            return []  # developer / system -> skip

        if pt in ("user_message", "agent_message"):
            text = _first_text(p.get("content")) or str(p.get("content", ""))
            role = "user" if pt == "user_message" else "assistant"
            return [(role, _truncate(text))] if text else []

        if pt in ("function_call", "local_shell_call", "custom_tool_call"):
            name = p.get("name") or pt
            args = p.get("arguments") or p.get("action") or p.get("input") or ""
            return [("tool", _truncate(f"🔧 {name}({_short_args(args, 200)})"))]

        if pt in ("function_call_output", "local_shell_call_output", "custom_tool_call_output"):
            out = p.get("output")
            if isinstance(out, dict):
                out = out.get("content") or out
            return [("tool", _truncate(f"🔧 result: {_short_args(out, 300)}"))]

        # reasoning / token_count / others -> skip
        return []

    def event_ts(self, event: dict[str, Any]) -> str:
        return event.get("timestamp", "")

    def stable_key(self, session_id: str, event: dict[str, Any]) -> str:
        # Codex events have no stable id field; use timestamp + payload type +
        # role + a short payload hash to disambiguate same-timestamp events.
        p = event.get("payload") if isinstance(event.get("payload"), dict) else {}
        phash = hashlib.blake2b(
            json.dumps(p, sort_keys=True, ensure_ascii=False).encode("utf-8"),
            digest_size=8,
        ).hexdigest()
        return f"codex\x1f{session_id}\x1f{event.get('timestamp', '')}\x1f{p.get('type', '')}\x1f{p.get('role', '')}\x1f{phash}"

    def is_turn_complete(self, event: dict[str, Any]) -> bool:
        # Codex has NO per-turn end event (turn_context only marks a turn
        # *start*). The only explicit "agent done" signals are task_complete
        # (agent declared the whole task finished) and turn_aborted. Mid-
        # conversation turns have no marker, so the page falls back to its
        # idle-settled heuristic for those.
        if event.get("type") != "event_msg":
            return False
        p = event.get("payload") or {}
        return p.get("type") in ("task_complete", "turn_aborted")

    # ---- injection --------------------------------------------------------

    def resume_offline(self, session_id: str, content: str, cwd: str) -> str:
        cmd = [
            CODEX_BIN, "exec", "resume", session_id, content,
            "--dangerously-bypass-approvals-and-sandbox",
            "--skip-git-repo-check",
        ]
        log.info("codex offline resume: session=%s cwd=%s", session_id, cwd)
        try:
            p = subprocess.run(
                cmd, cwd=cwd, capture_output=True, text=True,
                timeout=RESUME_TIMEOUT, stdin=subprocess.DEVNULL,
            )
        except subprocess.TimeoutExpired:
            log.error("codex resume timeout for session %s", session_id)
            return f"timeout: resume exceeded {RESUME_TIMEOUT}s"
        if p.returncode != 0:
            err = (p.stderr or "(no stderr)")[:500]
            log.error("codex resume failed for %s: rc=%s %s", session_id, p.returncode, err)
            return f"error: rc={p.returncode} stderr={err}"
        out = (p.stdout or "").strip()
        return f"completed: {len(out)} chars of output"

    def inject_online(self, session_id: str, content: str) -> str:
        m = self._scan().get(session_id) or {}
        pid = live.find_live_pid_for_cwd("codex", m.get("cwd")) if self._is_live(session_id, m) else None
        if pid:
            pane = live.tmux_pane_for_pid(pid)
            if pane:
                if live.tmux_send_text(pane, content,
                                       submit_key=CODEX_SUBMIT_KEY,
                                       newline_key=CODEX_NEWLINE_KEY,
                                       verify=True):
                    return f"sent to tmux pane {pane} (live codex pid {pid})"
                log.warning("codex %s: tmux send failed, falling back to headless", session_id)
            else:
                log.info("codex %s live (pid %s) but not in a tmux pane; headless resume",
                         session_id, pid)
        cwd = self.get_cwd(session_id) or os.path.expanduser("~")
        return self.resume_offline(session_id, content, cwd)

    def set_title(self, session_id: str, name: str) -> bool:
        ok = _write_session_index_title(session_id, name)
        if ok:
            self._scan(force=True)
        return ok

    def get_context(self, session_id: str) -> dict[str, Any] | None:
        """used = latest token_count.info.last_token_usage.input_tokens (the
        full input context for the last turn; cached_input_tokens is a subset,
        NOT additive). limit = info.model_context_window (same event)."""
        meta = self._scan_cache.get(session_id) or self._scan().get(session_id) or {}
        path = meta.get("path")
        if not path or not os.path.exists(path):
            return None
        info = None
        limit = None
        try:
            # token_count events with non-null info contain total_token_usage
            out = subprocess.run(["grep", "-F", "total_token_usage", "--", path],
                                 capture_output=True, text=True, timeout=10).stdout
            lines = [l for l in out.splitlines() if l.strip()]
            if lines:
                ev = json.loads(lines[-1])
                p = ev.get("payload") or {}
                info = p.get("info") or {}
        except Exception:
            pass
        used = None
        if info:
            last = info.get("last_token_usage") or {}
            used = last.get("input_tokens")
            limit = info.get("model_context_window") or limit
        # Fall back to task_started for the limit if not in token_count.
        if limit is None:
            try:
                out = subprocess.run(["grep", "-F", "model_context_window", "--", path],
                                     capture_output=True, text=True, timeout=10).stdout
                lines = [l for l in out.splitlines() if l.strip()]
                if lines:
                    ev = json.loads(lines[-1])
                    p = ev.get("payload") or {}
                    limit = p.get("model_context_window")
            except Exception:
                pass
        if used is None and limit is None:
            return None
        return {"used": used, "limit": limit, "model": None}


def _sid_from_path(fpath: str) -> str:
    """Best-effort sid from filename (fallback; the authoritative id is in
    session_meta, read separately)."""
    base = os.path.basename(fpath)
    # rollout-<ts>-<uuid>.jsonl
    parts = base.rsplit("-", 1)
    if len(parts) == 2 and parts[1].endswith(".jsonl"):
        return parts[1][:-len(".jsonl")]
    return base


def _first_text(content: Any) -> str:
    """Extract the first text block from a codex message content list."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        for block in content:
            if isinstance(block, dict):
                t = block.get("text")
                if t:
                    return t
    return ""
