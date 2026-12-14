"""Compare actual hook payloads without any model, network or user sessions."""
import json
import os
from pathlib import Path
import sys
import tempfile
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from hander.adapters import hook
from hander.history import History
from hander.storage import git


def sample(root, size):
    root.mkdir()
    git(root, "init", "-q")
    (root / "hello.py").write_text("print('ok')")
    h = History.initialize(root, "Demo")
    h.configure(True)
    for i in range(2):
        who = f"Codex:author{i}"
        request = "对照验收清单检查新版本。" * size
        summary = "已修复预设切换，单测通过，待真实设备确认。" * size
        h.claim(who, str(i), request)
        h.checkpoint(kind="stage", actor={"platform": "Codex"}, owner=who, event=str(i),
                     explicit=True, release=True, summary=summary)
    data = hook("codex", "UserPromptSubmit",
                dict(cwd=str(root), session_id="reader", turn_id="read1", prompt="接着做"))
    content = data["hookSpecificOutput"]["additionalContext"]
    result = {"characters": len(content), "utf8_bytes": len(content.encode())}
    if "--tokens" in sys.argv:
        # Optional. Use only with a locally provisioned tokenizer and cached encoding.
        import tiktoken
        result["o200k_tokens"] = len(tiktoken.get_encoding("o200k_base").encode_ordinary(content))
    return result


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as folder:
        base = Path(folder)
        with patch.dict(os.environ, {"HANDER_STATE": str(base / "state")}):
            print(json.dumps({name: sample(base / name, n) for name, n in
                              [("simple", 1), ("long", 65)]}, indent=2))
