"""Portable instance backups and safe restores (tar.gz + SHA-256 sidecar)."""

from __future__ import annotations

import hashlib
import hmac
import os
import shutil
import tarfile
import tempfile
from dataclasses import asdict, dataclass
from pathlib import Path, PurePosixPath
from typing import Any

from .config import load_config
from .domain import read_lock, verify_instance
from .errors import BackupError
from .paths import InstancePaths
from .util import atomic_write_text, utc_now, utc_now_compact

MAX_RESTORE_BYTES = 1024 * 1024 * 1024


@dataclass(frozen=True)
class BackupInfo:
    archive: str
    archive_sha256: str
    checksum_file: str
    files: int
    bytes: int
    created_at: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class RestoreInfo:
    dest: str
    domain: str
    slug: str
    domain_hash: str
    checksum_verified: bool
    files: int

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    try:
        with path.open("rb") as handle:
            for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                digest.update(chunk)
    except OSError as exc:
        raise BackupError(f"无法读取文件 {path}：{exc}") from exc
    return digest.hexdigest()


def _collect_entries(home: Path) -> list[Path]:
    entries: list[Path] = []
    for path in sorted(home.rglob("*")):
        if path.is_symlink():
            raise BackupError(f"实例目录包含符号链接，拒绝备份：{path}")
        if path.is_dir() or path.is_file():
            entries.append(path)
        else:
            raise BackupError(f"实例目录包含不支持的条目：{path}")
    return entries


def create_backup(home: Path, output: Path | None = None) -> BackupInfo:
    """Create a tar.gz backup of a verified instance, outside the instance tree."""
    home = Path(home).expanduser()
    verify_instance(home)
    if output is None:
        stamp = utc_now_compact()
        archive = home.parent / f"{home.name}-backup-{stamp}.tar.gz"
    else:
        archive = Path(output).expanduser()
    home_resolved = home.resolve()
    archive_resolved = archive.resolve()
    if archive_resolved == home_resolved or home_resolved in archive_resolved.parents:
        raise BackupError("备份文件不能写入实例目录内部，请选择实例目录之外的位置")
    if archive.exists():
        raise BackupError(f"备份文件已存在：{archive}")
    archive.parent.mkdir(parents=True, exist_ok=True)
    entries = _collect_entries(home)
    files = [path for path in entries if path.is_file()]
    total_bytes = sum(path.stat().st_size for path in files)
    fd, tmp_name = tempfile.mkstemp(
        dir=archive.parent, prefix=f".{archive.name}.", suffix=".tmp"
    )
    os.close(fd)
    tmp_path = Path(tmp_name)
    try:
        with tarfile.open(tmp_path, "w:gz") as tar:
            for path in entries:
                tar.add(path, arcname=path.relative_to(home).as_posix(), recursive=False)
        os.chmod(tmp_path, 0o600)
        digest = _sha256_file(tmp_path)
        os.replace(tmp_path, archive)
        checksum_path = archive.with_name(archive.name + ".sha256")
        atomic_write_text(checksum_path, f"{digest}  {archive.name}\n", mode=0o600)
    except BackupError:
        raise
    except (OSError, tarfile.TarError) as exc:
        raise BackupError(f"创建备份失败：{exc}") from exc
    finally:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
    return BackupInfo(
        archive=str(archive),
        archive_sha256=digest,
        checksum_file=str(checksum_path),
        files=len(files),
        bytes=total_bytes,
        created_at=utc_now(),
    )


def _verify_archive_checksum(archive: Path) -> bool:
    sidecar = archive.with_name(archive.name + ".sha256")
    if not sidecar.is_file():
        return False
    try:
        parts = sidecar.read_text(encoding="utf-8").strip().split()
    except (OSError, UnicodeDecodeError) as exc:
        raise BackupError(f"无法读取校验文件 {sidecar}：{exc}") from exc
    expected = parts[0].lower() if parts else ""
    if len(expected) != 64 or any(ch not in "0123456789abcdef" for ch in expected):
        raise BackupError(f"校验文件格式错误：{sidecar}")
    actual = _sha256_file(archive)
    if not hmac.compare_digest(expected, actual):
        raise BackupError("备份校验失败：归档 SHA-256 与 .sha256 文件不一致")
    return True


def _validated_members(tar: tarfile.TarFile, dest_root: Path) -> list[tarfile.TarInfo]:
    members = tar.getmembers()
    total = 0
    root = dest_root.resolve()
    for member in members:
        if not (member.isdir() or member.isfile()):
            raise BackupError(f"备份包含不支持的条目类型：{member.name}")
        pure = PurePosixPath(member.name)
        if (
            not member.name
            or pure.is_absolute()
            or member.name.startswith("/")
            or any(part == ".." for part in pure.parts)
        ):
            raise BackupError(f"备份包含不安全的路径：{member.name}")
        target = (dest_root / member.name).resolve()
        if target != root and root not in target.parents:
            raise BackupError(f"备份路径越界：{member.name}")
        total += max(0, member.size)
        if total > MAX_RESTORE_BYTES:
            raise BackupError(f"备份解压后超过 {MAX_RESTORE_BYTES} 字节上限")
    return members


def restore_backup(archive: Path, dest: Path) -> RestoreInfo:
    """Restore a backup into a new/empty directory, then verify the instance."""
    archive = Path(archive).expanduser()
    dest = Path(dest).expanduser()
    if not archive.is_file():
        raise BackupError(f"备份文件不存在：{archive}")
    checksum_verified = _verify_archive_checksum(archive)
    if dest.exists():
        if not dest.is_dir():
            raise BackupError(f"恢复目标不是目录：{dest}")
        if any(dest.iterdir()):
            raise BackupError(f"恢复目标目录非空，拒绝覆盖：{dest}")
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp_dir = Path(tempfile.mkdtemp(dir=dest.parent, prefix=f".{dest.name}.restore-"))
    try:
        try:
            with tarfile.open(archive, "r:gz") as tar:
                members = _validated_members(tar, tmp_dir)
                tar.extractall(tmp_dir, members=members)
        except (tarfile.TarError, OSError, EOFError) as exc:
            raise BackupError(f"解包备份失败：{exc}") from exc
        paths = InstancePaths.at(tmp_dir)
        key = paths.key
        if key.is_file():
            os.chmod(key, 0o600)
        if not paths.config.is_file():
            raise BackupError("备份不完整：缺少 config.toml")
        if not paths.memory_json.is_file() or not (paths.skills_dir / "domain-brief").is_dir():
            raise BackupError("备份不完整：缺少 memory 或创世技能")
        load_config(paths.config)
        genome = verify_instance(tmp_dir)
        lock = read_lock(paths)
        domain_hash = str(lock.get("domain_hash", ""))
        if dest.exists():
            dest.rmdir()
        os.replace(tmp_dir, dest)
        files = sum(1 for path in dest.rglob("*") if path.is_file())
        return RestoreInfo(
            dest=str(dest),
            domain=genome.name,
            slug=genome.slug,
            domain_hash=domain_hash,
            checksum_verified=checksum_verified,
            files=files,
        )
    finally:
        if tmp_dir.exists():
            shutil.rmtree(tmp_dir, ignore_errors=True)
