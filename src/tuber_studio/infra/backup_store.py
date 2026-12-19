"""Local cold snapshots. The caller holds locked() across a rotation or import."""

import gzip
import os
import re
import shutil
import sqlite3
import stat
import tempfile
import zlib
from contextlib import closing, contextmanager
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import BinaryIO

from ..core.backup_rotation import BACKUP_ID, BackupFile
from ..core.plugins import PluginMeta

_NAME = re.compile(r"pre-deploy-(.+)\.sqlite3(?:\.gz)?")
_CHUNK = 1024 * 1024
_READ_FLAGS = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
_PIN = b"pinned-v1\n"


def _created(identity: str) -> float:
    if not re.fullmatch(BACKUP_ID, identity):
        raise ValueError("无效的部署备份编号")
    try:
        stamp = datetime.strptime(identity.split("-")[1], "%Y%m%dT%H%M%SZ")
    except ValueError:
        raise ValueError("无效的部署时间") from None
    return stamp.replace(tzinfo=UTC).timestamp()


def _linked(info: os.stat_result) -> bool:
    return stat.S_ISLNK(info.st_mode) or bool(
        getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    )


def _directory(path: Path):
    if ".." in path.parts:
        raise ValueError("备份路径不可跨越上级目录")
    for parent in [*reversed(path.parents), path]:
        info = parent.lstat()
        if _linked(info) or not stat.S_ISDIR(info.st_mode):
            raise ValueError("备份目录不允许链接")


def _exists(path: Path) -> bool:
    try:
        path.lstat()
    except FileNotFoundError:
        return False
    return True


def _regular(path: Path) -> os.stat_result:
    info = path.lstat()
    if _linked(info) or not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise ValueError("拒绝链接、多重硬链接或非普通文件")
    return info


def _signature(info: os.stat_result) -> str:
    # A bind mount can have a different device number on the host and in the service.
    return f"v1-{info.st_ino}-{info.st_ctime_ns}-{info.st_mtime_ns}-{info.st_size}"


def _snapshot(path: Path) -> os.stat_result:
    _directory(path.parent)
    raw = path.with_suffix("") if path.suffix == ".gz" else path
    for suffix in ("-wal", "-shm", "-journal"):
        sidecar = raw.with_name(raw.name + suffix)
        if _exists(sidecar) and _regular(sidecar).st_size:
            raise ValueError("备份含 WAL、共享内存或未结日志")
    return _regular(path)


@contextmanager
def _read(path: Path, signature: str):
    with os.fdopen(os.open(path, _READ_FLAGS), "rb") as stream:
        # Windows reports different ctime semantics for fstat and lstat.
        current = _regular(path)
        if not os.path.samestat(current, os.fstat(stream.fileno())) or _signature(current) != signature:
            raise ValueError("文件已变化，请重新检查")
        yield stream


def _sync_directory(root: Path):
    if os.name == "posix":
        descriptor = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)


def _marker(path: Path) -> bytes | None:
    if not _exists(path):
        return None
    info = _regular(path)
    if info.st_size > 256:
        raise ValueError("备份标记异常")
    with _read(path, _signature(info)) as stream:
        return stream.read(257)


def _write_marker(path: Path, data: bytes):
    if _exists(path):
        _regular(path)
    with tempfile.TemporaryDirectory(dir=path.parent) as directory:
        staged = Path(directory) / "marker"
        with staged.open("xb") as out:
            staged.chmod(0o600)
            out.write(data)
            out.flush()
            os.fsync(out.fileno())
        os.replace(staged, path)
        _sync_directory(path.parent)


