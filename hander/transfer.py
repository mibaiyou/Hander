import contextlib
import json
import os
import re
import sqlite3
import zipfile
from pathlib import Path

from .brief import validate_metadata
from .history import History, MARKER, SCHEMA, now, state_root, uid
from .storage import (BlobStore, HistoryError, atomic, encode, git, identifier,
                      managed, object_keys, path_in, populate, read_json,
                      staging_directory)


def open_archive(history, db):
    location = history.get(db, "archive")
    if not location:
        raise HistoryError("缺少本地内容。请连接或配置 NAS 归档。")
    root = Path(location) / history.project
    try:
        identity = read_json(root / "archive.json")
    except OSError as exc:
        raise HistoryError(f"归档不可用 {root}") from exc
    if identity != {"project": history.project, "storage": history.get(db, "archive_id")}:
        raise HistoryError("归档盘身份不匹配，未写入任何内容")
    return BlobStore(root / "objects")


def set_archive(history, location):
    if not location.is_dir():
        raise HistoryError("归档目录应已经存在且可写")
    with history.connect(True) as db:
        marker = location.resolve() / history.project / "archive.json"
        if (history.get(db, "archive") == str(location.resolve()) and
                not marker.is_file()):
            raise HistoryError("原归档标识缺失，请检查 NAS 映射")
        identity = read_json(marker) if marker.is_file() else {"project": history.project, "storage": uid()}
        if identity["project"] != history.project:
            raise HistoryError("归档中的项目 ID 不匹配")
        if (history.get(db, "archive") == str(location.resolve())
                and history.get(db, "archive_id") != identity["storage"]):
            raise HistoryError("此路径的 NAS 标识已变化")
        if not marker.is_file():
            atomic(marker, encode(identity))
        if history.get(db, "archive") != str(location.resolve()):
            db.execute("DELETE FROM archives")
        history.set(db, "archive", str(location.resolve()))
        history.set(db, "archive_id", identifier(identity["storage"]))


def archive(history, keep=5, evict=False):
    saved = 0
    with history.connect() as db:
        ids = [r[0] for r in db.execute("SELECT id FROM nodes ORDER BY rowid DESC")]
    for node_id in ids:
        with history.connect(True) as db:
            if not history.enabled(db):
                break
            if db.execute("SELECT 1 FROM archives WHERE id=?", (node_id,)).fetchone():
                continue
            target = open_archive(history, db)
            node = history.node(db, node_id)
            for key in object_keys(node):
                if not target.path(key).exists():
                    history.blobs.copy_to(key, target)
                else:
                    target.consume(key)
            atomic(target.directory.parent / "nodes" / (node_id + ".json"), encode(node))
            db.execute("INSERT INTO archives VALUES(?,?)", (node_id, now()))
            saved += 1
    freed = 0
    if evict:
        with history.connect(True) as db:
            if not history.enabled(db):
                return saved, freed
            target = open_archive(history, db)
            pinned = set(ids[:keep]) | {r["tip"] for r in db.execute("SELECT tip FROM routes")}
            protected = set()
            candidates = set()
            for row in db.execute("SELECT nodes.id, archives.id AS archived FROM nodes LEFT JOIN archives USING(id)"):
                keys = object_keys(history.node(db, row["id"]))
                if row["id"] in pinned or not row["archived"]:
                    protected.update(keys)
                else:
                    remote_node = read_json(target.directory.parent / "nodes" / (row["id"] + ".json"))
                    if remote_node != history.node(db, row["id"]):
                        raise HistoryError("归档清单与本机记录不一致")
                    candidates.update(keys)
            for key in candidates - protected:
                path = history.blobs.path(key)
                if path.is_file():
                    target.consume(key)
                    freed += path.stat().st_size
                    path.unlink()
    return saved, freed


def ancestry(history, db, start):
    remaining = [start]
    found = {}
    while remaining:
        node_id = remaining.pop()
        if node_id in found:
            continue
        entry = history.node(db, node_id)
        found[node_id] = entry
        remaining.extend(entry[key] for key in ("parent", "read_from", "recovered_from")
                         if entry.get(key))
    return list(found.values())


def export(history, node_id, output):
    output = output.resolve()
    if output.exists():
        raise HistoryError("出门包的目标文件已经存在")
    output.parent.mkdir(parents=True, exist_ok=True)
    with history.connect(True) as db, staging_directory(output.parent) as staging:
        nodes = ancestry(history, db, node_id)
        history.localize(db, nodes)
        manifest = {"schema": 1, "project": history.project, "selected": node_id, "nodes": nodes}
        temp = staging / "pack.zip"
        with zipfile.ZipFile(temp, "w", allowZip64=True) as package:
            package.writestr("history.json", encode(manifest))
            keys = set().union(*(object_keys(node) for node in nodes))
            for key in sorted(keys):
                package.write(history.blobs.path(key), f"objects/{key}.gz")
        os.rename(temp, output)


