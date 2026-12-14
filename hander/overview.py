"""Read-only projections. Only the explicit post-save receipt also queries Git."""
import json
import sqlite3
import stat
import subprocess

from . import brief
from .history import History, MARKER
from .storage import HistoryError, git

COVERAGE = "不含 Git 忽略的未跟踪文件、AGENT_HANDOFF.md、.hander/、本机钩子及 t3.json"


def peek(history, full=False, selected=None, *, context=True):
    with history.readonly() as db:
        route = history.route_row(db)
        node = history.node(db, selected) if selected else history.tip(db, route)
        result = dict(project=history.root.name, route=route["name"], enabled=history.enabled(db),
                      owner=(route["owner"] or "").partition(":")[0], pending=bool(history.pending(db)),
                      tip=route["tip"], node=None, open=None)
        if node:
            result.update(node=node["id"], created=node["created"], kind=node["kind"],
                          check=brief.result(node), level=brief.level(node),
                          files=len(node["files"]), changed=node.get("changed_files"),
                          base=node["base"], open=len(brief.ticket_list(node)) if node.get("issues") else None,
                          summary=brief.clip(node["summary"], 180), related=node.get("related", {}),
                          review_of=node.get("review_of"))
        if selected or not context:
            return result
        result["context"] = history.context(db, short=not full)
        return result


def backlog(item):
    return "未登记问题" if item["open"] is None else f'未结 {item["open"]}'


def state(item):
    if item.get("pending"):
        return "待补存"
    if not item["enabled"]:
        return "已暂停"
    return item["owner"] + " 占用" if item["owner"] else "空闲"


def receipt(history, node, as_json=False, review=False):
    # stdout remains a bare ID for scripts using the original interface.
    import sys
    if not as_json:
        print(node)
    try:
        record = peek(history, selected=node)
        record.update(coverage=COVERAGE, route_state=state(record))
        if not review:
            try:
                with history.readonly() as db:
                    trusted = history.trusted_git(db)
                raw = git(history.root, "--no-optional-locks", "status", "--porcelain=v1",
                          "--untracked-files=normal", trusted=trusted).stdout
                record["git"] = "有改动或未跟踪文件" if raw else "干净"
            except (HistoryError, subprocess.SubprocessError, OSError):
                record["git"] = "未核实"
        if as_json:
            print(json.dumps(record, ensure_ascii=False))
            return
        line = (f'{record["project"]} · {record["route_state"]} · {record["files"]} 个文件'
                f' · {record["check"]} · {backlog(record)}')
        if record["tip"] != node:
            line += " · 该回执对应历史节点"
        if review:
            line += f' · 复验 {record["review_of"]}，沿用原快照'
        else:
            line += f' · Git {record["git"]} · {COVERAGE}'
        print(line, file=sys.stderr)
    except (OSError, sqlite3.Error, HistoryError, KeyError, ValueError) as exc:
        # Reporting is post-commit. Retrying a successful write could duplicate it.
        if as_json:
            print(json.dumps({"node": node, "receipt_error": str(exc)}, ensure_ascii=False))
        else:
            print(f"节点已保存，回执详情未读出 · {exc}", file=sys.stderr)


def print_peek(history, args):
    data = peek(history, args.full)
    if args.json:
        print(json.dumps(data, ensure_ascii=False))
    else:
        print(f'{data["route"]} · {state(data)} · {backlog(data)}')
        print(data["context"])


def list_issues(history, args):
    rows = []
    with history.readonly() as db:
        node = history.tip(db, history.route_row(db))
        if args.history:
            seen = set()
            while node and node["id"] not in seen:
                seen.add(node["id"])
                item = node.get("issues", {}).get(args.history)
                if item and item["at"] == node["id"]:
                    rows.append(dict(item, id=args.history, by=node["actor"].get("platform"),
                                     time=node["created"], proof=node.get("proof", ""),
                                     reviewed=node.get("review_of")))
                parent = node.get("recovered_from") or node["parent"]
                node = history.node(db, parent) if parent else None
        elif node:
            rows = [dict(item, id=key) for key, item in brief.ticket_list(node, args.all)]
    if args.json:
        print(json.dumps(rows, ensure_ascii=False))
        return
    for row in rows:
        print(row["id"], brief.STATES[row["state"]], row["note"], "·", row["at"])
        if args.history:
            print(" ", row["time"], row["by"], row["proof"])
    if not rows:
        print("没有符合条件的问题记录。")


def workspace(root, limit=12, offset=0):
    if not 1 <= limit <= 100 or offset < 0:
        raise HistoryError("limit 为 1 到 100，offset 不得为负")
    root = root.resolve()
    folders = []
    for folder in [root, *sorted(root.iterdir(), key=lambda d: d.name.casefold())]:
        if folder != root and folder.name.startswith("."):
            continue
        try:
            if not folder.is_dir() or folder.is_symlink() or getattr(
                    folder.lstat(), "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                continue
            marker = folder / MARKER
            if marker.is_file() and marker.resolve().is_relative_to(folder):
                folders.append(folder)
        except OSError:
            continue
    items = []
    for folder in folders[offset:offset+limit]:
        try:
            item = peek(History(folder), context=False)
            item["route_state"] = state(item)
            items.append(item)
        except (OSError, HistoryError, sqlite3.Error, ValueError, KeyError, TypeError, AttributeError) as exc:
            items.append({"project": folder.name, "error": str(exc)})
    visible = {item["project"]: item["node"] for item in items if item.get("node")}
    for item in items:
        if item.get("related"):
            item["comparison"] = {key: ("本页未核对" if key not in visible else
                                        "相同" if visible[key] == node else "节点已变")
                                  for key, node in item["related"].items()}
    return dict(total=len(folders), offset=offset, projects=items)


def print_workspace(args):
    view = workspace(args.project, args.limit, args.offset)
    if args.json:
        print(json.dumps(view, ensure_ascii=False))
        return
    print(f'本层项目 {view["total"]}，本页 {len(view["projects"])}')
    for row in view["projects"]:
        if "error" in row:
            print(row["project"], "· 无法读取 ·", row["error"])
            continue
        print(row["project"], "·", row["route_state"], "·", row["node"] or "无节点",
              "·", row.get("check", ""), "·", backlog(row))
        if row["node"]:
            print(" ", brief.clip(row["summary"], 94))
            if row["related"]:
                links = (f'{k}@{v[:12]} ({row["comparison"][k]})' for k,v in row["related"].items())
                print("  关联版本", brief.clip(" ".join(links), 160))
    if (end := view["offset"] + len(view["projects"])) < view["total"]:
        print(f"后续项目使用 --offset {end}")
