"""Claude Code CLI adapter.

Storage (v2.1.198):
  ~/.claude/projects/<encoded-cwd>/<session-uuid>.jsonl   append-only transcript
  ~/.claude/projects/<encoded-cwd>/<session-uuid>/         subagents / tool-results

Each transcript line is one JSON event with `type`, `uuid`, `timestamp`,
and (for user/assistant) a `message` with `role` + `content`.

Resume is cwd-scoped: `claude --resume <id>` only finds the session when run
from the session's original working directory, so get_cwd() is mandatory.
Headless `claude -p '<prompt>' --resume <id>` appends to the SAME transcript
(no tmux needed); the tailer picks up the new events.
"""
from __future__ import annotations

import json
import logging
import os
import re
import subprocess
import time
from typing import Any

from .base import AgentAdapter, context_limit_for
from . import live
from .. import config

log = logging.getLogger(__name__)

CLAUDE_BIN = os.environ.get("COPILOT_BRIDGE_CLAUDE_BIN", "/usr/bin/claude")
CLAUDE_HOME = os.path.expanduser(os.environ.get("CLAUDE_HOME", "~/.claude"))
PROJECTS_DIR = os.path.join(CLAUDE_HOME, "projects")
RESUME_TIMEOUT = int(os.environ.get("COPILOT_BRIDGE_RESUME_TIMEOUT", "600"))

# Skip these transcript event types (not conversation content).
_SKIP_TYPES = frozenset({
    "mode", "permission-mode", "ai-title", "last-prompt", "attachment",
    "file-history-snapshot", "queue-operation", "custom-title", "agent-name",
})

MAX_CONTENT_LEN = 4000
TRUNCATE_HEAD = 3800
ONLINE_RECENT_SEC = 60  # a session is "online" if its transcript was appended within this
# Orphan-proc fallback only applies to sessions active within this window —
# an old session in a long-deleted cwd is not the live renamed one, and
# linking it would falsely mark it online.
ORPHAN_RECENT_SEC = 300


def _truncate(text: str) -> str:
    text = text.replace("\x00", "")
    if len(text) <= MAX_CONTENT_LEN:
        return text
    return text[:TRUNCATE_HEAD] + "\n…[truncated]"


# Avg bytes per token of text in a request body (CJK-heavy sessions), same
# constant as the CLI statusline's bodybytes.mjs estimator.
BYTES_PER_TOKEN = 5


def _count_blobs(obj: Any, acc: list[int]) -> None:
    """Recursively sum base64 source.data lengths (images/PDFs) in an event."""
    if isinstance(obj, list):
        for v in obj:
            _count_blobs(v, acc)
    elif isinstance(obj, dict):
        src = obj.get("source")
        if (isinstance(src, dict) and src.get("type") == "base64"
                and isinstance(src.get("data"), str)):
            acc[0] += len(src["data"])
            return
        for v in obj.values():
            _count_blobs(v, acc)