def verify_manifest(manifest, target):
    if manifest["schema"] != 1:
        raise HistoryError("此版本无法读取出门包")
    project = identifier(manifest["project"])
    nodes = {}
    for node in manifest["nodes"]:
        node_id = identifier(node["id"])
        identifier(node["route"])
        validate_metadata(node)
        if node["project"] != project or node_id in nodes:
            raise HistoryError("出门包节点重复或属于另一项目")
        for name, (key, mode) in node["files"].items():
            path_in(target, name)
            if managed(name) or mode not in {0o644, 0o755}:
                raise HistoryError("不支持的快照条目")
        if not all(isinstance(k, str) and re.fullmatch("[a-f0-9]{64}", k) for k in object_keys(node)):
            raise HistoryError("出门包内容哈希错误")
        nodes[node_id] = node
    selected = nodes[identifier(manifest["selected"])]
    pending = [selected["id"]]
    seen = set()
    # Every dependency must be present. Parent order can be reconstructed on import.
    while pending:
        node_id = pending.pop()
        if node_id in seen:
            continue
        seen.add(node_id)
        entry = nodes[node_id]
        pending.extend(identifier(entry[field]) for field in ("parent", "read_from", "recovered_from")
                       if entry.get(field))
    if seen != set(nodes):
        raise HistoryError("出门包包含无关节点")
    for entry in nodes.values():
        if entry.get("review_of") and entry["files"] != nodes[entry["review_of"]]["files"]:
            raise HistoryError("复验快照与来源版本不同")
        if any(i["at"] not in nodes for i in entry.get("issues", {}).values()):
            raise HistoryError("缺少问题状态对应的历史节点")
        chain = set()
        current = entry
        while current:
            if current["id"] in chain:
                raise HistoryError("出门包路线存在循环")
            chain.add(current["id"])
            current = nodes[current["parent"]] if current["parent"] else None
    return project, selected


def import_pack(package_path, root, name):
    root = root.resolve()
    if root.exists() and any(root.iterdir()):
        raise HistoryError("请为出门包选择空目录")
    with zipfile.ZipFile(package_path) as package:
        if len(package.namelist()) != len(set(package.namelist())):
            raise HistoryError("出门包存在重复文件")
        manifest_info = package.getinfo("history.json")
        if manifest_info.file_size > 100 * 1024 * 1024:
            raise HistoryError("出门包清单过大")
        manifest = json.loads(package.read(manifest_info))
        project, selected = verify_manifest(manifest, root)
        storage = state_root() / project
        keys = set().union(*(object_keys(node) for node in manifest["nodes"]))
        with staging_directory(storage) as stage:
            incoming = BlobStore(stage / "objects")
            for key in keys:
                target = incoming.path(key)
                target.parent.mkdir(parents=True, exist_ok=True)
                with package.open(f"objects/{key}.gz") as src, target.open("wb") as dst:
                    for block in iter(lambda: src.read(1024 * 1024), b""):
                        dst.write(block)
                incoming.consume(key)
            route = uid()
            root.mkdir(parents=True, exist_ok=True)
            git(root, "init")
            git(root, "symbolic-ref", "HEAD", f"refs/heads/hander/{route}")
            populate(root, selected["files"], incoming, set())
            # The imported node keeps its original Git base as provenance. This is a new local checkout.
            database = storage / "history.sqlite3"
            with contextlib.closing(sqlite3.connect(database, timeout=45)) as db:
                db.executescript(SCHEMA)
                db.execute("BEGIN IMMEDIATE")
                with db:
                    db.execute("INSERT OR IGNORE INTO settings VALUES('enabled','0')")
                    db.execute("INSERT OR IGNORE INTO settings VALUES('epoch','0')")
                    local = BlobStore(storage / "objects")
                    for entry in manifest["nodes"]:
                        row = db.execute("SELECT document FROM nodes WHERE id=?", (entry["id"],)).fetchone()
                        if row and json.loads(row[0]) != entry:
                            raise HistoryError("同一历史 ID 包含不同内容")
                        db.execute("INSERT OR IGNORE INTO nodes VALUES(?,?)",
                                   (entry["id"], encode(entry).decode()))
                    for key in keys:
                        incoming.copy_to(key, local)
                    epoch = int(db.execute("SELECT value FROM settings WHERE key='epoch'").fetchone()[0])
                    db.execute("INSERT INTO routes(id,directory,name,start,tip,epoch) VALUES(?,?,?,?,?,?)",
                               (route, str(root), name, selected["id"], selected["id"], epoch))
                    atomic(root / MARKER, encode({"project": project, "route": route, "schema": 1}))
    history = History(root)
    history.refresh_entry()
    return history
