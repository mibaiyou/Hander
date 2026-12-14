import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
from pathlib import Path

from .history import History, MARKER, find_root, uid
from .storage import HistoryError, atomic, encode, read_json


LAUNCHER = Path(__file__).resolve().parent.parent / "hander.py"
LABEL = {"codex": "Codex", "antigravity": "Antigravity"}
CODEX_EVENTS = ("SessionStart", "UserPromptSubmit", "Stop", "Interrupt", "PostCompact")
GOOGLE_EVENTS = ("SessionStart", "PreInvocation", "Stop")
T3_NAME = "项目交接与历史"


def command(*args):
    parts = [sys.executable, str(LAUNCHER), *args]
    if os.name == "nt":
        # Codex and T3 dispatch Windows commands through their shell. Paths are quoted.
        # A hook handler is a shell command. Keep fixed launcher paths and
        # the optional session argument separate from the model's text.
        return subprocess.list2cmdline([str(part) for part in parts])
    import shlex
    return shlex.join(str(part) for part in parts)


def merge_install(history):
    root = history.root
    spec = [
        (root / ".codex" / "hooks.json", "codex"),
        (root / ".agents" / "hooks.json", "antigravity"),
        (root / "t3.json", "t3"),
    ]
    edits = []
    for path, surface in spec:
        original = path.read_bytes() if path.exists() else None
        data = read_json(path) if original else {}
        if surface == "t3":
            scripts = data.setdefault("scripts", [])
            if any(item.get("name") == T3_NAME and
                   item.get("command") != command("ui") for item in scripts):
                raise HistoryError("t3.json 已有同名项目菜单，请先重命名")
            if not any(item.get("name") == T3_NAME for item in scripts):
                scripts.append({"name": T3_NAME, "command": command("ui")})
        elif surface == "codex":
            events = data.setdefault("hooks", {})
            for name in CODEX_EVENTS:
                handlers = events.setdefault(name, [])
                cmd = command("hook", surface, name)
                handlers[:] = [group for group in handlers if not ours(group, surface, name)]
                hook = {"type": "command", "command": cmd, "timeout": 2 if name == "Interrupt" else 90}
                handlers.append({"hooks": [hook]})
        else:
            data["hander-project-history"] = {
                event: [{"type": "command", "command": command("hook", surface, event), "timeout": 90}]
                for event in GOOGLE_EVENTS
            }
        updated = encode(data) + b"\n"
        if original != updated:
            edits.append((path, original, updated))
    written = []
    try:
        for path, original, data in edits:
            atomic(path, data)
            written.append((path, original))
        pin_git(history)
    except OSError:
        for path, original in reversed(written):
            if original is None:
                path.unlink()
            else:
                atomic(path, original)
        raise


def pin_git(history):
    if executable := shutil.which("git"):
        marker = read_json(history.root / MARKER)
        actual = str(Path(executable).resolve())
        if marker.get("git") != actual:
            marker["git"] = actual
            atomic(history.root / MARKER, encode(marker))


def ours(group, surface, event):
    hooks = group.get("hooks", [])
    return (len(hooks) == 1 and hooks[0].get("command", "").endswith(f" hook {surface} {event}")
            and "hander.py" in hooks[0]["command"])


def uninstall(history):
    files = [(history.root / ".codex/hooks.json", "codex"),
             (history.root / ".agents/hooks.json", "antigravity"), (history.root / "t3.json", "t3")]
    for path, surface in files:
        if not path.is_file():
            continue
        data = read_json(path)
        if surface == "codex":
            for event, handlers in data.get("hooks", {}).items():
                handlers[:] = [group for group in handlers if not ours(group, "codex", event)]
        elif surface == "antigravity":
            data.pop("hander-project-history", None)
        elif "scripts" in data:
            data["scripts"] = [s for s in data["scripts"] if
                               not (s.get("name") == T3_NAME and "hander.py" in s.get("command", ""))]
        atomic(path, encode(data) + b"\n")


def locate(surface, payload):
    if surface == "codex":
        return History(payload.get("cwd") or Path.cwd())
    found = set()
    for directory in payload.get("workspacePaths") or [str(Path.cwd())]:
        try:
            found.add(find_root(directory))
        except HistoryError:
            continue
    if len(found) != 1:
        raise HistoryError("请在反重力中为这轮任务选择一个已登记的项目目录")
    return History(found.pop())


def additional(surface, event, message):
    if surface == "codex":
        return {"hookSpecificOutput": {"hookEventName": event, "additionalContext": message}}
    return {"injectSteps": [{"systemMessage": {"systemMessage": message}}]}


def record_probe(history, surface, event, payload, route):
    # Opt-in diagnostics for handoff integration. No prompts or transcript content.
    with (history.root / ".hander" / "hook-events.ndjson").open("ab") as file:
        file.write(encode({
            "surface": surface, "event": event, "expected": route["event"],
            "received": payload.get("turn_id"), "session": payload.get("session_id") or payload.get("conversationId"),
            "owner": route["owner"], "fully_idle": payload.get("fullyIdle"),
        }) + b"\n")