def _body_blob_bytes(path: str, session_id: str) -> int | None:
    """Base64 image/PDF bytes still in the session's *active* context.

    Scans the transcript incrementally (offset/bytes/inode cached per session
    under the bridge state dir) and resets the accumulator at a compaction
    summary — everything before it drops out of the next request. Mirrors
    ~/.claude/bodybytes.mjs used by the CLI statusline's 📦 indicator."""
    try:
        st = os.stat(path)
    except OSError:
        return None
    cache_dir = os.path.join(os.path.dirname(config.BRIDGE_STATE_DB), "bodybytes")
    cache_path = os.path.join(cache_dir, f"{session_id}.json")
    offset, acc = 0, 0
    try:
        with open(cache_path, "r", encoding="utf-8") as fh:
            c = json.load(fh)
        if (c.get("ino") == st.st_ino and isinstance(c.get("offset"), int)
                and 0 <= c["offset"] <= st.st_size):
            offset, acc = c["offset"], int(c.get("bytes") or 0)
    except Exception:
        pass
    try:
        with open(path, "rb") as fh:
            fh.seek(offset)
            chunk = fh.read()
    except OSError:
        return None
    end = chunk.rfind(b"\n")  # only complete lines
    if end < 0:
        return acc
    for line in chunk[:end + 1].decode("utf-8", "replace").splitlines():
        if '"isCompactSummary"' in line:
            try:
                if json.loads(line).get("isCompactSummary") is True:
                    acc = 0
            except json.JSONDecodeError:
                pass
        elif '"base64"' in line:
            try:
                a = [0]
                _count_blobs(json.loads(line), a)
                acc += a[0]
            except json.JSONDecodeError:
                pass
    offset += end + 1
    try:
        os.makedirs(cache_dir, exist_ok=True)
        tmp = cache_path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump({"offset": offset, "bytes": acc, "ino": st.st_ino}, fh)
        os.replace(tmp, cache_path)
    except OSError:
        pass
    return acc


def _short_args(args: Any, limit: int = 200) -> str:
    s = json.dumps(args, ensure_ascii=False) if not isinstance(args, str) else args
    if len(s) > limit:
        s = s[:limit] + "…"
    return s


def _decode_cwd_from_dirname(enc: str) -> str:
    """Best-effort decode of the encoded project dir name back to a cwd.
    Claude encodes cwd as: leading '/' dropped, '/' -> '-', other chars kept.
    So '/a/b' -> '-a-b'. Reverse: '-' -> '/'. (Chars like '@' '.' are kept as-is
    in v2.1.198, unlike older versions that stripped them.)"""
    if not enc.startswith("-"):
        return enc
    return "/" + enc[1:].replace("-", "/")


def _last_markers(fpath: str) -> tuple[str | None, str | None, str | None]:
    """Grep the transcript for the last custom-title, ai-title and
    continued-in marker. Returns (custom_title, ai_title, continued_into).
    continued_into is the successor session id when Claude Code compacted
    this session into a new one (the old transcript then ends here).
    grep is cheap even on large files."""
    import subprocess
    custom: str | None = None
    ai: str | None = None
    cont: str | None = None
    try:
        out = subprocess.run(
            ["grep", "-E", '"(customTitle|aiTitle|continuedInSessionId)"', fpath],
            capture_output=True, text=True, timeout=10,
        ).stdout
    except Exception:
        return (None, None, None)
    for line in out.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            ev = json.loads(line)
        except json.JSONDecodeError:
            continue
        if ev.get("type") == "custom-title" and ev.get("customTitle"):
            custom = ev["customTitle"]
        elif ev.get("type") == "ai-title" and ev.get("aiTitle"):
            ai = ev["aiTitle"]
        elif ev.get("type") == "continued-in" and ev.get("continuedInSessionId"):
            cont = ev["continuedInSessionId"]
    return (custom, ai, cont)


def _last_cwd(fpath: str) -> str | None:
    """The last `cwd` value written to the transcript. A session resumed after
    a cwd rename has old cwd values in its earlier events and the current cwd
    in the later ones, so the head's cwd is stale — only the last one is the
    live cwd the CLI is actually running in now."""
    import subprocess
    last: str | None = None
    try:
        out = subprocess.run(
            ["grep", "-a", '"cwd"', fpath],
            capture_output=True, text=True, timeout=10,
        ).stdout
    except Exception:
        return None
    for line in out.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            ev = json.loads(line)
        except json.JSONDecodeError:
            continue
        if ev.get("cwd"):
            last = ev["cwd"]
    return last