def _validate(source: BinaryIO, copy: Path, original: BinaryIO | None = None):
    """Read to EOF (including gzip CRC), bounding expansion by the SQLite header."""
    header = source.read(100)
    if len(header) != 100 or header[:16] != b"SQLite format 3\x00":
        raise ValueError("备份缺少 SQLite 文件头")
    page_size = int.from_bytes(header[16:18], "big")
    if page_size == 1:
        page_size = 65536
    expected = page_size * int.from_bytes(header[28:32], "big")
    if not expected or page_size < 512 or page_size & (page_size - 1):
        raise ValueError("备份页信息无效")
    if expected > shutil.disk_usage(copy.parent).free:
        raise ValueError("空间不足，无法验证还原副本")
    with copy.open("xb") as restored:
        block = header
        while block:
            if len(block) > expected or (original and original.read(len(block)) != block):
                raise ValueError("备份内容不一致")
            restored.write(block)
            expected -= len(block)
            block = source.read(_CHUNK)
        if expected or (original and original.read(1)):
            raise ValueError("备份长度不一致")
    # The deployed SQLite needs its built-in json_extract for expression indexes.
    # Only open the independent, immutable copy, without app extensions or functions.
    with closing(sqlite3.connect(copy.as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
        tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if not {"kv", "characters"} <= tables:
            raise ValueError("未识别的工坊备份")
        db.execute("SELECT key,value FROM kv LIMIT 0")
        db.execute("SELECT id,active_version FROM characters LIMIT 0")
        if db.execute("PRAGMA integrity_check").fetchone() != ("ok",):
            raise ValueError("备份完整性检查失败")


@contextmanager
def _storage_errors():
    try:
        yield
    except (OSError, EOFError, zlib.error, sqlite3.Error) as exc:
        raise ValueError("备份读写或还原校验失败") from exc


class LocalBackupStore:
    meta = PluginMeta(
        domain="backup_store",
        id="local",
        name="部署备份",
        capabilities=["inventory", "verify", "compress", "pin", "remove", "ingest"],
    )

    def __init__(self, root: Path):
        self.root = Path(root).absolute()

    @contextmanager
    def locked(self):
        if not _exists(self.root):
            _directory(self.root.parent)
            self.root.mkdir(mode=0o700, exist_ok=True)
        _directory(self.root)
        lock = self.root / ".backup-store.lock"
        if _exists(lock):
            _regular(lock)
        descriptor = os.open(lock, os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o600)
        try:
            if not os.path.samestat(_regular(lock), os.fstat(descriptor)):
                raise ValueError("备份锁已变化")
            try:
                if os.name == "nt":
                    import msvcrt

                    msvcrt.locking(descriptor, msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as exc:
                raise ValueError("备份目录正在维护") from exc
            yield
        finally:
            os.close(descriptor)

    def _raw(self, identity: str) -> Path:
        _created(identity)
        return self.root / f"pre-deploy-{identity}.sqlite3"

    def _entry(self, identity: str) -> BackupFile:
        raw = self._raw(identity)
        archive = raw.with_suffix(".sqlite3.gz")
        compressed = _exists(archive)
        path = archive if compressed else raw
        pinned = verified = False
        problem = signature = ""
        size = 0
        try:
            if compressed and _exists(raw):
                raise ValueError("同一编号同时存在原件和压缩件")
            info = _snapshot(path)
            size, signature = info.st_size, _signature(info)
            pin = _marker(raw.with_suffix(".pin"))
            if pin not in (None, _PIN):
                raise ValueError("保护标记异常")
            pinned = pin == _PIN
            cached = _marker(raw.with_suffix(".verified"))
            if cached is not None and not re.fullmatch(rb"v1-\d+-\d+-\d+-\d+", cached):
                raise ValueError("校验标记异常")
            verified = cached == signature.encode()
        except ValueError as exc:
            problem = str(exc)
        except OSError:
            problem = "备份文件不可读或已变化"
        return BackupFile(
            id=identity,
            created_at=_created(identity),
            revision=identity.split("-")[0],
            size=size,
            compressed=compressed,
            verified=verified,
            pinned=pinned,
            signature=signature,
            problem=problem,
        )

    @_storage_errors()
    def inventory(self) -> list[BackupFile]:
        if not _exists(self.root):
            return []
        _directory(self.root)
        identities = set()
        for path in self.root.iterdir():
            if match := _NAME.fullmatch(path.name):
                try:
                    _created(match[1])
                except ValueError:
                    continue
                identities.add(match[1])
        return [self._entry(identity) for identity in sorted(identities)]

    def _current(self, item: BackupFile) -> Path:
        _directory(self.root)
        current = self._entry(item.id)
        if current.problem or current != item:
            raise ValueError("备份已变化或不可用，请重新检查")
        raw = self._raw(item.id)
        return raw.with_suffix(".sqlite3.gz") if item.compressed else raw

    def _verified(self, identity: str, signature: str) -> BackupFile:
        current = self._entry(identity)
        if current.problem or current.signature != signature:
            raise ValueError("备份在校验后发生变化")
        _write_marker(self._raw(identity).with_suffix(".verified"), signature.encode())
        result = self._entry(identity)
        if not result.verified or result.signature != signature:
            raise ValueError("备份校验状态发生变化")
        return result

    def verify(self, item: BackupFile) -> BackupFile:
        path = self._current(item)
        with _storage_errors(), tempfile.TemporaryDirectory(dir=self.root) as directory:
            if item.verified:
                # A failed or interrupted recheck must invalidate an earlier success,
                # even when the file system did not report a metadata change.
                self._raw(item.id).with_suffix(".verified").unlink()
                _sync_directory(self.root)
                item = replace(item, verified=False)
            restored = Path(directory) / "restored.sqlite3"
            with _read(path, item.signature) as stream:
                if item.compressed:
                    with gzip.GzipFile(fileobj=stream, mode="rb") as saved:
                        _validate(saved, restored)
                else:
                    _validate(stream, restored)
            self._current(item)
            return self._verified(item.id, item.signature)

    def pin(self, item: BackupFile, protected: bool) -> None:
        self._current(item)
        if protected == item.pinned:
            return
        pin = self._raw(item.id).with_suffix(".pin")
        if protected:
            _write_marker(pin, _PIN)
        else:
            pin.unlink()
            _sync_directory(self.root)

    def remove(self, item: BackupFile) -> None:
        if not item.compressed or item.pinned or not item.verified:
            raise ValueError("仅允许清理已验证且未保护的压缩备份")
        self._current(item).unlink()
        self._raw(item.id).with_suffix(".verified").unlink(missing_ok=True)
        _sync_directory(self.root)

    def ingest(self, source: Path, identity: str, *, pinned: bool = False) -> BackupFile:
        return self._publish(Path(source).absolute(), identity, pinned=pinned)

    def compress(self, item: BackupFile) -> BackupFile:
        if item.compressed:
            raise ValueError("备份已压缩")
        return self._publish(self._current(item), item.id, pinned=item.pinned, original=item)

    def _publish(
        self, source: Path, identity: str, *, pinned: bool, original: BackupFile | None = None
    ) -> BackupFile:
        raw = self._raw(identity)
        archive = raw.with_suffix(".sqlite3.gz")
        _directory(self.root)
        if _exists(archive) or (not original and _exists(raw)):
            raise ValueError("同一编号的备份已存在")
        with _storage_errors(), tempfile.TemporaryDirectory(dir=self.root) as directory:
            staged = Path(directory) / "snapshot.gz"
            signature = _signature(_snapshot(source))
            compressed = source.suffix == ".gz"
            with _read(source, signature) as stream, staged.open("xb") as out:
                staged.chmod(0o600)
                if compressed:
                    shutil.copyfileobj(stream, out, _CHUNK)
                else:
                    with gzip.GzipFile(fileobj=out, mode="wb", compresslevel=3) as saved:
                        shutil.copyfileobj(stream, saved, _CHUNK)
                out.flush()
                os.fsync(out.fileno())
            with gzip.open(staged, "rb") as saved, _read(source, signature) as stream:
                _validate(saved, Path(directory) / "restored.sqlite3", None if compressed else stream)
            if _signature(_snapshot(source)) != signature:
                raise ValueError("备份源已变化")
            if original:
                self._current(original)
            elif any(_exists(p) for p in (raw, raw.with_suffix(".pin"), raw.with_suffix(".verified"))):
                raise ValueError("备份编号已占用")
            elif pinned:
                _write_marker(raw.with_suffix(".pin"), _PIN)
            staged_info = _regular(staged)
            os.link(staged, archive)  # Exclusive publication. Never overwrite a concurrent import.
            staged.unlink()
            _sync_directory(self.root)
            published = _snapshot(archive)
            if (
                not os.path.samestat(staged_info, published)
                or staged_info.st_size != published.st_size
                or staged_info.st_mtime_ns != published.st_mtime_ns
            ):
                raise ValueError("压缩件在发布时发生变化")
            if original:
                if (
                    _marker(raw.with_suffix(".pin")) != (_PIN if pinned else None)
                    or _signature(_snapshot(raw)) != original.signature
                ):
                    raise ValueError("备份源已变化，保留原件")
                raw.unlink()
                _sync_directory(self.root)
            return self._verified(identity, _signature(published))
