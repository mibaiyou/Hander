"""Check whether the installed Codex backend discovers the project callbacks."""

import json
import subprocess
import sys
from pathlib import Path


def probe(directory, thread=None):
    process = subprocess.Popen(
        ["codex", "app-server", "--stdio", "-c", "analytics.enabled=false"],
        cwd=directory, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, encoding="utf-8",
    )

    def send(method, params=None, request_id=None):
        message = {"method": method}
        if params is not None:
            message["params"] = params
        if request_id is not None:
            message["id"] = request_id
        process.stdin.write(json.dumps(message, ensure_ascii=True) + "\n")
        process.stdin.flush()

    def receive(wanted):
        for line in process.stdout:
            message = json.loads(line)
            if message.get("id") == wanted:
                return message
        raise RuntimeError("Codex 后台程序提前退出")

    try:
        send("initialize", {"clientInfo": {"name": "hander-verifier", "version": "1"},
                            "capabilities": {"experimentalApi": True}}, 1)
        reply = receive(1)
        if "error" in reply:
            raise RuntimeError(reply["error"])
        send("initialized")
        if thread == "--skill":
            send("skills/list", {"cwds": [str(directory)], "forceReload": True}, 2)
        elif thread:
            send("thread/read", {"threadId": thread, "includeTurns": True}, 2)
        else:
            send("hooks/list", {"cwds": [str(directory)]}, 2)
        reply = receive(2)
        if thread == "--skill" and "result" in reply:
            reply = {"hander-handoff": [
                entry.get("path") for group in reply["result"]["data"] for entry in group["skills"]
                if entry.get("name") == "hander-handoff"
            ]}
        elif thread and "result" in reply:
            item = reply["result"]["thread"]
            reply = {"state": item.get("status"), "turns": [
                {
                    "state": turn.get("status"),
                    "timing": {key: turn[key] for key in ("startedAt", "completedAt", "durationMs")
                               if key in turn},
                    "items": [
                        {key: entry[key] for key in ("type", "status", "exitCode", "durationMs")
                         if key in entry}
                        for entry in turn["items"]
                    ],
                }
                for turn in item.get("turns", [])[-3:]
            ]}
        print(json.dumps(reply, ensure_ascii=True, indent=2))
    finally:
        process.terminate()
        process.wait(timeout=10)


if __name__ == "__main__":
    probe(Path(sys.argv[1]).resolve(), sys.argv[2] if len(sys.argv) > 2 else None)