# ---- exact live-proc ↔ session pairing ------------------------------------
# Claude Code keeps two ids per running instance:
#   sessionId  — the conversation/transcript id (top-level on every event,
#                = the .jsonl filename)
#   session_id — the *runtime* id of the process instance currently writing
#                (nested field on user/assistant events; bumps on
#                compact/continue/resume). The same runtime id appears in the
#                process' open fd  /tmp/claude-*/<project>/<runtime-id>/tasks.
# Matching transcript -> runtime id -> pid therefore pins the exact process,
# unlike cwd matching which collapses multiple procs in one cwd to a single
# pid and misattributes sessions after compaction (the "live tmux session
# shows dead in the UI" bug).
_RUNTIME_FD_RE = re.compile(
    r"^/tmp/claude-[^/]+/[^/]+/([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})/")
_RUNTIME_CACHE: tuple[float, dict[str, int]] = (0.0, {})
_RUNTIME_CACHE_TTL = 5.0
_TAIL_BYTES = 64 * 1024


def _runtime_pid_map() -> dict[str, int]:
    """{runtime_id: pid} for interactive claude procs, from their open
    /tmp/claude-*/<project>/<runtime-id>/tasks fd (held from shortly after
    process start). Cached 5s."""
    global _RUNTIME_CACHE
    now = time.time()
    if now - _RUNTIME_CACHE[0] < _RUNTIME_CACHE_TTL:
        return _RUNTIME_CACHE[1]
    out: dict[str, int] = {}
    for pid in live.interactive_pids("claude"):
        try:
            fds = os.listdir(f"/proc/{pid}/fd")
        except OSError:
            continue
        for fd in fds:
            try:
                target = os.readlink(f"/proc/{pid}/fd/{fd}")
            except OSError:
                continue
            m = _RUNTIME_FD_RE.match(target)
            if m:
                out[m.group(1)] = pid
                break
    _RUNTIME_CACHE = (now, out)
    return out


def _last_runtime_id(path: str) -> str | None:
    """Runtime id of the most recent writer of this transcript: the top-level
    session_id field on the last event carrying one. Reads only the file tail.
    (JSON-parsed top-level only — the id also appears in message content,
    which must not be mistaken for the field.)"""
    try:
        with open(path, "rb") as fh:
            fh.seek(0, os.SEEK_END)
            size = fh.tell()
            fh.seek(max(0, size - _TAIL_BYTES))
            tail = fh.read().decode("utf-8", "replace")
    except OSError:
        return None
    for line in reversed(tail.splitlines()):
        line = line.strip()
        if not line or '"session_id"' not in line:
            continue
        try:
            ev = json.loads(line)
        except json.JSONDecodeError:
            continue  # partial first line of the tail window
        rid = ev.get("session_id")
        if isinstance(rid, str) and len(rid) == 36:
            return rid
    return None





