"""Install only this skill. No project registration, hook installation or network."""
import argparse
import os
from pathlib import Path
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / "skills" / "hander-handoff"
FILES = ("references/details.md", "SKILL.md")
CLIENTS = {"codex": ".agents/skills", "antigravity": ".gemini/config/skills"}


def install(parent, update=False):
    folder = parent.resolve() / SOURCE.name
    if folder.is_symlink() or folder.resolve() == SOURCE.resolve():
        raise ValueError("请选择独立的技能安装目录")
    edits = []
    for name in FILES:
        content = (SOURCE / name).read_text(encoding="utf-8")
        if name == "SKILL.md":
            content = content.replace('python "hander.py"', f'python "{ROOT / "hander.py"}"')
        target = folder / name
        if target.resolve() != target.absolute() or target.is_symlink():
            raise ValueError(f"安装路径含链接，请检查 {target}")
        old = target.read_bytes() if target.is_file() else None
        if old != content.encode():
            if old is not None and not update:
                raise ValueError(f"已有不同版本，请备份后用 --update 更新 {target}")
            edits.append((target, content.encode()))
    for target, data in edits:
        target.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=target.parent, delete=False) as stream:
            tmp = Path(stream.name)
            stream.write(data)
        try:
            os.replace(tmp, target)
        finally:
            tmp.unlink(missing_ok=True)
    return folder


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--client", choices=CLIENTS)
    group.add_argument("--dest", type=Path, help="技能父目录")
    parser.add_argument("--update", action="store_true", help="更新同名技能的入口和详细说明")
    args = parser.parse_args()
    parent = args.dest if args.dest else Path.home() / CLIENTS[args.client]
    try:
        print(install(parent, args.update))
    except (OSError, ValueError) as exc:
        sys.exit(str(exc))


if __name__ == "__main__":
    main()
