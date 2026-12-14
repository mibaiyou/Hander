import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from hander import adapters, overview, storage, transfer, ui
from hander.history import History
from hander.storage import git
from tools.install_skill import install

ROOT = Path(__file__).resolve().parents[1]


class WorkflowTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        state = patch.dict(os.environ, {"HANDER_STATE": str(self.tmp / "storage")})
        state.start()
        self.addCleanup(state.stop)
        self.root = self.tmp / "workspace" / "A 项目"
        self.h = self.make(self.root)

    def make(self, root):
        root.mkdir(parents=True)
        git(root, "init", "-q")
        (root / "work").write_text("original")
        (root / ".gitignore").write_text("ignored\n")
        h = History.initialize(root, root.name)
        h.configure(True)
        return h

    def cli(self, *args, ok=True):
        out = subprocess.run([sys.executable, "-B", str(ROOT / "hander.py"), *args],
                             capture_output=True, encoding="utf8", cwd=self.root)
        self.assertEqual(out.returncode == 0, ok, out.stderr + out.stdout)
        return out.stdout if ok else out.stderr

    def save(self, *args):
        return json.loads(self.cli("handoff-save", "--summary", "完成", "--json", *args))

    def review(self, node, *args, check="failed", ok=True):
        raw = self.cli("review", "--node", node, "--summary", "验收", "--by", "Reviewer",
                       "--proof", "实机复验", "--check", check, "--json", *args, ok=ok)
        return json.loads(raw) if ok else raw

    def test_read_only_never_reconciles_while_another_session_owns(self):
        self.h.claim("Codex:developer", "t1", "private active request")
        paths = (self.h.database, self.root / ".hander/HANDOFF.md")
        before = [(p.stat().st_mtime_ns, p.read_bytes()) for p in paths]
        with patch.object(History, "reconcile", side_effect=AssertionError), \
                patch.object(History, "snapshot", side_effect=AssertionError):
            self.assertEqual(overview.peek(self.h)["owner"], "Codex")
            self.assertEqual(overview.workspace(self.root.parent)["total"], 1)
            for mode in ("read", "review"):
                payload = {"cwd": str(self.root), "session_id": "auditor", "turn_id": "t2",
                           "prompt": f"[hander:{mode}] 查看交接"}
                out = adapters.hook("codex", "UserPromptSubmit", payload)
                self.assertNotIn("handoff-save", json.dumps(out))
                self.assertIn("additionalContext", out["hookSpecificOutput"])
                self.assertEqual(adapters.hook("codex", "Stop", payload), {})
            with self.h.readonly() as db, self.assertRaises(sqlite3.OperationalError):
                db.execute("DELETE FROM routes")
        self.assertEqual(before, [(p.stat().st_mtime_ns, p.read_bytes()) for p in paths])

    def test_review_uses_exact_snapshot_without_capturing_writer_or_private_request(self):
        saved = self.save("--issue", "R1", "tested", "已自测", "--proof", "fixture")
        self.h.claim("Antigravity:dev", "t1", "new private request")
        (self.root / "work").write_text("not ready")
        item = self.review(saved["node"], "--issue", "R1", "failed", "无法导出")
        self.assertEqual(item["review_of"], saved["node"])
        self.assertEqual(item["owner"], "Antigravity")
        self.assertIn("变化", self.review(saved["node"], ok=False))
        with self.h.readonly() as db:
            old, new = (self.h.node(db, data["node"]) for data in (saved, item))
            self.assertEqual(old["files"], new["files"])
            self.assertNotIn("new private request", str(new))
            self.assertEqual(self.h.route_row(db)["event"], "t1")
        self.assertEqual((self.root / "work").read_text(), "not ready")
        self.h.settle("Antigravity:dev", "t1", {"platform": "dev"}, "下一版")
        self.assertEqual(overview.peek(self.h)["open"], 1)
        self.assertIn("无法导出", self.cli("peek"))

    def test_issue_history_reopen_rules_restore_and_export(self):
        a = self.save("--issue", "P1", "live", "待实机", "--rule", "face", "不改脸")
        b = self.review(a["node"], "--issue", "P1", "passed", "通过", check="passed")
        self.assertEqual(json.loads(self.cli("issues", "--json")), [])
        self.assertEqual(b["open"], 0)
        c = self.review(b["node"], "--issue", "P1", "failed", "再次失败")
        self.assertEqual(c["open"], 1)
        history = json.loads(self.cli("issues", "--history", "P1", "--json"))
        self.assertEqual([i["state"] for i in history], ["failed", "passed", "live"])
        dest = self.tmp / "history.zip"
        transfer.export(self.h, c["node"], dest)
        imported = transfer.import_pack(dest, self.tmp / "another", "copy")
        self.assertIn("再次失败", overview.peek(imported)["context"])
        self.save("--forget-rule", "face")
        self.assertNotIn("不改脸", self.cli("peek"))
        self.h.restore(a["node"])
        self.assertIn("不改脸", self.cli("peek"))
        self.assertNotIn("再次失败", self.cli("issues", "--history", "P1"))

    def test_bad_input_or_excluded_file_preserves_lease(self):
        self.h.claim("Codex:writer", "e")
        (self.root / "ignored").write_text("local")
        opts = ("handoff-save", "--owner", "Codex:writer", "--event", "e", "--summary", "测试")
        for missing in ("ignored", "AGENT_HANDOFF.md", ".hander/HANDOFF.md"):
            self.assertIn("未进入快照", self.cli(*opts, "--require-file", missing, ok=False))
        self.cli(*opts, "--issue", "P", "passed", "自称通过", ok=False)
        self.cli(*opts, "--check", "tested", ok=False)
        self.assertEqual(overview.peek(self.h)["owner"], "Codex")
        (self.root / "docs").mkdir()
        (self.root / "docs/notes").write_text("yes")
        info = json.loads(self.cli(*opts, "--json", "--require-file", r".\docs\notes", "--keep-working"))
        self.assertEqual(info["route_state"], "Codex 占用")
        end = json.loads(self.cli(*opts, "--json"))
        self.assertEqual(end["route_state"], "空闲")
        self.assertIn("AGENT_HANDOFF", end["coverage"])

    def test_short_and_detailed_context_are_bounded(self):
        for i in range(24):
            (self.root / str(i)).write_text("test")
        self.assertEqual(self.save()["level"], "detailed")
        (self.root / "work").write_text("one edit")
        tiny = self.save()
        self.assertEqual(tiny["level"], "brief")
        self.assertLess(len(self.cli("handoff")), 240)
        opts = []
        for i in range(20):
            opts += ["--issue", f"R{i}", "failed" if i == 17 else "open", "x" * 350]
        self.assertEqual(self.save(*opts)["open"], 20)
        out = self.cli("peek")
        self.assertLess(len(out), 700)
        self.assertIn("R17", out)
        self.assertNotIn("R19", out)
        self.assertIn("R19", self.cli("peek", "--full"))
        self.assertEqual(len(json.loads(self.cli("issues", "--json"))), 20)

    def test_workspace_stays_shallow_and_handles_missing_storage(self):
        other = self.make(self.root.parent / "B")
        tip = overview.peek(other)["node"]
        self.save("--related", "B", tip)
        broken = self.root.parent / "broken/.hander"
        broken.mkdir(parents=True)
        (broken / "project.json").write_text("{}")
        self.make(self.root.parent / "inner" / "C")
        summary = overview.workspace(self.root.parent)
        self.assertEqual(summary["total"], 3)
        self.assertEqual(summary["projects"][0]["related"], {"B": tip})
        self.assertEqual(summary["projects"][0]["comparison"]["B"], "相同")
        other.checkpoint(kind="stage", actor={"platform": "dev"}, summary="新版", explicit=True)
        self.assertEqual(overview.workspace(self.root.parent)["projects"][0]["comparison"]["B"], "节点已变")
        self.assertIn("error", summary["projects"][-1])
        self.assertEqual(len(overview.workspace(self.root.parent, 1, 1)["projects"]), 1)
        self.assertIn("未登记问题", self.cli("--project", "..", "workspace"))

    def test_ui_escapes_notes_and_labels(self):
        item = self.save("--issue", "P1", "partial", "<img>", "--rule", "a", "<svg>",
                         "--next", "<script>", "--risk", "<p>test")
        markup = ui.timeline(self.h, item["node"])
        for tag in ["img", "svg", "script"]:
            self.assertIn(f"&lt;{tag}&gt;", markup)
            self.assertNotIn(f"<{tag}>", markup)
        self.assertIn("部分解决", markup)

    def test_optimized_capture_still_checks_both_git_views_and_hashes(self):
        _, first = storage.capture(self.root)
        target = self.root / "work"
        stamp = target.stat().st_mtime_ns
        target.write_text("modified")  # same length, deliberately restored mtime
        os.utime(target, ns=(stamp, stamp))
        _, second = storage.capture(self.root)
        self.assertNotEqual(first["work"], second["work"])
        with patch.object(storage, "head", side_effect=["first", "next"]):
            with self.assertRaises(storage.HistoryError):
                storage.capture(self.root)
        with patch.object(storage, "inventory", side_effect=[{}, {"new": b""}]):
            with self.assertRaises(storage.HistoryError):
                storage.capture(self.root)

    def test_review_snapshot_integrity_and_validation(self):
        previous = self.save("--issue", "A", "implemented", "done")
        new = self.review(previous["node"], "--issue", "A", "passed", "ok", check="passed")
        with self.h.readonly() as db:
            nodes = transfer.ancestry(self.h, db, new["node"])
        manifest = dict(schema=1, selected=new["node"], project=self.h.project, nodes=nodes)
        nodes[0]["files"] = {}
        with self.assertRaises(storage.HistoryError):
            transfer.verify_manifest(manifest, self.tmp / "invalid")
        nodes[0]["issues"]["A"]["state"] = "unrecognized"
        with self.assertRaises(storage.HistoryError):
            transfer.verify_manifest(manifest, self.tmp / "invalid")

    def test_review_prefix_on_other_client_and_no_takeover(self):
        self.h.claim("Codex:dev", "writing")
        payload = dict(workspacePaths=[str(self.root)], conversationId="qa",
                       lastUserInput="[hander:review] inspect", fullyIdle=True)
        output = adapters.hook("antigravity", "PreInvocation", payload)
        self.assertIn("injectSteps", output)
        self.assertNotIn("terminationBehavior", output)
        adapters.hook("antigravity", "Stop", payload)
        with self.h.readonly() as db:
            self.assertEqual(self.h.route_row(db)["owner"], "Codex:dev")
            self.assertEqual(self.h.route_row(db)["event"], "writing")

    def test_portable_install_is_idempotent_and_respects_local_edits(self):
        dest = self.tmp / "user skills"
        skill = install(dest)
        install(dest)
        entry = skill / "SKILL.md"
        self.assertIn(str(ROOT / "hander.py"), entry.read_text(encoding="utf8"))
        self.assertTrue((skill / "references/details.md").exists())
        entry.write_text("custom")
        with self.assertRaises(ValueError):
            install(dest)
        self.assertEqual(entry.read_text(), "custom")
        install(dest, True)
        self.assertIn("handoff-save", entry.read_text(encoding="utf8"))


if __name__ == "__main__":
    unittest.main()