class ClaudeAdapter(AgentAdapter):
    key = "claude"
    label = "Claude"

    def __init__(self) -> None:
        # sid -> {path, cwd, title, mtime, size}; refreshed lazily.
        self._scan_cache: dict[str, dict[str, Any]] = {}
        self._scan_ts: float = 0.0

    # ---- scan -------------------------------------------------------------

    def _scan(self, force: bool = False) -> dict[str, dict[str, Any]]:
        """Walk ~/.claude/projects/*/*.jsonl and build a sid→meta map.
        Cached for 30s unless forced. Only re-parses files that changed mtime/size."""
        now = time.time()
        if not force and self._scan_cache and (now - self._scan_ts) < 30:
            return self._scan_cache

        out: dict[str, dict[str, Any]] = {}
        if not os.path.isdir(PROJECTS_DIR):
            self._scan_cache = out
            self._scan_ts = now
            return out

        for proj in os.listdir(PROJECTS_DIR):
            pdir = os.path.join(PROJECTS_DIR, proj)
            if not os.path.isdir(pdir):
                continue
            for fn in os.listdir(pdir):
                if not fn.endswith(".jsonl"):
                    continue
                fpath = os.path.join(pdir, fn)
                if not os.path.isfile(fpath):
                    continue
                sid = fn[:-len(".jsonl")]
                try:
                    st = os.stat(fpath)
                except OSError:
                    continue
                # The same session id can appear in multiple project dirs when
                # the cwd was renamed (the old transcript stays behind in the
                # old encoded dir; the CLI appends to the new one). Keep the
                # most-recently-modified transcript — that is the file the CLI
                # is actively writing, so the tailer follows live turns and the
                # title reflects the current title events.
                prior = out.get(sid)
                if prior and prior.get("mtime", 0) > st.st_mtime:
                    continue
                cached = self._scan_cache.get(sid)
                if (cached and cached.get("size") == st.st_size
                        and cached.get("mtime") == st.st_mtime):
                    out[sid] = cached
                    continue
                meta = self._parse_meta(fpath, proj)
                meta["path"] = fpath
                meta["mtime"] = st.st_mtime
                meta["size"] = st.st_size
                out[sid] = meta

        # drop sessions that disappeared
        self._scan_cache = out
        self._scan_ts = now
        return out

    def _parse_meta(self, fpath: str, proj_enc: str) -> dict[str, Any]:
        """Extract cwd + title. cwd is the LAST one written (a renamed-cwd
        session has stale cwds in its head); title prefers the user's
        custom-title (manual rename), then ai-title, then first real user msg.
        Titles can appear anywhere in the file, so we grep for the last of each."""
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
                    if (first_user is None and ev.get("type") == "user"
                            and isinstance(ev.get("message"), dict)):
                        c = ev["message"].get("content")
                        if (isinstance(c, str) and c.strip()
                                and not c.strip().startswith("<system-reminder>")):
                            first_user = c.strip()
        except OSError as exc:
            log.warning("failed to read %s: %s", fpath, exc)

        custom_title, ai_title, continued_into = _last_markers(fpath)
        title = custom_title or ai_title or (first_user or "")[:80] or None
        cwd = _last_cwd(fpath) or _decode_cwd_from_dirname(proj_enc)
        return {"cwd": cwd, "title": title, "continued_into": continued_into,
                "runtime_id": _last_runtime_id(fpath)}

    # ---- injection / rename ------------------------------------------------

    def set_title(self, session_id: str, name: str) -> bool:
        """Append a custom-title event so the CLI picks up the new name on its
        next resume/open. Append-only (same model as the tailer reads)."""
        self._scan(force=True)  # fresh path lookup (cache may have evicted sid)
        path = self.events_path(session_id)
        if not path:
            return False
        import datetime as _dt
        ts = _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
        event = {
            "type": "custom-title",
            "customTitle": name,
            "sessionId": session_id,
            "timestamp": ts,
        }
        try:
            with open(path, "a", encoding="utf-8") as fh:
                fh.write(json.dumps(event, ensure_ascii=False) + "\n")
            return True
        except OSError as exc:
            log.error("claude set_title failed for %s: %s", session_id, exc)
            return False

    def get_context(self, session_id: str) -> dict[str, Any] | None:
        """Current context = latest assistant turn's input tokens (input +
        cache_creation + cache_read). Limit from the model map. Also estimates
        the next request's body size in bytes (base64 blobs in the active
        context + ~BYTES_PER_TOKEN per token) — APIs like Bailian cap the
        request body, so the app shows 📦 used/limit next to ctx."""
        path = self.events_path(session_id)
        if not path or not os.path.exists(path):
            return None
        try:
            out = subprocess.run(["grep", "-F", '"usage"', "--", path],
                                 capture_output=True, text=True, timeout=10).stdout
        except Exception:
            return None
        lines = [l for l in out.splitlines() if l.strip()]
        if not lines:
            return None
        try:
            ev = json.loads(lines[-1])
        except json.JSONDecodeError:
            return None
        msg = ev.get("message") or {}
        u = msg.get("usage") or {}
        used = ((u.get("input_tokens") or 0)
                + (u.get("cache_creation_input_tokens") or 0)
                + (u.get("cache_read_input_tokens") or 0))
        model = msg.get("model")
        blob = _body_blob_bytes(path, session_id)
        body_bytes = None if blob is None else blob + (used or 0) * BYTES_PER_TOKEN
        return {"used": used, "limit": context_limit_for(model), "model": model,
                "body_bytes": body_bytes}

    # ---- indexing ---------------------------------------------------------

    def list_sessions(self) -> list[dict[str, Any]]:
        scan = self._scan()
        now = time.time()
        out: list[dict[str, Any]] = []
        for sid, m in scan.items():
            mtime = m.get("mtime", 0)
            # Real live-process check first (an idle or long-running turn won't
            # append to the transcript within the 60s mtime window, so mtime
            # alone would mark a live session dead). Falls back to mtime
            # recency for sessions whose proc we can't pin down.
            pid = self._find_live_pid(m)
            online = bool(pid) or (now - mtime) < ONLINE_RECENT_SEC
            out.append({
                "id": sid,
                "cwd": m.get("cwd"),
                "summary": m.get("title"),
                "events_path": m["path"],
                "updated_at": _mtime_iso(mtime),
                "online": online,
                "pid": pid,
                # Set when Claude Code compacted this session into a successor;
                # the indexer archives such rows (see indexer.index()).
                "continued_into": m.get("continued_into"),
            })
        return out

    def is_online(self, session_id: str) -> bool:
        m = self._scan().get(session_id)
        if not m:
            return False
        # "Live" iff an interactive claude process is running this session
        # (matched by real cwd + newest .jsonl in the project dir). Falls back
        # to mtime recency only as a last resort.
        if self._find_live_pid(m):
            return True
        return (time.time() - m.get("mtime", 0)) < ONLINE_RECENT_SEC

    def _find_live_pid(self, m: dict[str, Any]) -> int | None:
        """The interactive claude pid running this session, or None.

        Primary match (exact): every user/assistant event in the transcript
        carries the writing process' runtime id (top-level session_id), and
        that process holds /tmp/claude-*/<project>/<runtime-id>/tasks open —
        so transcript runtime id -> pid pins the exact process even when
        several claude procs share one cwd, and survives compact/continue.

        Secondary match (heuristic, older CLIs / missing fd): a live proc
        whose cwd == the session's recorded cwd, AND this transcript is the
        newest .jsonl in its project dir.

        Fallback for renamed cwds: if the recorded cwd no longer exists (the
        dir was renamed while the session was live), find an "orphan" live claude
        proc — one whose cwd matches NO session's recorded cwd. A renamed-cwd
        session's proc now runs in the new (unrecorded) cwd, so it shows up as
        an orphan. Link them 1:1 (only when there's exactly one orphan)."""
        rid = m.get("runtime_id")
        if rid:
            pid = _runtime_pid_map().get(rid)
            if pid:
                return pid
        path = m.get("path", "")
        cwd = m.get("cwd")
        pid = _find_live_claude_pid(path, cwd)
        if pid:
            return pid
        # stale cwd (dir renamed/deleted) → orphan-proc fallback, but only for
        # sessions active within ORPHAN_RECENT_SEC — an old session in a
        # long-deleted cwd is not the live renamed one and must not inherit
        # the orphan pid (it would be a false positive).
        if cwd and not os.path.exists(cwd):
            if time.time() - m.get("mtime", 0) < ORPHAN_RECENT_SEC:
                return self._orphan_live_pid()
        return None

    def _orphan_live_pid(self) -> int | None:
        """A live claude proc whose cwd matches no session's recorded cwd (i.e.
        the dir was renamed). Only returns a pid when exactly one orphan exists
        (ambiguous otherwise)."""
        proc_cwds = live.live_cwd_map("claude")  # {realpath(cwd): pid}
        if not proc_cwds:
            return None
        recorded: set[str] = set()
        for s in self._scan().values():
            c = s.get("cwd")
            if c:
                try:
                    recorded.add(os.path.realpath(c))
                except OSError:
                    pass
        orphans = [pid for cwd, pid in proc_cwds.items() if cwd not in recorded]
        if len(orphans) == 1:
            log.info("claude: one orphan live proc (renamed cwd) -> %s", orphans[0])
            return orphans[0]
        return None

    def get_cwd(self, session_id: str) -> str | None:
        m = self._scan(force=True).get(session_id)
        return m.get("cwd") if m else None

    def live_pane(self, session_id: str) -> str | None:
        m = self._scan().get(session_id) or {}
        pid = self._find_live_pid(m)
        return live.tmux_pane_for_pid(pid) if pid else None

    # ---- tailing ----------------------------------------------------------

    def discover_tail_ids(self) -> list[str]:
        return sorted(self._scan().keys())

    def events_path(self, session_id: str) -> str:
        m = self._scan().get(session_id)
        return m["path"] if m else ""

    def map_event(self, event: dict[str, Any], ctx: dict[str, Any]) -> list[tuple[str, str]]:
        etype = event.get("type", "")
        if etype in _SKIP_TYPES:
            return []
        msg = event.get("message")
        if not isinstance(msg, dict):
            return []

        # --- user ---
        if etype == "user":
            content = msg.get("content")
            if isinstance(content, str):
                txt = content.strip()
                # Skip Claude-injected <system-reminder> annotations
                # (e.g. "The user named this session ..."). Not real user input.
                if not txt or txt.startswith("<system-reminder>"):
                    return []
                return [("user", _truncate(txt))]
            if isinstance(content, list):
                # tool_result blocks
                lines = []
                for block in content:
                    if not isinstance(block, dict):
                        continue
                    if block.get("type") == "tool_result":
                        r = block.get("content", "")
                        if isinstance(r, list):
                            r = " ".join(b.get("text", "") for b in r if isinstance(b, dict))
                        lines.append(f"🔧 result: {_short_args(r, 300)}")
                return [("tool", _truncate("\n".join(lines)))] if lines else []
            return []

        # --- assistant ---
        if etype == "assistant":
            content = msg.get("content")
            if not isinstance(content, list):
                return []
            # One event may carry text + tool_use blocks; emit a row per block
            # (the frontend folds 'tool' rows into the process block, the last
            # text row surfaces as the final answer).
            rows: list[tuple[str, str]] = []
            for block in content:
                if not isinstance(block, dict):
                    continue
                bt = block.get("type")
                if bt == "text" and block.get("text"):
                    rows.append(("assistant", _truncate(block["text"])))
                elif bt == "tool_use":
                    name = block.get("name", "?")
                    rows.append(("tool", _truncate(f"🔧 {name}({_short_args(block.get('input', ''), 200)})")))
                # thinking: skip (internal reasoning, large)
            return rows

        if etype == "system":
            content = msg.get("content") or event.get("content")
            if isinstance(content, str) and content.strip():
                return [("system", _truncate(content))]
            return []

        return []

    def event_ts(self, event: dict[str, Any]) -> str:
        return event.get("timestamp", "")

    def stable_key(self, session_id: str, event: dict[str, Any]) -> str:
        # Claude events carry their own uuid; namespace with the agent key so
        # ids never collide with Copilot's (different hash input).
        uid = event.get("uuid") or f"ts:{event.get('timestamp', '')}"
        return f"claude\x1f{session_id}\x1f{uid}"

    def is_turn_complete(self, event: dict[str, Any]) -> bool:
        # An assistant event whose message.stop_reason is end_turn (or
        # stop_sequence) marks the turn boundary — the agent yielded to the
        # user. tool_use means the turn continues (a tool is about to run).
        if event.get("type") != "assistant":
            return False
        msg = event.get("message") or {}
        return msg.get("stop_reason") in ("end_turn", "stop_sequence")

    # ---- injection --------------------------------------------------------

    def resume_offline(self, session_id: str, content: str, cwd: str) -> str:
        cmd = [
            CLAUDE_BIN, "-p", content,
            "--resume", session_id,
            "--dangerously-skip-permissions",
            "--output-format", "text",
        ]
        # IS_SANDBOX=1 lets root use --dangerously-skip-permissions (the root
        # guard exists to protect CI; here it's the user's own dev box and
        # injection is gated by the Feishu sender allowlist).
        env = dict(os.environ)
        env["IS_SANDBOX"] = "1"
        log.info("claude offline resume: session=%s cwd=%s", session_id, cwd)
        try:
            p = subprocess.run(
                cmd, cwd=cwd, capture_output=True, text=True,
                timeout=RESUME_TIMEOUT, stdin=subprocess.DEVNULL, env=env,
            )
        except subprocess.TimeoutExpired:
            log.error("claude resume timeout for session %s", session_id)
            return f"timeout: resume exceeded {RESUME_TIMEOUT}s"
        if p.returncode != 0:
            err = (p.stderr or "(no stderr)")[:500]
            log.error("claude resume failed for %s: rc=%s %s", session_id, p.returncode, err)
            return f"error: rc={p.returncode} stderr={err}"
        out = (p.stdout or "").strip()
        return f"completed: {len(out)} chars of output"

    def inject_online(self, session_id: str, content: str) -> str:
        # Live route: find the interactive claude process running this session
        # and type the message into its tmux pane (true live sync — the running
        # CLI processes it, answer streams in the terminal AND appends to the
        # transcript for the tailer/page). Falls back to headless resume if no
        # live process / not in tmux.
        path = self.events_path(session_id)
        m = self._scan().get(session_id) or {}
        pid = self._find_live_pid(m)
        if pid:
            pane = live.tmux_pane_for_pid(pid)
            if pane:
                if live.tmux_send_text(pane, content):
                    return f"sent to tmux pane {pane} (live claude pid {pid})"
                log.warning("claude %s: tmux send failed, falling back to headless", session_id)
            else:
                log.info("claude %s live (pid %s) but not in a tmux pane; headless resume",
                         session_id, pid)
        cwd = self.get_cwd(session_id) or os.path.expanduser("~")
        return self.resume_offline(session_id, content, cwd)


