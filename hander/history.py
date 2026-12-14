import contextlib
import json
import os
import sqlite3
import subprocess
import tempfile
import uuid
from datetime import datetime, timezone
from pathlib import Path

from . import brief
from .codex_completion import completed_summary, recent_transcripts, transcript_path
from .storage import (BlobStore, HistoryError, atomic, capture, encode, git,
                      identifier, object_keys, path_in, populate,
                      read_json, repository)


MARKER = Path(".hander/project.json")
SCHEMA = """
CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS routes (
  id TEXT PRIMARY KEY, directory TEXT UNIQUE, name TEXT NOT NULL, start TEXT,
  tip TEXT, owner TEXT, event TEXT, baseline TEXT, epoch INTEGER
);
CREATE TABLE IF NOT EXISTS nodes (id TEXT PRIMARY KEY, document TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS receipts (
  route TEXT NOT NULL, event TEXT NOT NULL, node TEXT, PRIMARY KEY (route, event)
);
CREATE TABLE IF NOT EXISTS archives (id TEXT PRIMARY KEY, written TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS forks (request TEXT PRIMARY KEY, target TEXT NOT NULL UNIQUE,
  branch TEXT NOT NULL, source TEXT NOT NULL, route TEXT NOT NULL, done INTEGER NOT NULL);
"""


def uid():
    return uuid.uuid4().hex


def now():
    return datetime.now(timezone.utc).isoformat()


def state_root():
    default = Path(os.getenv("LOCALAPPDATA") or Path.home() / ".local" / "share") / "Hander"
    return Path(os.getenv("HANDER_STATE", str(default))).resolve()


def find_root(path):
    resolved = Path(path).resolve()
    for parent in (resolved, *resolved.parents):
        if (parent / MARKER).is_file():
            return parent
    raise HistoryError("当前目录尚未连接项目历史")


