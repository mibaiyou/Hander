import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from hander import adapters, transfer
from hander.history import History
from hander.storage import HistoryError, git, read_json


LAUNCHER = Path(__file__).resolve().parents[1] / "hander.py"


class ProjectTest(unittest.TestCase):
    def setUp(self):
        scratch = Path(__file__).resolve().parents[1] / ".test-data"
        scratch.mkdir(exist_ok=True)
        temporary = tempfile.TemporaryDirectory(dir=scratch)
        self.addCleanup(temporary.cleanup)
        self.dir = Path(temporary.name)
        self.root = self.dir / "项目"
        self.root.mkdir()
        state = patch.dict(os.environ, {"HANDER_STATE": str(self.dir / "state")})
        state.start()
        self.addCleanup(state.stop)
        git(self.root, "init", "-q")
        (self.root / ".gitignore").write_text("ignored.txt\n")
        (self.root / "work.txt").write_text("start")
        (self.root / "ignored.txt").write_text("local")
        git(self.root, "add", ".gitignore", "work.txt")
        git(self.root, "-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "-qm", "base")
        self.history = History.initialize(self.root, "主线")
        self.history.configure(True)

    def call_hook(self, platform, event, payload, env=None):
        run = subprocess.run([sys.executable, str(LAUNCHER), "hook", platform, event],
                             cwd=self.root, input=json.dumps(payload).encode(), capture_output=True, env=env)
        self.assertEqual(run.returncode, 0, run.stderr.decode(errors="replace"))
        self.assertEqual(run.stderr, b"", run.stderr.decode(errors="replace"))
        return json.loads(run.stdout)

    def test_alternating_open_clients_and_fork(self):
        codex = {"cwd": str(self.root), "session_id": "A", "turn_id": "t1",
                 "prompt": "Keep the original import constraint"}
        anti = {"workspacePaths": [str(self.root)], "conversationId": "B", "fullyIdle": True}
        self.assertIn("additionalContext", self.call_hook("codex", "UserPromptSubmit", codex)["hookSpecificOutput"])
        self.assertIn("terminationBehavior", self.call_hook("antigravity", "PreInvocation", anti))
        (self.root / "work.txt").write_text("A work")
        (self.root / "new.txt").write_text("A untracked")
        git(self.root, "add", "work.txt")
        staged = git(self.root, "diff", "--cached", "--binary").stdout
        status, first = self.history.verify("Codex:A", [sys.executable, "-c", "print('12 passed')"], 10)
        self.assertEqual(status, 0)
        self.call_hook("codex", "Stop", {**codex, "last_assistant_message": "this duplicates the stage"})
        self.call_hook("codex", "Stop", codex)
        self.assertEqual(len(self.history.status()["nodes"]), 2)
        self.assertEqual(git(self.root, "diff", "--cached", "--binary").stdout, staged)
        handoff = self.call_hook("antigravity", "PreInvocation", anti)
        self.assertIn(first, json.dumps(handoff))
        self.assertIn("Keep the original import constraint", json.dumps(handoff))
        self.assertEqual(self.call_hook("antigravity", "PreInvocation", anti), {})
        (self.root / "work.txt").write_text("B later experiment")
        self.call_hook("antigravity", "Stop", {**anti, "fullyIdle": False})
        self.assertEqual(self.history.status()["route"]["owner"], "Antigravity:B")
        self.call_hook("antigravity", "Stop", anti)
        self.assertIsNone(self.history.status()["route"]["owner"])
        next_prompt = self.call_hook("codex", "UserPromptSubmit", {**codex, "turn_id": "t2"})
        self.assertIn("Antigravity", json.dumps(next_prompt))
        self.history.release()
        child_path = self.dir / "路线甲"
        child = self.history.fork(first, child_path, "新方向")
        (child.root / "ignored.txt").write_text("child local")
        self.assertEqual((child.root / "work.txt").read_text(), "A work")
        self.assertEqual((child.root / "new.txt").read_text(), "A untracked")
        self.assertEqual((self.root / "work.txt").read_text(), "B later experiment")
        self.assertEqual(self.history.fork(first, child_path, "新方向").route, child.route)
        with child.connect() as db:
            self.assertNotIn("Antigravity", child.context(db))
        adapters.merge_install(child)
        self.assertIn("scripts", read_json(child.root / "t3.json"))
        restored, rescue = self.history.restore(first)
        self.assertEqual((self.root / "work.txt").read_text(), "A work")
        with self.history.connect() as db:
            self.assertEqual(self.history.node(db, restored)["recovered_from"], first)
            self.assertEqual(self.history.node(db, rescue)["kind"], "rescue")

    def test_pause_even_during_active_turn(self):
        actor = {"cwd": str(self.root), "session_id": "A", "turn_id": "t1"}
        self.call_hook("codex", "UserPromptSubmit", actor)
        self.history.configure(False)
        (self.root / "work.txt").write_text("private")
        count = len(self.history.status()["nodes"])
        before = (self.root / ".hander/HANDOFF.md").read_bytes()
        self.call_hook("codex", "Stop", actor)
        self.assertEqual(self.call_hook("codex", "UserPromptSubmit", actor), {})
        self.assertEqual(len(self.history.status()["nodes"]), count)
        self.assertEqual((self.root / ".hander/HANDOFF.md").read_bytes(), before)
        self.history.configure(True)
        self.call_hook("codex", "Stop", actor)
        self.assertEqual(len(self.history.status()["nodes"]), count + 1)
        self.assertEqual(self.history.status()["nodes"][0]["kind"], "baseline")

    def test_archive_and_offline_trip(self):
        nas = self.dir / "fake-f"
        nas.mkdir()
        transfer.set_archive(self.history, nas)
        baseline = self.history.status()["route"]["tip"]
        (self.root / "work.txt").write_text("new result")
        self.history.checkpoint(kind="stage", actor={"platform": "本机"}, summary="新版", explicit=True)
        count, freed = transfer.archive(self.history, keep=1, evict=True)
        self.assertEqual(count, 2)
        self.assertGreater(freed, 0)
        offline = self.dir / "offline"
        nas.rename(offline)
        with self.assertRaises(HistoryError):
            transfer.export(self.history, baseline, self.dir / "unavailable.zip")
        offline.rename(nas)
        package = self.dir / "trip.zip"
        transfer.export(self.history, baseline, package)
        nas.rename(offline)
        with patch.dict(os.environ, {"HANDER_STATE": str(self.dir / "laptop") }):
            received = transfer.import_pack(package, self.dir / "laptop-project", "外出")
            self.assertEqual((received.root / "work.txt").read_text(), "start")
            received.configure(True)
            (received.root / "work.txt").write_text("laptop edits")
            end = received.checkpoint(kind="stage", actor={"platform": "本机"},
                                      summary="外出续作", explicit=True)
            returning = self.dir / "return.zip"
            transfer.export(received, end, returning)
        returned = transfer.import_pack(returning, self.dir / "return-project", "外出返回")
        self.assertEqual((returned.root / "work.txt").read_text(), "laptop edits")
        self.assertEqual((self.root / "work.txt").read_text(), "new result")
        self.assertEqual(len(self.history.status()["routes"]), 2)

    def test_install_preserves_existing_hooks(self):
        existing = self.root / ".codex/hooks.json"
        existing.parent.mkdir()
        existing.write_text('{"hooks":{"Stop":[{"hooks":[{"type":"command","command":"echo custom"}]}]}}')
        for _ in range(2):
            adapters.merge_install(self.history)
        self.assertEqual(len(read_json(existing)["hooks"]["Stop"]), 2)
        adapters.uninstall(self.history)
        self.assertEqual(read_json(existing)["hooks"]["Stop"][0]["hooks"][0]["command"], "echo custom")

    def test_stop_with_restricted_search_path(self):
        adapters.merge_install(self.history)
        actor = {"cwd": str(self.root), "session_id": "A", "turn_id": "scheduled"}
        self.call_hook("codex", "UserPromptSubmit", actor)
        (self.root / "work.txt").write_text("done")
        env = os.environ.copy()
        env["PATH"] = ""
        self.call_hook("codex", "Stop", actor, env=env)
        self.assertIsNone(self.history.status()["route"]["owner"])
        self.assertEqual(self.history.status()["nodes"][0]["kind"], "turn")

    def test_ownership_failure_can_be_retried_for_registered_route(self):
        actor = {"workspacePaths": [str(self.root)], "conversationId": "B", "fullyIdle": True}
        safe_config = git(self.root, "config", "--get-all", "safe.directory", check=False).stdout
        self.call_hook("antigravity", "PreInvocation", actor)
        (self.root / "work.txt").write_text("completed across clients")
        env = {**os.environ, "GIT_TEST_ASSUME_DIFFERENT_OWNER": "1"}

        def invoke(*args, payload=None):
            return subprocess.run([sys.executable, str(LAUNCHER), *args], cwd=self.root, env=env,
                                  input=json.dumps(payload) if payload else None,
                                  capture_output=True, encoding="utf-8")

        failed = invoke("hook", "antigravity", "Stop", payload=actor)
        self.assertIn("dubious ownership", failed.stderr)
        snapshot = self.history.status()
        self.assertEqual(snapshot["route"]["owner"], "Antigravity:B")
        self.assertEqual(len(snapshot["nodes"]), 1)
        self.assertIn("dubious ownership", snapshot.get("pending", {}).get("error", ""))
        granted = invoke("trust-git")
        self.assertEqual(granted.returncode, 0, granted.stderr)
        process = subprocess.Popen(
            [sys.executable, str(LAUNCHER), "ui", "--no-browser"], cwd=self.root, env=env,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
        try:
            url = process.stdout.readline().decode().strip()
            with urlopen(url, timeout=5) as response:
                self.assertIn("补存成果并交接", response.read().decode())
            route = snapshot["route"]
            body = urlencode({"action": "recover", "confirmed": "yes",
                              "owner": route["owner"], "event": route["event"]}).encode()
            req = Request(url, data=body, headers={"Origin": url.rsplit("/", 2)[0]})
            with urlopen(req, timeout=5) as response:
                self.assertIn("路线已交出", response.read().decode())
        finally:
            process.terminate()
            process.communicate(timeout=5)
        snap = self.history.status()
        self.assertIsNone(snap["route"]["owner"])
        self.assertIsNone(snap["pending"])
        self.assertEqual(snap["nodes"][0]["actor"]["session"], "Antigravity:B")
        self.assertEqual(len(snap["nodes"]), 2)
        self.assertEqual(git(self.root, "config", "--get-all", "safe.directory",
                             check=False).stdout, safe_config)
        other = self.dir / "other"
        other.mkdir()
        git(other, "init", "-q")
        with patch.dict(os.environ, {"GIT_TEST_ASSUME_DIFFERENT_OWNER": "1"}):
            with self.assertRaisesRegex(HistoryError, "dubious ownership"):
                git(other, "ls-files")

    def test_finish_hands_over_without_waiting_for_stop(self):
        actor = {"cwd": str(self.root), "session_id": "A", "turn_id": "no-stop"}
        self.call_hook("codex", "UserPromptSubmit", actor)
        (self.root / "work.txt").write_text("ready")
        result = subprocess.run(
            [sys.executable, str(LAUNCHER), "save", "--owner", "Codex:A",
             "--finish", "--summary", "completed A"], cwd=self.root, capture_output=True)
        self.assertEqual(result.returncode, 0, result.stderr.decode(errors="replace"))
        self.assertIsNone(self.history.status()["route"]["owner"])
        anti = {"workspacePaths": [str(self.root)], "conversationId": "B"}
        self.assertIn("completed A", json.dumps(self.call_hook("antigravity", "PreInvocation", anti)))
        self.call_hook("codex", "Stop", actor)
        self.assertEqual(self.history.status()["route"]["owner"], "Antigravity:B")

    def test_handoff_save_bootstraps_git_and_releases_by_default(self):
        root = self.dir / "新项目"
        root.mkdir()
        git(root, "init", "-q")
        (root / "note.txt").write_text("work")
        run = subprocess.run([sys.executable, str(LAUNCHER), "handoff-save",
                              "--summary", "first handoff"], cwd=root, capture_output=True)
        self.assertEqual(run.returncode, 0, run.stderr.decode(errors="replace"))
        started = History(root)
        self.assertTrue(started.status()["enabled"])
        self.assertIsNone(started.status()["route"]["owner"])
        self.assertIn("first handoff", (root / ".hander/HANDOFF.md").read_text(encoding="utf-8"))
        self.assertIn("Stop", read_json(root / ".codex/hooks.json")["hooks"])
        self.assertIn("hander-project-history", read_json(root / ".agents/hooks.json"))

    def test_codex_missing_stop_releases_after_exact_terminal_record(self):
        workspace_log = self.dir / "sessions"
        workspace_log.mkdir()
        path = workspace_log / "turn.jsonl"
        rows = [{"type": "session_meta", "payload": {"id": "A", "cwd": str(self.root)}}]

        def event(name, turn, **fields):
            rows.append({"type": "event_msg", "payload": {"type": name, "turn_id": turn, **fields}})
            path.write_text("\n".join(json.dumps(row) for row in rows) + "\n", encoding="utf-8")

        codex = {"cwd": str(self.root), "session_id": "A", "turn_id": "t1",
                 "transcript_path": str(path)}
        anti = {"workspacePaths": [str(self.root)], "conversationId": "B", "invocationNum": 0}
        event("task_started", "t1")
        with patch("hander.codex_completion.sessions_root", return_value=workspace_log):
            adapters.hook("codex", "UserPromptSubmit", codex)
            (self.root / "work.txt").write_text("completed without a Stop callback")
            event("task_complete", "wrong")
            refused = adapters.hook("antigravity", "PreInvocation", anti)
            self.assertEqual(refused["terminationBehavior"], "terminate")
            rows.append({"type": "response_item", "payload": {
                "type": "custom_tool_call_output", "output": "Process running with session ID 23",
            }})
            event("task_complete", "t1", last_agent_message="finished, continue with B")
            refused = adapters.hook("antigravity", "PreInvocation", anti)
            self.assertEqual(refused["terminationBehavior"], "terminate")
            rows[-2:] = []
            event("task_complete", "t1", last_agent_message="finished, continue with B")
            result = adapters.hook("antigravity", "PreInvocation", anti)
            self.assertIn("finished, continue with B", json.dumps(result))
            status = self.history.status()
            self.assertEqual(status["route"]["owner"], "Antigravity:B")
            self.assertEqual(status["nodes"][0]["event"], "t1")
            adapters.hook("codex", "Stop", codex)
            self.assertEqual(self.history.status()["route"]["owner"], "Antigravity:B")

    def test_handoff_does_not_reacquire_antigravity_route_for_final_reply(self):
        anti = {"workspacePaths": [str(self.root)], "conversationId": "B",
                "lastUserInput": "做好交接", "invocationNum": 0}
        self.call_hook("antigravity", "PreInvocation", anti)
        event = self.history.status()["route"]["event"]
        command = [sys.executable, str(LAUNCHER), "handoff-save", "--summary", "Antigravity handoff",
                   "--owner", "Antigravity:B", "--event", event]
        run = subprocess.run(command, cwd=self.root, capture_output=True)
        self.assertEqual(run.returncode, 0, run.stderr.decode(errors="replace"))
        retry = subprocess.run(command, cwd=self.root, capture_output=True)
        self.assertEqual(retry.returncode, 0, retry.stderr.decode(errors="replace"))
        self.assertEqual(run.stdout, retry.stdout)
        self.assertEqual(self.call_hook("antigravity", "PreInvocation", {**anti, "invocationNum": 2}), {})
        self.assertIsNone(self.history.status()["route"]["owner"])
        codex = {"cwd": str(self.root), "session_id": "A", "turn_id": "t2"}
        self.call_hook("codex", "UserPromptSubmit", codex)
        self.assertEqual(self.call_hook("antigravity", "PreInvocation", {**anti, "invocationNum": 3}), {})
        self.call_hook("antigravity", "Stop", {**anti, "fullyIdle": True})
        self.assertEqual(self.history.status()["route"]["owner"], "Codex:A")

    def test_ui_and_cli(self):
        def invoke(*args):
            return subprocess.run([sys.executable, str(LAUNCHER), *args], cwd=self.root,
                                  capture_output=True, encoding="utf-8")
        output = invoke("verify", "--", sys.executable, "-c", "print('failed'); raise SystemExit(4)")
        self.assertEqual(output.returncode, 4, output.stderr)
        node = json.loads(output.stdout)["checkpoint"]
        self.assertEqual(invoke("evidence", node, "0").stdout.strip(), "failed")
        process = subprocess.Popen([sys.executable, str(LAUNCHER), "ui", "--no-browser"],
                                   cwd=self.root, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        try:
            url = process.stdout.readline().decode().strip()
            with urlopen(url + f"?node={node}", timeout=5) as response:
                body = response.read().decode()
            self.assertIn("失败", body)
            self.assertIn("从此处试新方向", body)
            origin = url.rsplit("/", 2)[0]
            with urlopen(Request(url, data=b"action=toggle", headers={"Origin": origin}), timeout=5) as response:
                self.assertIn("只聊天", response.read().decode())
        finally:
            process.terminate()
            process.communicate(timeout=5)


if __name__ == "__main__":
    unittest.main()
