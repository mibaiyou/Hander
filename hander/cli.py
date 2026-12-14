import argparse
import json
import sqlite3
import subprocess
import sys
import zipfile
from pathlib import Path

from . import adapters, brief, overview, transfer
from .history import History, find_root
from .storage import HistoryError


def arguments():
    parser = argparse.ArgumentParser(prog="hander", description="跨客户端项目交接与历史")
    parser.add_argument("--project", default=".", type=Path, help="项目或工作目录")
    sub = parser.add_subparsers(dest="action", required=True)
    init = sub.add_parser("init", help="登记项目")
    init.add_argument("--name")
    init.add_argument("--install", action="store_true")
    init.add_argument("--enable", action="store_true")
    init.add_argument("--state", type=Path, help="自定义本机数据目录，应在工作区外")
    for name in ("install", "uninstall", "on", "off", "status", "trust-git"):
        sub.add_parser(name)
    hand = sub.add_parser("handoff", help="核对中断状态后读取简报")
    hand.add_argument("--full", action="store_true")
    peek = sub.add_parser("peek", help="只读查看已存进度，不补存或接管")
    peek.add_argument("--full", action="store_true")
    issues = sub.add_parser("issues", help="查看本路线未结问题")
    filt = issues.add_mutually_exclusive_group()
    filt.add_argument("--all", action="store_true")
    filt.add_argument("--history", metavar="ID")
    workspace = sub.add_parser("workspace", help="只读汇总本目录和直接子项目")
    workspace.add_argument("--limit", type=int, default=12)
    workspace.add_argument("--offset", type=int, default=0)
    recover = sub.add_parser("recover", help="补存已结束的工作，并释放路线")
    recover.add_argument("--confirmed-idle", action="store_true", required=True)
    recover.add_argument("--summary")
    save = sub.add_parser("save")
    save.add_argument("--summary", required=True)
    save.add_argument("--owner")
    save.add_argument("--finish", action="store_true",
                      help="保存并交出写入权，适用于这轮已确认完成")
    handoff = sub.add_parser("handoff-save", help="保存项目交接，默认立即交出写入权")
    handoff.add_argument("--summary", required=True)
    handoff.add_argument("--owner")
    handoff.add_argument("--event")
    handoff.add_argument("--keep-working", action="store_true")
    handoff.add_argument("--require-file", action="append", default=[], metavar="PATH",
                         help="必须在快照内的项目相对路径，可重复")
    handoff.add_argument("--rule", nargs=2, action="append", default=[], metavar=("ID","TEXT"))
    handoff.add_argument("--forget-rule", action="append", default=[], metavar="ID")
    handoff.add_argument("--unlink", action="append", default=[], metavar="NAME")
    review = sub.add_parser("review", help="给确切节点记录复验，不采集工作文件或接管写入权")
    review.add_argument("--node", required=True)
    review.add_argument("--by", required=True)
    review.add_argument("--summary", required=True)
    for target in (handoff, review):
        is_review = target is review
        choices = ("passed", "failed", "partial", "live", "confirmed") if is_review else (
            "open", "implemented", "tested", "live", "partial", "failed")
        target.add_argument("--check", choices=choices, required=is_review)
        target.add_argument("--proof", required=is_review, help="验证方法和结果，或证据位置")
        target.add_argument("--next")
        target.add_argument("--risk")
        target.add_argument("--issue", action="append", nargs=3, default=[], metavar=("ID","STATE","NOTE"))
        target.add_argument("--related", action="append", nargs=2, default=[], metavar=("NAME","NODE"))
    for target in (handoff, review, issues, peek, workspace):
        target.add_argument("--json", action="store_true")
    verify = sub.add_parser("verify")
    verify.add_argument("--owner")
    verify.add_argument("--timeout", type=int, default=300)
    verify.add_argument("program", nargs=argparse.REMAINDER)
    attach = sub.add_parser("attach")
    attach.add_argument("file", type=Path)
    attach.add_argument("--label", required=True)
    attach.add_argument("--owner")
    release = sub.add_parser("release")
    release.add_argument("--confirmed-idle", action="store_true", required=True)
    fork = sub.add_parser("fork")
    fork.add_argument("node")
    fork.add_argument("target", type=Path)
    fork.add_argument("--name", required=True)
    fork.add_argument("--install", action="store_true")
    restore = sub.add_parser("restore")
    restore.add_argument("node")
    restore.add_argument("--apply", action="store_true")
    info = sub.add_parser("show")
    info.add_argument("node")
    ev = sub.add_parser("evidence")
    ev.add_argument("node")
    ev.add_argument("index", type=int)
    ev.add_argument("--output", type=Path)
    location = sub.add_parser("nas")
    location.add_argument("directory", type=Path)
    archive = sub.add_parser("archive")
    archive.add_argument("--keep", type=int, default=5)
    archive.add_argument("--evict", action="store_true")
    package = sub.add_parser("export")
    package.add_argument("node")
    package.add_argument("output", type=Path)
    unpack = sub.add_parser("import")
    unpack.add_argument("package", type=Path)
    unpack.add_argument("target", type=Path)
    unpack.add_argument("--name", required=True)
    unpack.add_argument("--install", action="store_true")
    ui = sub.add_parser("ui")
    ui.add_argument("--no-browser", action="store_true")
    callback = sub.add_parser("hook")
    callback.add_argument("surface", choices=adapters.LABEL)
    callback.add_argument("event")
    return parser.parse_args()


def emit(value):
    print(json.dumps(value, ensure_ascii=False, indent=2))


