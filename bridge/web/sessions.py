"""Session discovery runs independently of reads on the selected transcript."""
import json
import logging
import os
import threading
import time

from ..agents import AGENTS, get_adapter
from ..redact import redact_text

log = logging.getLogger(__name__)
WINDOW = 128 * 1024


class Catalog:
    def __init__(self):
        self.lock = threading.Lock()
        self.rows = {}
        self.ready = set()
        self.errors = {}
        self.commands = {}

    def start(self):
        for adapter in AGENTS:
            threading.Thread(target=self.refresh, args=(adapter,), daemon=True).start()

    def refresh(self, adapter):
        try:
            initial = adapter.initial_sessions()
            with self.lock:
                self.rows[adapter.key] = {row["id"]: row for row in initial}
        except Exception:
            log.exception("Initial session lookup failed for %s", adapter.key)
        while True:
            try:
                rows = adapter.list_sessions()
                ids = {r["id"] for r in rows}
                visible = {}
                for row in rows:
                    if row.get("is_internal") or row.get("continued_into") in ids:
                        continue
                    visible[row["id"]] = row
                with self.lock:
                    self.rows[adapter.key] = visible
                    self.ready.add(adapter.key)
                    self.errors.pop(adapter.key, None)
            except Exception:
                log.exception("Session discovery failed for %s", adapter.key)
                with self.lock:
                    self.errors[adapter.key] = "刷新失败，将自动重试"
            time.sleep(10)

    def listing(self):
        with self.lock:
            result = []
            for agent, rows in self.rows.items():
                for row in rows.values():
                    result.append({
                        "id": row["id"], "agent": agent, "title": redact_text(row.get("summary")),
                        "cwd": redact_text(row.get("cwd")), "updated": row.get("updated_at"),
                        "online": row.get("online", False),
                    })
            return {"sessions": sorted(result, key=lambda r: (r["online"], r["updated"] or ""), reverse=True),
                    "ready": sorted(self.ready), "errors": dict(self.errors)}

    def lookup(self, agent, sid):
        with self.lock:
            return self.rows.get(agent, {}).get(sid)

    def command_status(self, agent, sid):
        with self.lock:
            return self.commands.get((agent, sid))

    def submit(self, agent, row, text, request_id):
        key = agent, row["id"]
        with self.lock:
            previous = self.commands.get(key)
            if previous and previous["id"] == request_id:
                return previous
            if previous and previous["state"] == "running":
                raise BlockingIOError
            status = {"id": request_id, "state": "running", "message": "正在发送到 CLI…"}
            self.commands[key] = status
        threading.Thread(target=self._deliver, args=(key, row, text, request_id), daemon=True).start()
        return status

    def _deliver(self, key, row, text, request_id):
        agent, sid = key
        try:
            adapter = get_adapter(agent)
            if not os.path.isfile(row["events_path"]):
                raise FileNotFoundError
            if adapter.is_online(sid):
                result = adapter.inject_online(sid, text)
            else:
                result = adapter.resume_offline(sid, text, row.get("cwd") or os.path.expanduser("~"))
            success = result.startswith(("sent to ", "completed:"))
            message = "已发送到终端" if result.startswith("sent to ") else "指令已执行"
            if not success:
                message = redact_text(result[:500])
        except Exception:
            log.exception("Failed to deliver to %s session %s", agent, sid)
            success, message = False, "发送失败，请检查 notebook 的 CLI 或日志"
        with self.lock:
            self.commands[key] = {"id": request_id, "state": "done" if success else "failed", "message": message}


def line_start(file, pos):
    """Find the JSONL record containing pos without loading the entire file."""
    while pos:
        start = max(0, pos - 8192)
        file.seek(start)
        newline = file.read(pos - start).rfind(b"\n")
        if newline >= 0:
            return start + newline + 1
        pos = start
    return 0


def read_page(adapter, path, after=None, before=None, identity=None):
    """Byte cursors end on record boundaries. An unfinished record waits for the next poll."""
    with open(path, "rb") as file:
        st = os.fstat(file.fileno())
        version = f"{st.st_dev}-{st.st_ino}"
        reset = identity != version or any(p > st.st_size for p in (after, before) if p is not None)
        if reset:
            after = before = None
        end = st.st_size if before is None else before
        start = after if after is not None else line_start(file, max(0, end - WINDOW))
        file.seek(start)
        if after is not None:
            end = min(end, after + WINDOW)
        ctx = adapter.new_ctx()
        events = []
        cursor = start
        while file.tell() < end:
            line = file.readline()
            if not line.endswith(b"\n"):
                break
            cursor = file.tell()
            try:
                event = json.loads(line)
            except (ValueError, UnicodeError):
                continue
            if not isinstance(event, dict):
                continue
            for role, body in adapter.map_event(event, ctx):
                events.append({"role": role, "body": redact_text(body), "ts": adapter.event_ts(event)})
            if adapter.is_turn_complete(event):
                events.append({"role": "system", "body": "本轮已结束", "ts": adapter.event_ts(event)})
        return {"events": events, "after": cursor, "before": start, "identity": version,
                "reset": reset, "more": cursor < st.st_size and cursor >= end}
