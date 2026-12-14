import hmac
import html
import secrets
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from . import adapters, brief, transfer
from .storage import HistoryError


STYLES = """
:root{color-scheme:light;font-family:'Microsoft YaHei UI',system-ui,sans-serif;background:#edf0eb;color:#23312b}
*{box-sizing:border-box}body{margin:0}header{background:#213b30;color:#fff;padding:2rem 5vw}
header small{color:#d1e4d7;overflow-wrap:anywhere}h1{margin:.45rem 0;font-size:1.85rem}main{max-width:1200px;margin:auto;padding:1.3rem}
.layout{display:grid;grid-template-columns:minmax(225px,1fr) minmax(0,3fr);gap:1rem}section,aside,details{background:#fff;border:1px solid #ccd7cf;border-radius:10px;padding:1rem;margin-bottom:1rem}
h2{font-size:1.16rem;margin:.15rem 0 1rem}a{color:#145c42}a:hover{text-decoration:none}label{display:block;margin:.5rem 0}
button,input,select{border:1px solid #8ca396;padding:.5rem .7rem;border-radius:5px;font:inherit}
input:not([type=checkbox]),select{width:100%}button{background:#18583e;color:white;cursor:pointer;margin:.2rem 0}
.muted{color:#4c6056}.nodes li{margin:0 0 1rem;border-left:3px solid #9fb6a8;padding:.25rem .75rem;list-style:none}
.nodes{padding-left:0}pre{white-space:pre-wrap;overflow-wrap:anywhere;background:#f3f6f3;border-radius:6px;padding:.75rem}
.overview{border-top:4px solid #297350;overflow-wrap:anywhere}
.items{padding:0;list-style:none}.items li{display:grid;grid-template-columns:minmax(7rem,auto) 1fr;gap:1rem;padding:.6rem 0;border-top:1px solid #e1e9e4}
.items b{color:#226249}.items .alert{color:#933b18}.overview details{border:0;padding:0;margin:.65rem 0}
summary{cursor:pointer;color:#215a45}.status{background:#ddede0;color:#173c28;border-radius:6px;padding:.65rem}form{margin:0 0 .6rem}hr{border:0;border-top:1px solid #dae1dc}
@media(max-width:680px){.layout{display:block}}"""


def esc(value):
    return html.escape(str(value), quote=True)


def shell(title, directory, body):
    return ('<!doctype html><html lang="zh-CN"><meta charset="utf-8">'
            '<meta name="viewport" content="width=device-width, initial-scale=1">'
            f'<title>{esc(title)}</title><style>{STYLES}</style>'
            f'<header><small>{esc(directory)}</small><h1>{esc(title)}</h1></header>'
            f'<main>{body}</main></html>')


def field(name, label, value="", required=True):
    return (f'<label>{esc(label)}<input name="{name}" value="{esc(value)}" '
            f'{"required" if required else ""}></label>')


def form(action, button, fields=""):
    return (f'<form method="post"><input type="hidden" name="action" value="{action}">'
            f'{fields}<button>{esc(button)}</button></form>')


def hidden(name, value):
    return f'<input type="hidden" name="{name}" value="{esc(value)}">'


def overview(node):
    if not node:
        return ""
    opened = brief.ticket_list(node)
    backlog = f"未结 {len(opened)} 项" if node.get("issues") else "未登记问题"
    heading = "复验记录" if node.get("review_of") else "接手概览"
    result = (f'<section class="overview"><h2>{heading} · {esc(brief.result(node))}</h2>'
              f'<a href="?node={esc(node["id"])}">{esc(node["id"][:12])}</a> · '
              f'{node["file_count"]} 个文件 · {backlog}')
    for field, title in (("review_of", "复验对象"), ("proof", "验证依据"), ("risk", "注意"), ("next", "下一步")):
        if node.get(field):
            result += f'<p><b>{title}</b>　{esc(node[field])}</p>'
    for group, title in (("rules", "长期约束"), ("related", "关联版本")):
        if values := node.get(group):
            result += f'<details><summary>{title} · {len(values)}</summary>'
            result += "".join(f"<p>{esc(k)}　{esc(v)}</p>" for k, v in values.items()) + "</details>"
    for closed, title in ((False, "仍需处理"), (True, "已结记录，结论仅对应当次版本")):
        rows = [(key, item) for key, item in brief.ticket_list(node, True)
                if (item["state"] in brief.CLOSED) == closed]
        if not rows:
            continue
        result += ('<details' + ('' if closed else ' open') +
                   f'><summary>{title} · {len(rows)}</summary><ul class="items">')
        for key, item in rows:
            style = 'alert' if item["state"] in {"failed", "partial"} else ''
            result += (f'<li><b class="{style}">{esc(key)} · {esc(brief.STATES[item["state"]])}</b>'
                       f'<span>{esc(item["note"])}　<a href="?node={esc(item["at"])}">依据</a></span></li>')
        result += "</ul></details>"
    return result + "</section>"