def save_handoff(a):
    from .storage import repository

    patch = brief.patch_from(a)
    brief.text(a.summary, 8000)
    required = [p.replace("\\", "/").removeprefix("./") for p in a.require_file]

    try:
        root = find_root(a.project)
    except HistoryError:
        root = repository(a.project.resolve())
        if not root:
            raise HistoryError("请在当前项目的 Git 工作目录中保存交接")
        history = History.initialize(root, root.name)
        adapters.merge_install(history)
        history.configure(True)
    else:
        history = History(root)
        adapters.use_local_git(history)
        if not a.owner:
            history.reconcile()
        with history.connect() as db:
            if not history.enabled(db):
                raise HistoryError("项目记录已关闭。明确要恢复时先运行 on。")
        adapters.merge_install(history)
    actor = {"platform": a.owner.split(":", 1)[0] if a.owner else "本机", "session": a.owner}
    node = history.checkpoint(kind="stage", actor=actor, summary=a.summary, owner=a.owner,
                              event=a.event, explicit=True, release=not a.keep_working,
                              settle=bool(a.event), patch=patch, required=required)
    if not node:
        raise HistoryError("交接未保存，当前会话或路线已变化")
    overview.receipt(history, node, a.json)


def run(a):
    if a.action == "workspace":
        overview.print_workspace(a)
        return 0
    if a.action in {"peek", "issues", "review"}:
        history = History(a.project)
        if a.action == "peek":
            overview.print_peek(history, a)
        elif a.action == "issues":
            overview.list_issues(history, a)
        else:
            node = history.review(a.node, a.by, a.summary, brief.patch_from(a))
            overview.receipt(history, node, a.json, review=True)
        return 0
    if a.action == "hook":
        adapters.hook_stdio(a.surface, a.event)
        return 0
    if a.action == "handoff-save":
        save_handoff(a)
        return 0
    if a.action == "init":
        history = History.initialize(a.project, a.name or a.project.resolve().name, a.state)
        if a.install:
            adapters.merge_install(history)
        if a.enable:
            history.configure(True)
        print(history.root)
        return 0
    if a.action == "import":
        history = transfer.import_pack(a.package, a.target, a.name)
        if a.install:
            adapters.merge_install(history)
        print(history.root)
        return 0
    history = History(a.project)
    adapters.use_local_git(history)
    if a.action == "install":
        adapters.merge_install(history)
    elif a.action == "uninstall":
        history.configure(False)
        adapters.uninstall(history)
    elif a.action in {"on", "off"}:
        history.configure(a.action == "on")
    elif a.action == "handoff":
        history.reconcile()
        with history.connect() as db:
            print(history.context(db, short=not a.full))
    elif a.action == "trust-git":
        history.trust_git()
        print(f"本机 Hander 已授权此 Git 工作目录：{history.root}")
    elif a.action == "recover":
        with history.connect() as db:
            route = history.route_row(db)
        node = history.recover(route["owner"], route["event"], a.summary)
        print(node or "文件与上次保存一致，路线已交出")
    elif a.action == "status":
        emit(history.status())
    elif a.action == "save":
        actor = {"platform": a.owner.split(":")[0] if a.owner else "本机", "session": a.owner}
        node = history.checkpoint(kind="stage", actor=actor, summary=a.summary,
                                  owner=a.owner, explicit=True, release=a.finish)
        print(node or "项目记录已关闭")
    elif a.action == "release":
        history.release()
    elif a.action == "verify":
        program = a.program[1:] if a.program[:1] == ["--"] else a.program
        if not program:
            raise HistoryError("请在 -- 后输入可执行程序及参数")
        status, node = history.verify(a.owner, program, a.timeout)
        emit({"exit_code": status, "checkpoint": node})
        return status
    elif a.action == "attach":
        print(history.attach(a.owner, a.file, a.label))
    elif a.action == "show":
        with history.connect() as db:
            emit(history.node(db, a.node))
    elif a.action == "evidence":
        with history.connect(True) as db:
            node = history.node(db, a.node)
            key = node["evidence"][a.index]["hash"]
            history.localize(db, [node])
            if a.output:
                with a.output.open("xb") as out:
                    history.blobs.consume(key, out)
            else:
                history.blobs.consume(key, sys.stdout.buffer)
    elif a.action == "fork":
        child = history.fork(a.node, a.target, a.name)
        if a.install:
            adapters.merge_install(child)
        print(child.root)
    elif a.action == "restore":
        if a.apply:
            restored, rescue = history.restore(a.node)
            emit({"restored": restored, "rescue": rescue})
        else:
            with history.connect() as db:
                node = history.node(db, a.node)
                _, files = history.snapshot(db)
            emit([name for name in sorted(set(files) | set(node["files"]))
                  if files.get(name) != node["files"].get(name)])
    elif a.action == "nas":
        transfer.set_archive(history, a.directory)
    elif a.action == "archive":
        if a.keep < 1:
            raise HistoryError("请至少保留一个近期节点")
        count, size = transfer.archive(history, a.keep, a.evict)
        emit({"archived": count, "freed_bytes": size})
    elif a.action == "export":
        transfer.export(history, a.node, a.output)
    elif a.action == "ui":
        from .ui import serve
        serve(history, not a.no_browser)
    return 0


def main():
    for stream in (sys.stdin, sys.stdout, sys.stderr):
        stream.reconfigure(encoding="utf-8")
    try:
        return run(arguments())
    except (HistoryError, OSError, ValueError, KeyError, IndexError,
            sqlite3.Error, subprocess.SubprocessError, zipfile.BadZipFile) as exc:
        print(f"Hander：{exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130