class History:
    def __init__(self, root):
        self.root = find_root(root)
        marker = read_json(self.root / MARKER)
        self.project = identifier(marker["project"])
        self.route = identifier(marker["route"])
        self.state = Path(marker["state"]).resolve() if marker.get("state") else state_root()
        self.storage = self.state / self.project
        self.database = self.storage / "history.sqlite3"
        self.blobs = BlobStore(self.storage / "objects")
        if not self.database.is_file():
            raise HistoryError("本机缺少项目历史，请先导入出门包或连接原有项目")

    @staticmethod
    def initialize(root, name, state=None):
        root = root.resolve()
        if (root / MARKER).exists():
            return History(root)
        if repository(root) != root:
            raise HistoryError("请在本地 Git 项目根目录启用交接")
        project, route = uid(), uid()
        state = state.resolve() if state else None
        directory = (state or state_root()) / project
        directory.mkdir(parents=True)
        with contextlib.closing(sqlite3.connect(directory / "history.sqlite3")) as db, db:
            db.executescript(SCHEMA)
            db.execute("INSERT INTO routes(id,directory,name) VALUES(?,?,?)", (route, str(root), name))
            db.executemany("INSERT INTO settings VALUES(?,?)", [("enabled", "0"), ("epoch", "0")])
        marker = {"project": project, "route": route, "schema": 1}
        if state:
            marker["state"] = str(state)
        atomic(root / MARKER, encode(marker))
        return History(root)

    @contextlib.contextmanager
    def connect(self, write=False):
        with contextlib.closing(sqlite3.connect(self.database, timeout=45)) as db:
            db.row_factory = sqlite3.Row
            db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            try:
                yield db
                db.commit()
            except BaseException:
                db.rollback()
                raise

    @contextlib.contextmanager
    def readonly(self):
        # Do not call status/reconcile, inspect transcripts or refresh files here.
        with contextlib.closing(sqlite3.connect(self.database.as_uri() + "?mode=ro",
                                               uri=True, timeout=2)) as db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA query_only=ON")
            db.execute("BEGIN")
            self.route_row(db)
            yield db

    def route_row(self, db):
        route = db.execute("SELECT * FROM routes WHERE id=?", (self.route,)).fetchone()
        if not route or Path(route["directory"] or "").resolve() != self.root:
            raise HistoryError("这个工作目录尚未注册。跨机工作请使用出门包。")
        return route

    def get(self, db, key, default=None):
        row = db.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
        return row[0] if row else default

    def set(self, db, key, value):
        db.execute("INSERT OR REPLACE INTO settings VALUES(?,?)", (key, value))

    def enabled(self, db):
        return self.get(db, "enabled") == "1"

    def trusted_git(self, db):
        return self.get(db, f"git-trust:{self.route}") == str(self.root)

    def trust_git(self):
        with self.connect(True) as db:
            self.route_row(db)
            if self.root.as_posix().endswith("/*") or repository(self.root, trusted=True) != self.root:
                raise HistoryError("只能授权已登记的 Git 工作目录本身")
            self.set(db, f"git-trust:{self.route}", str(self.root))

    def snapshot(self, db, blobs=None):
        return capture(self.root, blobs, trusted=self.trusted_git(db))

    def pending(self, db):
        return json.loads(self.get(db, f"pending:{self.route}", "null"))

    def clear_claim(self, db):
        db.execute("UPDATE routes SET owner=NULL,event=NULL,baseline=NULL WHERE id=?", (self.route,))
        db.execute("DELETE FROM settings WHERE key IN (?,?,?)",
                   (f"request:{self.route}", f"pending:{self.route}", f"codex-log:{self.route}"))

    def finished_invocation(self, db, owner, request, invocation):
        finished = json.loads(self.get(db, f"finished:{self.route}", "null"))
        return (finished and finished["owner"] == owner and finished["request"] == request
                and invocation != 0)

    def clear_finished(self, db, owner):
        finished = json.loads(self.get(db, f"finished:{self.route}", "null"))
        if finished and finished["owner"] == owner:
            db.execute("DELETE FROM settings WHERE key=?", (f"finished:{self.route}",))

    def reconcile(self):
        with self.connect() as db:
            route = self.route_row(db)
            owner, event = route["owner"], route["event"]
            if (not self.enabled(db) or not owner or not owner.startswith("Codex:")
                    or self.pending(db)):
                return
            path = self.get(db, f"codex-log:{self.route}")
        session = owner.split(":", 1)[1]
        summary = completed_summary(path, self.root, session, event)
        if not summary and not path and event:
            summary = next((result for candidate in recent_transcripts(session, event)
                            if (result := completed_summary(str(candidate), self.root, session, event))), None)
        if summary:
            try:
                self.settle(owner, event, {"platform": "Codex", "session": owner}, summary)
            except (HistoryError, OSError, subprocess.SubprocessError):
                # settle records the failure for the normal recovery UI.
                pass

    def configure(self, enabled):
        with self.connect(True) as db:
            route = self.route_row(db)
            if not enabled:
                self.set(db, "enabled", "0")
                db.execute("UPDATE routes SET owner=NULL,event=NULL,baseline=NULL")
                db.execute("DELETE FROM settings WHERE key LIKE 'request:%' OR key LIKE 'pending:%'"
                           " OR key LIKE 'codex-log:%' OR key LIKE 'finished:%'")
            elif not self.enabled(db):
                self.set(db, "epoch", str(int(self.get(db, "epoch", "0")) + 1))
                self.set(db, "enabled", "1")
                self.baseline(db, route)
        self.refresh_entry()

    def node(self, db, node_id):
        row = db.execute("SELECT document FROM nodes WHERE id=?", (identifier(node_id),)).fetchone()
        if not row:
            raise HistoryError(f"找不到历史节点 {node_id}")
        return json.loads(row[0])

    def tip(self, db, route):
        return self.node(db, route["tip"]) if route["tip"] else None

    def save(self, db, route, base, files, *, kind, actor, summary, evidence, event,
             patch=None, source=None):
        previous = self.tip(db, route)
        old = previous["files"] if previous else {}
        node = {
            "id": uid(), "project": self.project, "route": self.route,
            "parent": previous["id"] if previous else route["start"],
            "read_from": route["baseline"], "base": base, "files": files,
            "kind": kind, "actor": actor, "summary": summary[:8000],
            "request": "" if kind == "review" else self.get(db, f"request:{self.route}", ""),
            "changed_files": sum(old.get(k) != files.get(k) for k in old.keys() | files.keys()),
            "evidence": evidence, "created": now(), "event": event,
        }
        if kind == "review":
            node["review_of"] = previous["id"]
            node["read_from"] = previous["id"]
        brief.inherit(node, source if source is not None else previous, patch)
        db.execute("INSERT INTO nodes VALUES(?,?)", (node["id"], encode(node).decode()))
        db.execute("UPDATE routes SET tip=?,epoch=? WHERE id=?",
                   (node["id"], int(self.get(db, "epoch")), self.route))
        return node

    def baseline(self, db, route):
        base, files = self.snapshot(db, self.blobs)
        return self.save(db, route, base, files, kind="baseline", actor={"platform": "本机"},
                         summary="开启或恢复记录时的工作区基线。期间变动的作者未经确认。",
                         evidence=[], event=None)

    def claim(self, owner, event, request="", codex_log=None):
        with self.connect(True) as db:
            route = self.route_row(db)
            if not self.enabled(db):
                return None
            if db.execute("SELECT 1 FROM receipts WHERE route=? AND event=?",
                          (self.route, event)).fetchone():
                return None
            if self.pending(db):
                raise HistoryError("上一轮成果等待补存，请打开项目历史处理后再继续。")
            if route["owner"] and route["owner"] != owner:
                platform, session = route["owner"].split(":", 1)
                raise HistoryError(
                    f"此路线正由 {platform} 会话 {session[-8:]} 使用。请等它结束或另开路线。"
                    "若该会话已经停止，可以在项目历史中释放占用。"
                )
            if route["epoch"] != int(self.get(db, "epoch")):
                self.baseline(db, route)
                route = self.route_row(db)
            if route["owner"] == owner and route["event"] == event:
                return None
            db.execute("UPDATE routes SET owner=?,event=?,baseline=? WHERE id=?",
                       (owner, event, route["tip"] or route["start"], self.route))
            self.set(db, f"request:{self.route}", request[:2600] if isinstance(request, str) else "")
            db.execute("DELETE FROM settings WHERE key=?", (f"codex-log:{self.route}",))
            self.clear_finished(db, owner)
            if codex_log and (path := transcript_path(codex_log)):
                self.set(db, f"codex-log:{self.route}", str(path))
            return self.context(db, short=True)

    def release(self, owner=None, event=None):
        with self.connect(True) as db:
            route = self.route_row(db)
            if owner is not None and (route["owner"] != owner or route["event"] != event):
                return False
            self.clear_claim(db)
            return True

    def settle(self, owner, event, actor, summary, kind="turn"):
        try:
            return self.checkpoint(kind=kind, actor=actor, summary=summary, owner=owner,
                                   event=event, release=True, settle=True)
        except (HistoryError, OSError, subprocess.SubprocessError) as exc:
            with self.connect(True) as db:
                route = self.route_row(db)
                if self.enabled(db) and route["owner"] == owner and route["event"] == event:
                    self.set(db, f"pending:{self.route}", encode({
                        "owner": owner, "event": event, "actor": actor, "summary": summary,
                        "kind": kind, "error": str(exc)[:700],
                    }).decode())
            raise

    def recover(self, expected_owner, expected_event, summary=None):
        with self.connect() as db:
            route = self.route_row(db)
            if not self.enabled(db):
                raise HistoryError("项目记录已关闭")
            if route["owner"] != expected_owner or route["event"] != expected_event:
                raise HistoryError("路线占用已经变化，请刷新后再操作")
            if not expected_owner or not expected_event:
                raise HistoryError("当前路线没有待补存的工作轮")
            pending = self.pending(db)
        actor = pending["actor"] if pending else {
            "platform": expected_owner.split(":", 1)[0], "session": expected_owner,
        }
        note = summary or (pending["summary"] if pending else "补存已结束的工作轮。")
        return self.settle(expected_owner, expected_event, actor, note,
                           pending["kind"] if pending else "recovered")

    def checkpoint(self, *, kind, actor, summary="", evidence=None, owner=None,
                   event=None, explicit=False, release=False, settle=False, patch=None, required=()):
        result = None
        created = False
        with self.connect(True) as db:
            route = self.route_row(db)
            if not self.enabled(db):
                return None
            if event:
                received = db.execute("SELECT node FROM receipts WHERE route=? AND event=?",
                                      (self.route, event)).fetchone()
                if received:
                    return received["node"]
            if settle and (route["owner"] != owner or route["event"] != event):
                return None
            if route["owner"] and route["owner"] != owner:
                raise HistoryError("当前路线已被领取。请通过交接消息里的命令保存，或等当前轮结束。")
            if route["epoch"] != int(self.get(db, "epoch")):
                self.baseline(db, route)
                route = self.route_row(db)
            base, files = self.snapshot(db, self.blobs)
            missing = [name for name in required if name not in files]
            if missing:
                raise HistoryError("必需文件未进入快照，未交出路线 · " + ", ".join(missing))
            previous = self.tip(db, route)
            same = previous and previous["base"] == base and previous["files"] == files
            saved_stage = (same and previous["kind"] in {"stage", "verification"}
                           and previous["actor"].get("session") == owner
                           and previous["event"] == event)
            if not same or evidence or explicit or not previous:
                node = self.save(db, route, base, files, kind=kind, actor=actor,
                                 summary=summary or "工作区已保存。需要补充本轮结果或下一步。",
                                 evidence=evidence or [], event=event or route["event"], patch=patch)
                result = node["id"]
                created = True
            elif saved_stage:
                result = previous["id"]
            if event and release:
                db.execute("INSERT INTO receipts VALUES(?,?,?)", (self.route, event, result))
            if release:
                if explicit and owner and owner.startswith("Antigravity:"):
                    self.set(db, f"finished:{self.route}", encode({
                        "owner": owner, "request": self.get(db, f"request:{self.route}", ""),
                    }).decode())
                self.clear_claim(db)
        if created:
            self.refresh_entry()
        return result

    def review(self, node_id, by, summary, patch):
        # A review reuses the exact committed manifest. No capture, no settle,
        # no claim or mutation of a developer's request, receipt or baseline.
        with self.connect(True) as db:
            route = self.route_row(db)
            if not self.enabled(db) or self.pending(db):
                raise HistoryError("项目未开启或还有待补存的工作")
            if route["tip"] != identifier(node_id):
                raise HistoryError("接手节点已变化，请重新核对后再记录验收")
            if route["epoch"] != int(self.get(db, "epoch")):
                raise HistoryError("当前路线需先建立新基线")
            previous = self.node(db, node_id)
            node = self.save(db, route, previous["base"], previous["files"],
                             kind="review", actor={"platform": brief.text(by, 80)},
                             summary=brief.text(summary, 1200), evidence=[], event=None, patch=patch)
        self.refresh_entry()
        return node["id"]

    def context(self, db, limit=4, short=False):
        route = self.route_row(db)
        node_id = route["tip"] or route["start"]
        cutoff = self.node(db, node_id) if node_id else None
        if short:
            summary = brief.compact(cutoff, self.root, (self.root / "AGENT_HANDOFF.md").is_file())
            if cutoff:
                fallback = cutoff.get("recovered_from")
                if not fallback and cutoff["summary"].startswith("本轮已结束（"):
                    fallback = cutoff.get("parent")
                if fallback:
                    summary += "\n来源摘要 · " + brief.clip(self.node(db, fallback)["summary"], 120)
            return summary
        lines = [f"路线：{route['name']} | {self.root}"]
        if cutoff:
            lines.append(f"接手节点 {cutoff['id']}，当前路线最近的交接：")
            if details := brief.expanded(cutoff):
                lines.append(details)
            current = cutoff
            for index in range(limit):
                if not current:
                    break
                actor = current["actor"].get("platform", "未知")
                summary_limit, request_limit = (900, 500) if index == 0 else (350, 180)
                lines.append(f"- {current['id'][:12]} · {actor} · {current['summary'][:summary_limit]}")
                if current.get("check"):
                    lines.append("  - " + brief.result(current))
                if current.get("request"):
                    lines.append(f"  - 当时的用户请求：{current['request'][:request_limit]}")
                for evidence in current["evidence"][:2]:
                    lines.append(f"  - {evidence['status']} · {evidence['label'][:160]}")
                previous = current.get("recovered_from") or current["parent"]
                if not previous or index + 1 == limit:
                    break
                current = self.node(db, previous)
        else:
            lines.append("当前路线没有历史节点。先阅读原有项目交接和任务约束。")
        legacy = self.root / "AGENT_HANDOFF.md"
        if legacy.is_file():
            lines.append("历史手写交接入口为 AGENT_HANDOFF.md；请先读其规则和最新适用条目。")
        return "\n".join(lines)

    def refresh_entry(self):
        # The generated entry is a projection. It can always be regenerated from SQLite.
        with self.connect(True) as db:
            header = "# 当前项目交接\n\n"
            if not self.enabled(db):
                header += "项目记录已关闭。下方是此前保存的内容。\n\n"
            atomic(self.root / ".hander" / "HANDOFF.md", (header + self.context(db) + "\n").encode())

    def status(self):
        self.reconcile()
        with self.connect() as db:
            route = self.route_row(db)
            nodes = []
            # Avoid holding all historical file manifests in Python at the same time.
            for row in db.execute("SELECT document FROM nodes ORDER BY rowid DESC"):
                node = json.loads(row[0])
                node["file_count"] = len(node.pop("files"))
                nodes.append(node)
            return {"enabled": self.enabled(db), "project": self.project, "route": dict(route),
                    "pending": self.pending(db), "git_trusted": self.trusted_git(db),
                    "archive": self.get(db, "archive"),
                    "routes": [dict(r) for r in db.execute("SELECT * FROM routes")], "nodes": nodes}

    def verify(self, owner, arguments, timeout):
        with self.connect() as db:
            route = self.route_row(db)
            if not self.enabled(db):
                raise HistoryError("项目处于只聊天模式，请直接运行验证命令")
            if route["owner"] and owner != route["owner"]:
                raise HistoryError("需要当前路线的写入权")
            epoch = self.get(db, "epoch")
            trusted = self.trusted_git(db)
        before = capture(self.root, trusted=trusted)
        with tempfile.TemporaryFile(dir=self.storage) as output:
            completed = subprocess.run(arguments, cwd=self.root, stdout=output,
                                       stderr=subprocess.STDOUT, timeout=timeout)
            with self.connect(True) as db:
                route = self.route_row(db)
                if not self.enabled(db) or self.get(db, "epoch") != epoch:
                    return completed.returncode, None
                if route["owner"] and route["owner"] != owner:
                    raise HistoryError("验证期间路线持有者已变化")
                base, files = self.snapshot(db, self.blobs)
                stable = before == (base, files)
                output.seek(0)
                key = self.blobs.put(output)
                evidence = {"label": subprocess.list2cmdline(arguments), "hash": key,
                            "status": ("通过" if completed.returncode == 0 else "失败") if stable else "版本待确认",
                            "exit_code": completed.returncode, "created": now()}
                node = self.save(db, route, base, files, kind="verification",
                                 actor={"platform": owner.split(":")[0] if owner else "本机", "session": owner},
                                 summary=f"执行验证，退出码 {completed.returncode}。", evidence=[evidence],
                                 event=route["event"])
        self.refresh_entry()
        return completed.returncode, node["id"]

    def attach(self, owner, path, label):
        with self.connect(True) as db:
            route = self.route_row(db)
            if not self.enabled(db):
                raise HistoryError("项目处于只聊天模式")
            if route["owner"] and owner != route["owner"]:
                raise HistoryError("需要当前路线的写入权")
            base, files = self.snapshot(db, self.blobs)
            with path.open("rb") as stream:
                key = self.blobs.put(stream)
            evidence = {"label": label, "hash": key, "status": "手动附加 · 来源待确认",
                        "filename": path.name, "created": now()}
            node = self.save(db, route, base, files, kind="verification",
                             actor={"platform": owner.split(":")[0] if owner else "本机", "session": owner},
                             summary=label, evidence=[evidence], event=route["event"])
        self.refresh_entry()
        return node["id"]

    def localize(self, db, nodes):
        from .transfer import open_archive

        archive = None
        for node in nodes:
            for key in object_keys(node):
                if not self.blobs.path(key).exists():
                    if archive is None:
                        archive = open_archive(self, db)
                    archive.copy_to(key, self.blobs)
                self.blobs.consume(key)

    def fork(self, node_id, target, name, request=None):
        target = target.resolve()
        if target == self.root or self.root in target.parents:
            raise HistoryError("新路线请选在当前工作区之外")
        request = request or str(target).casefold()
        with self.connect(True) as db:
            node = self.node(db, node_id)
            existing = db.execute("SELECT * FROM forks WHERE request=?", (request,)).fetchone()
            if existing:
                if existing["source"] != node_id or existing["target"] != str(target):
                    raise HistoryError("这个目标已对应另一条路线")
                if existing["done"]:
                    return History(target)
                route, branch = existing["route"], existing["branch"]
            else:
                if target.exists():
                    raise HistoryError("请选择一个不存在的工作目录")
                route = uid()
                branch = f"hander/{route}"
                db.execute("INSERT INTO forks VALUES(?,?,?,?,?,0)",
                           (request, str(target), branch, node_id, route))
        with self.connect(True) as db:
            record = db.execute("SELECT done FROM forks WHERE request=?", (request,)).fetchone()
            if record["done"]:
                return History(target)
            self.localize(db, [node])
            base = node["base"]
            trusted = self.trusted_git(db)
            if not target.exists():
                if base and not git(self.root, "cat-file", "-e", f"{base}^{{commit}}",
                                    check=False, trusted=trusted).returncode:
                    git(self.root, "worktree", "add", "-b", branch, str(target), base, trusted=trusted)
                else:
                    target.mkdir(parents=True)
                    git(target, "init")
                    git(target, "symbolic-ref", "HEAD", f"refs/heads/{branch}")
            current_branch = git(target, "symbolic-ref", "--short", "HEAD").stdout.decode().strip()
            if repository(target) != target or current_branch != branch:
                raise HistoryError("目标目录已被占用，无法安全继续")
            # Refuse to overwrite files modified after an interrupted fork.
            _, current = capture(target)
            if current != node["files"] and git(target, "status", "--porcelain", "-z").stdout:
                raise HistoryError("上次分支过程留下不完整目录。请保留现场并选择新的目标目录。")
            populate(target, node["files"], self.blobs, set(current))
            _, restored = capture(target)
            if {n: v[0] for n, v in restored.items()} != {n: v[0] for n, v in node["files"].items()}:
                raise HistoryError("新工作目录内容与历史节点不一致")
            marker = read_json(self.root / MARKER)
            marker["route"] = route
            atomic(target / MARKER, encode(marker))
            db.execute("INSERT INTO routes(id,directory,name,start,tip,epoch) VALUES(?,?,?,?,?,?)",
                       (route, str(target), name, node_id, node_id, int(self.get(db, "epoch"))))
            db.execute("UPDATE forks SET done=1 WHERE request=?", (request,))
        fork = History(target)
        fork.refresh_entry()
        return fork

    def restore(self, node_id):
        with self.connect(True) as db:
            route = self.route_row(db)
            if not self.enabled(db) or route["owner"]:
                raise HistoryError("请结束当前工作轮并开启记录，再原地恢复")
            node = self.node(db, node_id)
            self.localize(db, [node])
            base, files = self.snapshot(db, self.blobs)
            for name in set(node["files"]) - set(files):
                path = path_in(self.root, name)
                if path.exists() and not path.is_dir():
                    raise HistoryError(f"恢复会覆盖范围外文件 {name}")
            rescue = self.save(db, route, base, files, kind="rescue", actor={"platform": "本机"},
                               summary="原地恢复前的救援点", evidence=[], event=None)
        with self.connect(True) as db:
            route = self.route_row(db)
            if route["owner"] or route["tip"] != rescue["id"] or self.snapshot(db) != (base, files):
                raise HistoryError("工作区在确认后已变化。救援点已经保留。")
            try:
                populate(self.root, node["files"], self.blobs, set(files))
                restored_base, restored = self.snapshot(db, self.blobs)
                if {k: v[0] for k, v in restored.items()} != {k: v[0] for k, v in node["files"].items()}:
                    raise HistoryError("恢复后文件校验失败")
            except (OSError, HistoryError):
                populate(self.root, files, self.blobs, set(node["files"]))
                raise
            result = self.save(db, route, restored_base, restored, kind="restore", actor={"platform": "本机"},
                               summary=f"从 {node_id} 恢复文件。此后接手沿用该节点的上下文。",
                               evidence=[], event=None, source=node)
            result["recovered_from"] = node_id
            db.execute("UPDATE nodes SET document=? WHERE id=?", (encode(result).decode(), result["id"]))
        self.refresh_entry()
        return result["id"], rescue["id"]
