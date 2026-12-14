import json
import os
import re
from datetime import datetime, timedelta
from pathlib import Path
from uuid import UUID


LOG_TAIL = 4 * 1024 * 1024
BACKGROUND = re.compile(r"process (?:still )?running with session id|"
                        r'"session_id"\s*:\s*(?:\\?"?)\d+|'
                        r"Command running in background", re.I)


def sessions_root():
    local_home = Path(os.getenv("CODEX_HOME") or Path.home() / ".codex")
    return (local_home / "sessions").resolve()


def transcript_path(value):
    if not isinstance(value, str) or not value:
        return None
    path = Path(value)
    # Use the original native-session copy. Never read a workspace-supplied log.
    if not path.is_absolute() or path.suffix.lower() != ".jsonl":
        return None
    path = path.resolve()
    if not path.is_relative_to(sessions_root()):
        return None
    return path


def recent_transcripts(session_id, turn_id):
    # Older clients and already-open turns may not supply transcript_path.
    try:
        if not re.fullmatch(r"[0-9a-fA-F-]{36}", session_id):
            return
        clock = UUID(turn_id)
        if clock.version != 7:
            return
        day = datetime.fromtimestamp((clock.int >> 80) / 1000).date()
        root = sessions_root()
        for delta in (0, -1, 1):
            date = day + timedelta(days=delta)
            directory = root.joinpath(*date.strftime("%Y/%m/%d").split("/"))
            yield from directory.glob(f"rollout-*{session_id}*.jsonl")
    except (OSError, ValueError, OverflowError):
        return


def completed_summary(path, root, session_id, turn_id):
    """Require exact terminal evidence for the recorded owner and round."""
    path = transcript_path(path)
    if not path or not turn_id:
        return None
    try:
        with path.open("rb") as stream:
            initial = json.loads(stream.readline(1024 * 1024))
            meta = initial["payload"]
            if (initial["type"] != "session_meta" or meta["id"] != session_id
                    or Path(meta["cwd"]).resolve() != root):
                return None
            length = stream.seek(0, 2)
            offset = max(0, length - LOG_TAIL)
            stream.seek(offset)
            if offset:
                stream.readline()
            records = stream.read(LOG_TAIL)
    except (OSError, ValueError, KeyError, TypeError):
        return None
    started = False
    summary = None
    for line in records.splitlines():
        try:
            row = json.loads(line)
        except ValueError:
            return None
        payload = row.get("payload", {})
        name = payload.get("type")
        if row.get("type") == "event_msg":
            event_turn = payload.get("turn_id")
            if name == "task_started":
                started = event_turn == turn_id
                summary = None
            elif name == "turn_aborted" and event_turn == turn_id:
                return None
            elif started and name == "task_complete" and event_turn == turn_id:
                summary = str(payload.get("last_agent_message") or "")[:3500]
        if started and name in {"function_call_output", "custom_tool_call_output",
                                "exec_command_end"} and BACKGROUND.search(
                                    json.dumps(payload, ensure_ascii=False)):
            return None
    if summary is not None:
        return summary or "Codex 已完成本轮，按客户端完成记录补存。"
    return None
