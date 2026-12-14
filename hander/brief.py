"""A small, bounded handoff view. Workflow data travels with the immutable node."""
import re

from .storage import HistoryError, identifier

STATES = {"open": "待处理", "implemented": "已实现", "tested": "已自测",
          "live": "待实机", "partial": "部分解决", "failed": "验收失败",
          "passed": "验收通过", "confirmed": "用户确认"}
CLOSED = {"passed", "confirmed"}
ORDER = ("failed", "partial", "open", "live", "implemented", "tested", "passed", "confirmed")


def text(value, length=500):
    if not isinstance(value, str) or not value.strip() or len(value) > length or "\x00" in value:
        raise HistoryError(f"文字须为 1 到 {length} 个字符")
    return value.strip()


def key(value):
    if not isinstance(value, str) or not re.fullmatch(r"[\w.-]{1,48}", value):
        raise HistoryError("编号只能含文字、数字、点、横线或下划线，最多 48 个字符")
    return value


def project_name(value):
    name = text(value, 100)
    if "/" in name or "\\" in name or not name.isprintable():
        raise HistoryError("项目使用单行目录名")
    return name


def clip(value, n):
    s = " ".join(str(value).split())
    return s if len(s) <= n else s[:n-1] + "…"


def patch_from(args):
    """Only explicit options change the board. Free text never closes tickets."""
    review = args.action == "review"
    patch = {}
    for name in ("proof", "risk", "next"):
        value = getattr(args, name, None)
        if value:
            patch[name] = text(value)
    if args.check:
        if args.check in CLOSED and not review:
            raise HistoryError("验收结论需要 review 绑定被验节点和证据")
        if args.check == "tested" and not patch.get("proof"):
            raise HistoryError("请用 --proof 简述自测依据")
        patch["check"] = args.check
    for issue, status, note in args.issue:
        if status not in STATES or (not review and status in CLOSED):
            raise HistoryError("无效的问题状态。passed 和 confirmed 只用于 review")
        if status == "tested" and not patch.get("proof"):
            raise HistoryError("请用 --proof 简述自测依据")
        if key(issue) in patch.setdefault("issues", {}):
            raise HistoryError("同一问题本轮只能提交一次")
        patch["issues"][issue] = {"state": status, "note": text(note)}
    if review and args.check != "confirmed" and any(
            i["state"] == "confirmed" for i in patch.get("issues", {}).values()):
        raise HistoryError("仅用户确认的复验可以标记 confirmed")
    if review and args.check in CLOSED and any(
            i["state"] not in CLOSED for i in patch.get("issues", {}).values()):
        raise HistoryError("本次仍有未通过的问题，请用 partial 或 failed")
    for name, value in getattr(args, "rule", []):
        patch.setdefault("rules", {})[key(name)] = text(value, 240)
    for name in getattr(args, "forget_rule", []):
        patch.setdefault("rules", {})[key(name)] = None
    for name, node_id in args.related:
        patch.setdefault("related", {})[project_name(name)] = identifier(node_id)
    for name in getattr(args, "unlink", []):
        patch.setdefault("related", {})[project_name(name)] = None
    return patch


def validate_metadata(node):
    """Validate optional fields on older/newer imported snapshots before materializing files."""
    if "check" in node and (not isinstance(node["check"], str) or node["check"] not in STATES):
        raise HistoryError("出门包的验证状态无效")
    for field in ("next", "risk", "proof"):
        if field in node:
            text(node[field])
    for group in ("related", "issues", "rules"):
        if not isinstance(node.get(group, {}), dict):
            raise HistoryError("出门包交接字段格式无效")
    for name, target in node.get("related", {}).items():
        project_name(name)
        identifier(target)
    for name, rule in node.get("rules", {}).items():
        key(name)
        text(rule, 240)
    for name, issue in node.get("issues", {}).items():
        key(name)
        if not isinstance(issue, dict) or not isinstance(issue.get("state"), str) or issue["state"] not in STATES:
            raise HistoryError("出门包的问题状态无效")
        text(issue["note"])
        identifier(issue["at"])
    if "review_of" in node:
        if identifier(node["review_of"]) != node.get("parent") or node["kind"] != "review":
            raise HistoryError("复验记录没有对应的来源节点")
    if node.get("check") in CLOSED and not node.get("review_of"):
        raise HistoryError("验收结论缺少复验来源")


