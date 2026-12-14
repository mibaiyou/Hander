"""Package a fixed set of distributable files. Never walk local projects or session data."""
import argparse
import hashlib
from pathlib import Path
import zipfile

ROOT = Path(__file__).resolve().parents[1]
SOURCES = (
    ".gitignore", "README.md", "hander.py",
    "hander/__init__.py", "hander/adapters.py", "hander/brief.py", "hander/cli.py",
    "hander/codex_completion.py", "hander/history.py", "hander/overview.py",
    "hander/storage.py", "hander/transfer.py", "hander/ui.py",
    "skills/hander-handoff/SKILL.md", "skills/hander-handoff/references/details.md",
    "tests/test_hander.py", "tests/test_workflow.py", "tools/New-Demo.ps1",
    "tools/install_skill.py", "tools/benchmark_capture.py", "tools/benchmark_context.py",
    "tools/package_source.py", "tools/probe_codex.py",
)


def package(root, output):
    files = {}
    names = SOURCES + (("LICENSE",) if (root / "LICENSE").is_file() else ())
    for name in names:
        path = root / name
        if path.is_symlink() or path.resolve() != path.absolute():
            raise ValueError(f"Expected a source file, not a link: {name}")
        files["Hander/" + name] = path.read_bytes()
    output.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(output, "x") as archive:
        for name, data in files.items():
            archive.writestr(zipfile.ZipInfo(name), data, compress_type=zipfile.ZIP_DEFLATED)
    with zipfile.ZipFile(output) as archive:
        if archive.namelist() != list(files) or any(archive.read(k) != v for k,v in files.items()):
            raise ValueError("Source package verification failed")
    return hashlib.sha256(output.read_bytes()).hexdigest()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    print(package(ROOT, args.output), args.output)
