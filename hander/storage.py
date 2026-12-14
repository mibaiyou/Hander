import contextlib
import gzip
import hashlib
import json
import os
import re
import stat
import subprocess
import tempfile
from pathlib import Path, PurePosixPath


class HistoryError(Exception):
    pass


class GitOwnershipError(HistoryError):
    pass


def encode(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True).encode("utf-8")


def digest(value):
    return hashlib.sha256(value).hexdigest()


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8-sig"))


def atomic(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        tmp = Path(stream.name)
        stream.write(data)
    try:
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def git(root, *arguments, check=True, trusted=False):
    env = {key: value for key, value in os.environ.items()
           if key not in {"GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_CONFIG_COUNT",
                          "GIT_COMMON_DIR", "GIT_OBJECT_DIRECTORY",
                          "GIT_ALTERNATE_OBJECT_DIRECTORIES"}}
    executable = os.getenv("HANDER_GIT", "git")
    env["LC_ALL"] = "C"
    scope = ["-c", f"safe.directory={root.resolve().as_posix()}"] if trusted else []
    result = subprocess.run([executable, *scope, "-C", str(root), *arguments], env=env,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=60)
    if result.returncode:
        message = result.stderr.decode("utf-8", errors="replace").strip()
        if "detected dubious ownership" in message:
            raise GitOwnershipError(
                f"{message.splitlines()[0]}。确认这是自己的工作目录后，用 Hander 的 "
                "trust-git 授权该目录，再补存交接。"
            )
        if check:
            raise HistoryError(message)
    return result


def repository(path, trusted=False):
    result = git(path, "rev-parse", "--show-toplevel", check=False, trusted=trusted)
    return Path(os.fsdecode(result.stdout).strip()).resolve() if not result.returncode else None


def identifier(value):
    if not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{32}", value):
        raise HistoryError("项目、路线或节点 ID 格式无效")
    return value


def path_in(root, name):
    if not isinstance(name, str) or "\\" in name or ":" in name:
        raise HistoryError(f"无法安全恢复路径 {name!r}")
    rel = PurePosixPath(name)
    if (rel.is_absolute() or rel.as_posix() != name or not rel.parts
            or any(p.casefold() in {".", "..", ".git", ".hander"}
                   or p.endswith((" ", "."))
                   or re.fullmatch(r"(CON|PRN|AUX|NUL|COM[1-9¹²³]|LPT[1-9¹²³])(?:\..*)?", p, re.I)
                   or any(ord(c) < 32 or c in '<>"|?*' for c in p)
                   for p in rel.parts)):
        raise HistoryError(f"无法安全恢复路径 {name!r}")
    path = root
    for part in rel.parts:
        path = path / part
        try:
            entry = path.lstat()
        except (FileNotFoundError, NotADirectoryError):
            continue
        if stat.S_ISLNK(entry.st_mode) or getattr(entry, "st_file_attributes", 0) & 0x400:
            raise HistoryError(f"快照范围内有链接或重解析点 {name}")
    return path


def managed(name):
    return name == "AGENT_HANDOFF.md" or name in {
        ".codex/hooks.json", ".agents/hooks.json", "t3.json"
    } or name.startswith(".hander/")


def inventory(root, trusted=False):
    result = git(root, "ls-files", "-t", "--stage", "-z", "--cached", "--others",
                 "--exclude-standard", trusted=trusted)
    entries = {}
    for raw in result.stdout.split(b"\x00"):
        if not raw:
            continue
        if raw.startswith(b"? "):
            name, mode = os.fsdecode(raw[2:]), b""
        else:
            header, _, filename = raw.partition(b"\t")
            _, mode, _, stage = header.split()
            if stage != b"0":
                raise HistoryError("请先解决 Git 合并冲突，再保存完整文件版本")
            name = os.fsdecode(filename)
        if not managed(name):
            entries[name] = mode
    return entries


class BlobStore:
    def __init__(self, directory):
        self.directory = directory

    def path(self, key):
        if not isinstance(key, str) or not re.fullmatch(r"[a-f0-9]{64}", key):
            raise HistoryError("内容哈希格式无效")
        return self.directory / key[:2] / (key[2:] + ".gz")

    def put(self, source):
        self.directory.mkdir(parents=True, exist_ok=True)
        hasher = hashlib.sha256()
        with tempfile.NamedTemporaryFile(dir=self.directory, delete=False) as stream:
            temp = Path(stream.name)
            try:
                with gzip.GzipFile(filename="", fileobj=stream, mode="wb", mtime=0,
                                   compresslevel=3) as out:
                    for block in iter(lambda: source.read(1024 * 1024), b""):
                        hasher.update(block)
                        out.write(block)
            except BaseException:
                stream.close()
                temp.unlink(missing_ok=True)
                raise
        try:
            key = hasher.hexdigest()
            target = self.path(key)
            if not target.exists():
                target.parent.mkdir(parents=True, exist_ok=True)
                os.replace(temp, target)
            return key
        finally:
            temp.unlink(missing_ok=True)

    def consume(self, key, dest=None):
        hasher = hashlib.sha256()
        with gzip.open(self.path(key), "rb") as src:
            for block in iter(lambda: src.read(1024 * 1024), b""):
                hasher.update(block)
                if dest is not None:
                    dest.write(block)
        if hasher.hexdigest() != key:
            raise HistoryError(f"内容未通过校验 {key[:12]}")

    def copy_to(self, key, target):
        with gzip.open(self.path(key), "rb") as src:
            # put computes the digest again without trusting archive metadata.
            if target.put(src) != key:
                raise HistoryError(f"内容未通过校验 {key[:12]}")
        target.consume(key)


def file_signature(path):
    info = path.stat()
    if not stat.S_ISREG(info.st_mode):
        raise HistoryError(f"仅支持普通文件，跳过了目录或子模块 {path.name}")
    return (info.st_size, info.st_mtime_ns, info.st_ctime_ns, info.st_mode)


def head(root, trusted):
    result = git(root, "rev-parse", "--verify", "--quiet", "HEAD", check=False, trusted=trusted)
    if result.returncode not in (0, 1):
        raise HistoryError(result.stderr.decode("utf-8", errors="replace").strip())
    return result.stdout.decode().strip()


def inventory_and_head(root, trusted):
    # Independent, read-only Git calls. Both must succeed on both sides of capture.
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(head, root, trusted)
        entries = inventory(root, trusted)
        return future.result(), entries


def capture(root, blobs=None, trusted=False):
    base, entries = inventory_and_head(root, trusted)
    files = {}
    signatures = {}
    for name, index_mode in entries.items():
        path = path_in(root, name)
        if not path.exists():
            continue
        signature = file_signature(path)
        with path.open("rb") as stream:
            key = hashlib.file_digest(stream, "sha256").hexdigest()
            if blobs and not blobs.path(key).is_file():
                stream.seek(0)
                if blobs.put(stream) != key:
                    raise HistoryError(f"保存时文件内容发生变化 {name}")
        signatures[name] = signature
        mode = 0o755 if index_mode == b"100755" or (os.name != "nt" and signature[3] & 0o111) else 0o644
        files[name] = [key, mode]
    if inventory_and_head(root, trusted) != (base, entries):
        raise HistoryError("保存时 Git 状态发生变化，请在写入结束后重试")
    for name in entries:
        path = path_in(root, name)
        signature = file_signature(path) if path.exists() else None
        if signature != signatures.get(name):
            raise HistoryError(f"保存时文件发生变化 {name}")
    return base, files


def object_keys(node):
    return {value[0] for value in node["files"].values()} | {
        artifact["hash"] for artifact in node["evidence"] if artifact.get("hash")
    }


def populate(root, files, blobs, previous):
    # Validate every destination before changing an existing worktree.
    paths = {name: path_in(root, name) for name in previous | set(files)}
    for name in previous - set(files):
        target = paths[name]
        if target.is_file():
            target.unlink()
        parent = target.parent
        while parent != root:
            try:
                parent.rmdir()
            except OSError:
                break
            parent = parent.parent
    for name, (key, mode) in files.items():
        target = paths[name]
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("wb") as stream:
            blobs.consume(key, stream)
        target.chmod(mode)


@contextlib.contextmanager
def staging_directory(parent):
    parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=parent, prefix="transfer-") as directory:
        yield Path(directory)