def inherit(node, source, patch=None):
    """Keep current decisions; older reasons and proof stay at their source node."""
    source, patch = source or {}, patch or {}
    for group in ("issues", "rules", "related"):
        current = dict(source.get(group, {}))
        for name, value in patch.get(group, {}).items():
            if value is None:
                current.pop(name, None)
            elif group == "issues":
                current[name] = dict(value, at=node["id"])
            else:
                current[name] = value
        if current:
            node[group] = current
    for field in ("check", "next", "risk", "proof"):
        if field in patch:
            node[field] = patch[field]
    if node["kind"] in ("review", "verification", "restore"):
        for field in ("next", "risk"):
            if field not in node and source.get(field):
                node[field] = source[field]


def ticket_list(node, include_closed=False):
    issues = node.get("issues", {})
    return sorted(((k, item) for k, item in issues.items()
                   if include_closed or item["state"] not in CLOSED),
                  key=lambda pair: (ORDER.index(pair[1]["state"]), pair[0]))


def level(node):
    if any(node.get(k) for k in ("rules", "related", "risk", "review_of")) or ticket_list(node):
        return "detailed"
    return "detailed" if node.get("changed_files", 0) >= 8 and node["kind"] != "baseline" else "brief"


def result(node):
    check = node.get("check")
    if check:
        return STATES[check]
    if node.get("evidence"):
        return "验证记录 " + clip(node["evidence"][0]["status"], 28)
    return "未单列验证"


def compact(node, root, legacy=False):
    if not node:
        return "暂无接手节点。"
    detailed = level(node) == "detailed"
    author = clip(node.get("actor", {}).get("platform", "未知"), 32)
    lines = [f'{root.name} · {node["id"]} · {author} · {result(node)}',
             clip(node["summary"], 260 if detailed else 180)]
    if node.get("review_of"):
        lines.append("复验对象 · " + node["review_of"][:12] + " · " + clip(node.get("proof", ""), 80))
    if node.get("request") and node["kind"] != "review":
        lines.append("原请求摘录 · " + clip(node["request"], 90))
    for field, title in (("next", "下一步"), ("risk", "风险")):
        if node.get(field):
            lines.append(title + " · " + clip(node[field], 100))
    opened = ticket_list(node)
    if opened:
        labels = [f'{k} {STATES[i["state"]]} {clip(i["note"], 44)}' for k, i in opened[:3]]
        lines.append(f"未结 {len(opened)} · " + " / ".join(labels))
    if node.get("rules"):
        lines.append("约束 · " + clip(" / ".join(node["rules"].values()), 140))
    if node.get("related"):
        lines.append("关联 · " + clip(" / ".join(f"{k}@{v[:8]}" for k,v in node["related"].items()), 80))
    if legacy:
        lines.append("另见 AGENT_HANDOFF.md")
    if detailed or "…" in "".join(lines):
        lines.append("按需查 issues 或 peek --full。")
    return "\n".join(lines)


def expanded(node):
    lines = []
    for k, label in (("review_of", "复验对象"), ("next", "下一步"), ("risk", "风险"), ("proof", "依据")):
        if node.get(k):
            lines.append(label + " · " + node[k])
    for k, v in node.get("rules", {}).items():
        lines.append(f"约束 {k} · {v}")
    for k, v in node.get("related", {}).items():
        lines.append(f"关联 {k} · {v}")
    for k, issue in ticket_list(node):
        lines.append(f'{k} {STATES[issue["state"]]} · {issue["note"]}')
    return "\n".join(lines)
