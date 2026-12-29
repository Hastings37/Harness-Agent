"""Fork a pre-execution file checkpoint into a fresh, isolated Git worktree."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import os
import re
import stat
from pathlib import Path

from .git import git, visible_path

MAX_BYTES = 2 * 1024 * 1024
MAX_FILES = 128


def safe_file(root: Path, name: str) -> Path:
    parts = name.split("/")
    if (
        not visible_path(name.lower())
        or "\\" in name
        or "\ufffd" in name
        or any(
            p in ("", ".", "..")
            or p.lower()
            in {
                ".git",
                ".ssh",
                ".aws",
                ".npmrc",
                ".netrc",
                "credentials.json",
                "id_rsa",
                "id_ed25519",
            }
            for p in parts
        )
    ):
        raise ValueError("不支持的检查点路径")
    path = root
    for part in parts:
        path = path / part
        if path.is_symlink():
            raise ValueError("检查点不跟随符号链接")
    if path.exists() and not path.is_file():
        raise ValueError("检查点只支持普通文件")
    return path


def _pack(workspace: Path, head: str, names: list[str]) -> bytes:
    if len(names) > MAX_FILES:
        raise ValueError("变更文件过多")
    entries = {}
    remaining = MAX_BYTES
    for name in names:
        path = safe_file(workspace, name)
        if not path.exists():
            entries[name] = None
            continue
        info = path.stat()
        if info.st_size > remaining or info.st_nlink != 1:
            raise ValueError("不支持大文件或硬链接")
        with path.open("rb") as stream:
            content = stream.read(remaining + 1)
        remaining -= len(content)
        if (
            remaining < 0
            or len(content) != info.st_size
            or path.stat().st_mtime_ns != info.st_mtime_ns
        ):
            raise ValueError("检查点采集期间发生变化")
        entries[name] = [bool(info.st_mode & stat.S_IXUSR), base64.b64encode(content).decode()]
    return json.dumps({"head": head, "files": entries}, sort_keys=True).encode()


async def _manifest(workspace: Path) -> tuple[str, list[str]]:
    head = (await git(workspace, "rev-parse", "HEAD")).strip()
    if not re.fullmatch(r"[a-f0-9]{40}|[a-f0-9]{64}", head):
        raise ValueError("无法解析 Git 提交")
    if await git(workspace, "ls-files", "--unmerged", "-z"):
        raise ValueError("存在未解决的冲突")
    changed = await git(
        workspace,
        "diff",
        "--no-ext-diff",
        "--no-textconv",
        "--no-renames",
        "--name-only",
        "-z",
        "HEAD",
        "--",
    )
    new = await git(workspace, "ls-files", "--others", "--exclude-standard", "-z")
    return head, sorted(set((changed + new).split("\0")) - {""})


def _save(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with os.fdopen(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "wb") as stream:
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())


async def capture(workspace: Path, data_dir: Path, run_id: str) -> dict:
    try:
        head, names = await _manifest(workspace)
        data = await asyncio.to_thread(_pack, workspace, head, names)
        if (head, names) != await _manifest(workspace) or data != await asyncio.to_thread(
            _pack, workspace, head, names
        ):
            raise ValueError("工作区发生变化")
        digest = hashlib.sha256(data).hexdigest()
        await asyncio.to_thread(_save, data_dir / "checkpoints" / f"{run_id}.json", data)
        return {"ready": True, "head": head, "count": len(names), "digest": digest}
    except (OSError, ValueError, TimeoutError):
        return {"ready": False, "reason": "工作区未能完整快照，请手动保留现场"}


def _load(path: Path, meta: dict) -> dict:
    if path.is_symlink() or path.stat().st_size > 4 * MAX_BYTES:
        raise ValueError("无效检查点")
    data = path.read_bytes()
    if hashlib.sha256(data).hexdigest() != meta["digest"]:
        raise ValueError("检查点校验失败")
    item = json.loads(data)
    if item["head"] != meta["head"] or len(item["files"]) != meta["count"]:
        raise ValueError("检查点不匹配")
    return item["files"]


def _apply(root: Path, entries: dict) -> None:
    # Only called on a newly checked out branch. Never touch the source worktree.
    for name, item in entries.items():
        path = safe_file(root, name)
        if item is None:
            path.unlink(missing_ok=True)
        else:
            executable, encoded = item
            path.parent.mkdir(parents=True, exist_ok=True)
            if path.exists() and path.stat().st_nlink != 1:
                raise ValueError("不支持硬链接")
            path.write_bytes(base64.b64decode(encoded, validate=True))
            path.chmod(0o755 if executable else 0o644)


async def fork(root: Path, data_dir: Path, run_id: str, meta: dict, new_id: str) -> dict:
    entries = await asyncio.to_thread(_load, data_dir / "checkpoints" / f"{run_id}.json", meta)
    path = data_dir / "worktrees" / new_id
    branch = f"workbench/{new_id}"
    if path.exists() or path.is_symlink():
        raise ValueError("目标工作区已存在")
    await git(root, "worktree", "add", "-b", branch, str(path), meta["head"])
    await asyncio.to_thread(_apply, path, entries)
    head, names = await _manifest(path)
    result = await asyncio.to_thread(_pack, path, head, names)
    if hashlib.sha256(result).hexdigest() != meta["digest"]:
        raise ValueError("新工作区与检查点不一致")
    return {"base_commit": head, "workspace": str(path), "branch": branch}