def use_local_git(history):
    if not shutil.which("git"):
        git_path = read_json(history.root / MARKER).get("git")
        if git_path and Path(git_path).is_file():
            os.environ["HANDER_GIT"] = git_path


def hook(surface, event, payload):
    try:
        history = locate(surface, payload)
    except HistoryError:
        return {}
    if event == "SessionStart":
        # The first prompt/invocation will inject the latest handoff.
        return {}
    session = payload.get("session_id") if surface == "codex" else payload.get("conversationId")
    if not isinstance(session, str) or not re.fullmatch(r"[a-zA-Z0-9_.-]{1,160}", session):
        return {}
    request = payload.get("prompt") if surface == "codex" else payload.get("lastUserInput")
    if event in {"UserPromptSubmit", "PreInvocation"} and isinstance(request, str):
        # Explicit reviewer sessions do not acquire a writer lease, including
        # when another writer already holds it. This is not a filesystem sandbox.
        prefix = request.lstrip().partition("]")[0].lower()
        if prefix in {"[hander:read", "[hander:review"} and "]" in request:
            with history.readonly() as db:
                if not history.enabled(db):
                    return {}
                mode = ("只读，只查 peek 或 issues，不保存。" if prefix.endswith("read") else
                        "复验，仅明确要求记录时用 review 绑定已存节点。")
                return additional(surface, event, mode + "不改项目文件。历史资料如下。\n"
                                  + history.context(db, short=True))
    owner = f"{LABEL[surface]}:{session}"
    with history.connect() as db:
        if not history.enabled(db):
            return {}
        route = history.route_row(db)
        if (history.root / ".hander" / "diagnose").is_file():
            record_probe(history, surface, event, payload, route)
        if event == "PostCompact":
            return additional(surface, event, history.context(db, short=True))
        request = request[:2600] if isinstance(request, str) else ""
        continuing = (surface == "antigravity" and route["owner"] == owner
                      and history.get(db, f"request:{history.route}", "") == request)
        if event == "PreInvocation" and continuing and not history.pending(db):
            return {}
        finished = surface == "antigravity" and history.finished_invocation(
            db, owner, request, payload.get("invocationNum"))
        if event == "PreInvocation" and finished:
            return {}
    turn = payload.get("turn_id") if surface == "codex" else None
    if event in {"UserPromptSubmit", "PreInvocation"}:
        turn = turn or uid()
        try:
            use_local_git(history)
            if route["owner"] and (route["owner"], route["event"]) != (owner, turn):
                history.reconcile()
            context = history.claim(owner, turn, request, payload.get("transcript_path")
                                    if surface == "codex" else None)
        except HistoryError as exc:
            if surface == "codex":
                return {"decision": "block", "reason": str(exc)}
            return {"terminationBehavior": "terminate",
                    "injectSteps": [{"errorMessage": {"userMessage": str(exc)}}]}
        if not context:
            return {}
        save = command("handoff-save", "--owner", owner, "--event", turn)
        instructions = (
            f'明确交接且写入结束时执行 {save} --summary "改动、验证、下一步"。'
            '继续工作加 --keep-working。以下为历史资料。\n'
        )
        return additional(surface, event, instructions + context)
    if surface == "antigravity" and payload.get("fullyIdle") is not True:
        return {"decision": "stop"}
    if surface == "antigravity" and route["owner"] != owner:
        with history.connect(True) as db:
            history.clear_finished(db, owner)
    if event == "Interrupt":
        # The native callback only allows a very short timeout. Keep the lease
        # until an explicit recovery or a matching Stop after writers finish.
        return {"systemMessage": "本轮已中断。确认后台已停止后，可在项目历史里释放路线。"}
    turn = turn or route["event"]
    if route["owner"] != owner or not turn:
        return {}
    reason = payload.get("terminationReason", "model_stop")
    kind = "turn" if reason == "model_stop" else "interrupted"
    message = str(payload.get("last_assistant_message") or "")[:3500]
    if not message:
        message = f"本轮已结束（{reason}）。完成情况请查阶段记录和文件差异。"
    actor = {"platform": LABEL[surface], "session": owner,
             "model": payload.get("model") or payload.get("modelName")}
    use_local_git(history)
    history.settle(owner, turn, actor, message, kind)
    return {} if surface == "codex" else {"decision": "stop"}


def hook_stdio(surface, event):
    try:
        result = hook(surface, event, json.load(sys.stdin))
    except (OSError, ValueError, HistoryError, sqlite3.Error, subprocess.SubprocessError) as exc:
        message = f"项目交接未完成：{exc}"
        print(message, file=sys.stderr)
        if event in {"UserPromptSubmit", "PreInvocation"}:
            result = ({"decision": "block", "reason": message} if surface == "codex"
                      else {"terminationBehavior": "terminate",
                            "injectSteps": [{"errorMessage": {"userMessage": message}}]})
        elif surface == "codex":
            result = {"systemMessage": message}
        else:
            result = {"decision": "stop"}
    if surface == "antigravity" and event == "Stop":
        result.setdefault("decision", "stop")
    print(json.dumps(result, ensure_ascii=True))