def timeline(history, detail, notice=""):
    view = history.status()
    route = view["route"]
    switch = form("toggle", "关闭项目记录" if view["enabled"] else "开启项目记录")
    holder = route["owner"].split(":")[0] if route["owner"] else "空闲"
    side = (f'<aside><h2>{esc(route["name"])}</h2><p class="status">'
            f'{"记录已开启" if view["enabled"] else "只聊天"}</p>{switch}'
            f'<p>路线状态 · {esc(holder)}</p>')
    if route["owner"]:
        pending = view["pending"]
        confirm = (hidden("owner", route["owner"]) + hidden("event", route["event"]) +
                   '<label><input type="checkbox" name="confirmed" value="yes" required>'
                   '原会话和后台任务已停止写文件</label>')
        side += ('<details' + (' open' if pending else '') + '><summary>恢复中断的交接</summary>')
        if pending:
            side += f'<p>{esc(pending["error"])}</p>'
        if not view["git_trusted"]:
            side += form("trust-git", "授权当前 Git 工作目录",
                         '<label><input type="checkbox" name="confirmed" value="yes" required>'
                         '我信任这个工作目录</label>')
        side += form("recover", "补存成果并交接", confirm)
        side += form("release", "仅释放占用", confirm) + '</details>'
    side += '<hr><h2>项目路线</h2><ul>'
    for item in view["routes"]:
        dest = item["tip"] or item["start"]
        link = f'<a href="?node={dest}">{esc(item["name"])}</a>' if dest else esc(item["name"])
        side += f'<li>{link}<br><small>{esc(item["directory"])}</small></li>'
    side += '</ul><hr><h2>NAS 归档</h2>' + form("nas", "设置目录", field("path", "归档目录", view["archive"] or ""))
    side += form("archive", "归档历史") + form("evict", "归档并释放旧缓存")
    side += '</aside>'
    selected = detail or route["tip"]
    contents = overview(next((node for node in view["nodes"] if node["id"] == selected), None))
    if notice:
        contents += f'<p class="status">{esc(notice)}</p>'
    if detail:
        with history.connect() as db:
            node = history.node(db, detail)
        compare_options = "".join(
            f'<option value="{item["id"]}">{esc(item["created"][:16])} · {esc(item["summary"][:45])}</option>'
            for item in view["nodes"] if item["id"] != detail
        )
        contents += (f'<section><h2>历史节点 {detail[:12]}</h2><p>{esc(node["created"])}</p>'
                     f'<pre>{esc(node["summary"])}</pre>')
        if node.get("request"):
            contents += f'<details><summary>当时的用户请求</summary><pre>{esc(node["request"])}</pre></details>'
        contents += '<ul>'
        for index, evidence in enumerate(node["evidence"]):
            contents += (f'<li>{esc(evidence["status"])} · {esc(evidence["label"])} '
                         f'<a href="?node={detail}&amp;evidence={index}">查看输出</a></li>')
        if not node["evidence"]:
            contents += '<li>未保存验证结果</li>'
        contents += '</ul>'
        source = hidden("node", detail)
        suggested_directory = history.root.with_name(f"{history.root.name}-route-{detail[:6]}")
        contents += form("fork", "从此处试新方向", source +
                         field("name", "路线名称", "新方向") +
                         field("path", "新工作目录", suggested_directory))
        contents += form("export", "导出出门包", source + field("path", "保存到 ZIP 文件"))
        contents += form("compare", "比较所选版本", source +
                         '<label>对比节点<select name="right">' + compare_options + '</select></label>')
        contents += '</section>'
    contents += '<section><h2>项目时间线</h2><ul class="nodes">'
    names = {item["id"]: item["name"] for item in view["routes"]}
    for node in view["nodes"]:
        key = node["id"]
        parent = node["parent"]
        parent_link = f' · <a href="?node={parent}">前一节点 {parent[:8]}</a>' if parent else ""
        contents += (f'<li><a href="?node={key}">{esc(brief.clip(node["summary"], 150))}</a><br>'
                     f'<small class="muted">{esc(names.get(node["route"], "导入历史"))} · '
                     f'{esc(node["actor"].get("platform", "未知"))} · {esc(node["created"][:16])} · '
                     f'{node["file_count"]} 个文件 · {esc(brief.result(node))}{parent_link}</small></li>')
    if not view["nodes"]:
        contents += '<li>启用记录后，工作轮和主动保存的阶段会显示在这里。</li>'
    contents += '</ul></section>'
    return shell("项目交接与历史", history.root, f'<div class="layout">{side}<article>{contents}</article></div>')