def _mtime_iso(mtime: float) -> str:
    if not mtime:
        return ""
    import datetime as _dt
    return _dt.datetime.fromtimestamp(mtime, _dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# ---------------------------------------------------------------------------
# Live-session detection (claude-specific disambiguation on top of live.py).
# Claude doesn't keep the transcript fd open or put the sessionId in env, so we
# match by cwd + the transcript being the newest .jsonl in its project dir.
# ---------------------------------------------------------------------------

def _newest_jsonl_in(sdir: str) -> str | None:
    """The most-recently-modified .jsonl in a project dir (the active one)."""
    try:
        files = [os.path.join(sdir, f) for f in os.listdir(sdir) if f.endswith('.jsonl')]
    except OSError:
        return None
    if not files:
        return None
    return max(files, key=lambda p: os.path.getmtime(p))


def _find_live_claude_pid(path: str, cwd: str | None) -> int | None:
    """The interactive claude pid running this session, or None.

    Match: an interactive claude process whose cwd == this session's cwd, AND
    this transcript is the newest .jsonl in its project dir (else another
    session in the same cwd is the active one and we must not hijack its pane).
    The real cwd comes from the transcript's own `cwd` field (the encoded dir
    name is lossy to decode)."""
    if not path or not cwd:
        return None
    sdir = os.path.dirname(path)
    newest = _newest_jsonl_in(sdir)
    if not newest:
        return None
    try:
        if os.path.realpath(path) != os.path.realpath(newest):
            return None
    except OSError:
        return None
    return live.find_live_pid_for_cwd('claude', cwd)