def compare(history, left, right):
    with history.connect() as db:
        first, second = history.node(db, left), history.node(db, right)
    files = sorted(first["files"].keys() | second["files"].keys())
    changed = [name for name in files if first["files"].get(name) != second["files"].get(name)]
    sides = []
    for item in (first, second):
        evidence = "\n".join(f'{ev["status"]} · {ev["label"]}' for ev in item["evidence"])
        sides.append(f'<h2>{item["id"][:12]}</h2><pre>{esc(item["summary"])}\n{esc(evidence or "未验证")}</pre>')
    content = ''.join(sides) + f'<h2>{len(changed)} 个不同文件</h2><ul>'
    for name in changed:
        versions = []
        for node in (first, second):
            entry = node["files"].get(name)
            if not entry:
                versions.append([])
                continue
            try:
                key = entry[0]
                if not history.blobs.path(key).is_file():
                    from .transfer import open_archive
                    with history.connect(True) as db:
                        open_archive(history, db).copy_to(key, history.blobs)
                with gzip.open(history.blobs.path(key), "rb") as stream:
                    data = stream.read(100001)
                if len(data) > 100000 or b"\x00" in data:
                    raise ValueError("文件较大或为二进制，可从该节点还原查看")
                versions.append(data.decode("utf-8").splitlines())
            except (OSError, ValueError, HistoryError) as exc:
                content += f'<li>{esc(name)} · {esc(exc)}</li>'
                break
        if len(versions) == 2:
            lines = list(difflib.unified_diff(*versions, fromfile=left[:12], tofile=right[:12], lineterm=""))
            content += (f'<li><details><summary>{esc(name)}</summary>'
                        f'<pre>{esc(chr(10).join(lines[:500]) or "内容相同，文件权限不同")}</pre></details></li>')
    return shell("版本比较", history.root, '<section><a href="?">返回时间线</a>' + content + '</ul></section>')


def serve(history, browser):
    token = secrets.token_urlsafe(28)
    page = f"/{token}/"

    class Handler(BaseHTTPRequestHandler):
        def send_page(self, content, code=200):
            data = content.encode()
            self.send_response(code)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Security-Policy",
                             "default-src 'none'; style-src 'unsafe-inline'; form-action 'self'; frame-ancestors 'none'")
            self.end_headers()
            self.wfile.write(data)

        def permitted(self):
            return (self.headers.get("Host") == f"127.0.0.1:{self.server.server_port}"
                    and hmac.compare_digest(urlsplit(self.path).path.encode(), page.encode()))

        def do_GET(self):
            if not self.permitted():
                self.send_error(404)
                return
            args = parse_qs(urlsplit(self.path).query)
            detail = args.get("node", [None])[0]
            try:
                if "evidence" in args:
                    with history.connect(True) as db:
                        node = history.node(db, detail)
                        history.localize(db, [node])
                        evidence = node["evidence"][int(args["evidence"][0])]
                        with gzip.open(history.blobs.path(evidence["hash"]), "rb") as stream:
                            body = stream.read(1024 * 1024).decode("utf-8", "replace")
                    self.send_page(shell("验证输出", history.root,
                                         f'<section><a href="?node={detail}">返回节点</a>'
                                         f'<p>{esc(evidence["label"])}</p><pre>{esc(body)}</pre></section>'))
                else:
                    self.send_page(timeline(history, detail))
            except (HistoryError, OSError, ValueError, IndexError, KeyError) as exc:
                self.send_page(timeline(history, None, str(exc)), 400)

        def do_POST(self):
            if not self.permitted() or self.headers.get("Origin") != f"http://127.0.0.1:{self.server.server_port}":
                self.send_error(403)
                return
            try:
                count = int(self.headers.get("Content-Length", "0"))
                if not 0 < count <= 32768:
                    raise HistoryError("请求大小无效")
                options = {k: v[0] for k, v in parse_qs(self.rfile.read(count).decode()).items()}
                action = options["action"]
                detail = options.get("node")
                notice = "已保存"
                if action == "toggle":
                    with history.connect() as db:
                        enabled = history.enabled(db)
                    history.configure(not enabled)
                elif action == "release" and options.get("confirmed") == "yes":
                    if not history.release(options["owner"], options["event"]):
                        raise HistoryError("路线占用已经变化，请刷新后再操作")
                    notice = "已释放占用"
                elif action == "trust-git" and options.get("confirmed") == "yes":
                    history.trust_git()
                    notice = "已授权当前工作目录"
                elif action == "recover" and options.get("confirmed") == "yes":
                    node = history.recover(options["owner"], options["event"])
                    notice = f"已补存节点 {node[:12]}，路线已交出" if node else "文件与上次保存一致，路线已交出"
                elif action == "nas":
                    transfer.set_archive(history, Path(options["path"]))
                elif action in {"archive", "evict"}:
                    count, size = transfer.archive(history, evict=action == "evict")
                    notice = f"新增归档 {count} 个节点，释放本地 {size:,} 字节"
                elif action == "fork":
                    child = history.fork(detail, Path(options["path"]), options["name"])
                    adapters.merge_install(child)
                    notice = f"路线已建立。请在 Codex 或反重力打开 {child.root}"
                elif action == "export":
                    transfer.export(history, detail, Path(options["path"]))
                    notice = f"出门包已保存到 {options['path']}"
                elif action == "compare":
                    self.send_page(compare(history, detail, options["right"]))
                    return
                else:
                    raise HistoryError("未知操作")
                self.send_page(timeline(history, detail, notice))
            except (HistoryError, OSError, ValueError, KeyError) as exc:
                self.send_page(timeline(history, None, str(exc)), 400)

        def log_message(self, *_):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        url = f"http://127.0.0.1:{server.server_port}{page}"
        print(url, flush=True)
        if browser:
            webbrowser.open(url)
        server.serve_forever()
import difflib
import gzip
