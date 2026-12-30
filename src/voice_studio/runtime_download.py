"""Publisher-signed public runtime resources, separate from the licensed core.

Only embedded publisher roots authenticate manifests. Downloaded dependencies are
staged and checked before a new immutable directory is registered by the caller;
this module never replaces a working runtime, changes a driver, or loads a core.
"""
from __future__ import annotations

import base64
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import stat
import struct
import time
from dataclasses import dataclass
import urllib.error
import urllib.request
from urllib.parse import urlsplit
import uuid
import zipfile

from .account import NoRedirect
from .release_integrity import canonical_manifest

SCHEMA = 'voxmod-runtime-resources-v1'
ABI = 'cp312-win_amd64'
BUNDLE_ROOTS = {'directml': 'components/directml', 'assets': 'assets', 'worker_vendor': 'worker_vendor'}
MAX_MANIFEST_BYTES = 16 * 1024 * 1024
MAX_FILES = 40000
MAX_ARCHIVE_BYTES = 2 * 1024**3
MAX_UNPACKED_BYTES = 3 * 1024**3
MAX_TOTAL_BYTES = 5 * 1024**3
MAX_FILE_BYTES = 512 * 1024**2
MAX_LIFETIME = 180 * 86400
CHUNK_BYTES = 256 * 1024
_SHA = re.compile(r'[a-f0-9]{64}\Z')
_ID = re.compile(r'[A-Za-z0-9][A-Za-z0-9._-]{0,95}\Z')
_WINDOWS_NAMES = {'con', 'prn', 'aux', 'nul', *(f'com{i}' for i in range(1, 10)), *(f'lpt{i}' for i in range(1, 10))}
_PRIVATE_PARTS = {'voice_studio', 'engine', 'native-core', 'protected-core', 'private', 'secrets', '.git', '.aws', '.codex', '.env'}


@dataclass(frozen=True)
class RuntimeFile:
    path: str
    size: int
    sha256: str


@dataclass(frozen=True)
class RuntimeBundle:
    id: str
    root: str
    url: str
    archive_size: int
    archive_sha256: str
    unpacked_size: int
    files: tuple[RuntimeFile, ...]


@dataclass(frozen=True)
class VerifiedRuntimeManifest:
    resource_id: str
    version: str
    not_before: int
    expires_at: int
    bundles: tuple[RuntimeBundle, ...]
    manifest_sha256: str

    def bundle(self, bundle_id: str) -> RuntimeBundle:
        try:
            return next(item for item in self.bundles if item.id == bundle_id)
        except StopIteration:
            raise ValueError('运行资源包不存在') from None


def _integer(value, minimum, maximum):
    if type(value) is not int or not minimum <= value <= maximum:
        raise ValueError('运行资源大小或有效期无效')
    return value


def _sha(value):
    if not isinstance(value, str) or not _SHA.fullmatch(value):
        raise ValueError('运行资源哈希无效')
    return value


def validate_resource_path(value: str, root: str) -> str:
    """Validate Windows-safe ZIP member names before either packing or writing."""
    if not isinstance(value, str) or not value or len(value.encode('utf-8')) > 512:
        raise ValueError('运行资源文件路径无效')
    parts = PurePosixPath(value).parts
    if (value != str(PurePosixPath(value)) or value.startswith('/') or '\\' in value
            or ':' in value or len(parts) > 32 or not value.startswith(root + '/')
            or any(part in {'.', '..'} or part[-1:] in {'.', ' '}
                   or any(ord(char) < 32 or char in '<>"|?*' for char in part)
                   or part.split('.')[0].casefold() in _WINDOWS_NAMES for part in parts)):
        raise ValueError('运行资源文件路径无效')
    lowered = {part.casefold() for part in parts}
    if (lowered & _PRIVATE_PARTS or '__pycache__' in lowered
            or PurePosixPath(value).suffix.casefold() in {'.pyc', '.pyo', '.pfx', '.p12', '.key', '.dpapi', '.env'}
            or any(part.casefold().startswith(('native-core.', 'native-core-', 'voxmod-core-')) for part in parts)):
        raise ValueError('公开运行资源不能包含业务核心、私钥或缓存代码')
    return value


def _origin(value: str) -> str:
    if not isinstance(value, str) or not value.isascii() or len(value) > 2048:
        raise ValueError('运行资源下载地址无效')
    try:
        parsed = urlsplit(value)
        port = parsed.port
    except ValueError:
        raise ValueError('运行资源下载地址无效') from None
    if (parsed.scheme != 'https' or not parsed.hostname or parsed.username is not None
            or parsed.password is not None or parsed.fragment or parsed.hostname != parsed.hostname.lower()
            or parsed.hostname.endswith('.') or any(ord(char) <= 32 for char in value)):
        raise ValueError('运行资源下载必须使用可信 HTTPS 地址')
    host = parsed.hostname
    if ':' in host:
        host = '[' + host + ']'
    return 'https://' + host + ((':' + str(port)) if port not in (None, 443) else '')


def _configured_origin(value: str) -> str:
    origin = _origin(value)
    parsed = urlsplit(value)
    if parsed.path not in ('', '/') or parsed.query:
        raise ValueError('运行资源来源必须是固定域名')
    return origin


def _unique_json(items):
    result = {}
    for key, value in items:
        if key in result:
            raise ValueError('运行资源清单包含重复字段')
        result[key] = value
    return result


def verify_runtime_manifest(envelope, *, trusted_keys=None, expected_origin='https://example.com',
                            allowed_origins=(), now=None) -> VerifiedRuntimeManifest:
    """Verify an envelope with compiled roots, never with keys supplied by it.

    ``trusted_keys`` is an operator/test dependency injection point. Production
    callers leave it unset; origins likewise come from trusted application code.
    """
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
    if isinstance(envelope, (str, bytes, bytearray)):
        data = envelope.encode('utf-8') if isinstance(envelope, str) else bytes(envelope)
        if len(data) > MAX_MANIFEST_BYTES:
            raise ValueError('运行资源清单过大')
        try:
            envelope = json.loads(data.decode('utf-8'), object_pairs_hook=_unique_json)
        except (UnicodeError, json.JSONDecodeError):
            raise ValueError('运行资源清单格式无效') from None
    if not isinstance(envelope, dict) or set(envelope) != {'payload', 'key_id', 'algorithm', 'signature'}:
        raise ValueError('运行资源签名格式无效')
    if trusted_keys is None:
        try:
            from ._release_trust import TRUSTED_RELEASE_PUBLIC_KEYS
        except ImportError:
            TRUSTED_RELEASE_PUBLIC_KEYS = {}
        trusted_keys = TRUSTED_RELEASE_PUBLIC_KEYS
    key_id = envelope['key_id']
    if (envelope['algorithm'] != 'Ed25519' or not isinstance(key_id, str)
            or key_id not in trusted_keys):
        raise ValueError('运行资源发布者不受信任')
    payload = envelope['payload']
    canonical = canonical_manifest(payload)
    if len(canonical) > MAX_MANIFEST_BYTES:
        raise ValueError('运行资源清单过大')
    try:
        signature = base64.b64decode(envelope['signature'], validate=True)
        Ed25519PublicKey.from_public_bytes(trusted_keys[key_id]).verify(signature, canonical)
    except (ValueError, TypeError, InvalidSignature):
        raise ValueError('运行资源签名校验失败') from None
    fields = {'schema', 'resource_id', 'version', 'abi', 'not_before', 'expires_at', 'bundles'}
    if (not isinstance(payload, dict) or set(payload) != fields or payload['schema'] != SCHEMA
            or payload['abi'] != ABI or not isinstance(payload['resource_id'], str)
            or not _ID.fullmatch(payload['resource_id']) or not isinstance(payload['version'], str)
            or not _ID.fullmatch(payload['version'])):
        raise ValueError('运行资源平台或版本无效')
    start = _integer(payload['not_before'], 0, 2**63 - 1)
    end = _integer(payload['expires_at'], 1, 2**63 - 1)
    current = time.time() if now is None else now
    if not start <= current < end or end - start > MAX_LIFETIME:
        raise ValueError('运行资源清单尚未生效或已过期')
    origins = {_configured_origin(expected_origin), *(_configured_origin(value) for value in allowed_origins)}
    if not isinstance(payload['bundles'], list) or len(payload['bundles']) != len(BUNDLE_ROOTS):
        raise ValueError('运行资源包集合无效')
    bundles, seen_ids, all_paths, total_files, total_size = [], set(), set(), 0, 0
    for row in payload['bundles']:
        if not isinstance(row, dict) or set(row) != {'id', 'root', 'url', 'archive_size', 'archive_sha256', 'unpacked_size', 'files'}:
            raise ValueError('运行资源包信息无效')
        bundle_id = row['id']
        if (not isinstance(bundle_id, str) or bundle_id not in BUNDLE_ROOTS or bundle_id in seen_ids
                or row['root'] != BUNDLE_ROOTS[bundle_id]):
            raise ValueError('运行资源包身份或目录无效')
        seen_ids.add(bundle_id)
        archive_sha = _sha(row['archive_sha256'])
        archive_size = _integer(row['archive_size'], 1, MAX_ARCHIVE_BYTES)
        unpacked_size = _integer(row['unpacked_size'], 1, MAX_UNPACKED_BYTES)
        source = _origin(row['url'])
        parsed_url = urlsplit(row['url'])
        if (source not in origins or parsed_url.query
                or parsed_url.path != f'/api/local/v1/resources/{bundle_id}/{archive_sha}'):
            raise ValueError('运行资源下载来源或路径不受信任')
        if not isinstance(row['files'], list) or not 1 <= len(row['files']) <= MAX_FILES:
            raise ValueError('运行资源文件数量无效')
        files, size = [], 0
        for item in row['files']:
            if not isinstance(item, dict) or set(item) != {'path', 'size', 'sha256'}:
                raise ValueError('运行资源文件清单无效')
            path = validate_resource_path(item['path'], row['root'])
            if path.casefold() in all_paths:
                raise ValueError('运行资源存在重复文件')
            all_paths.add(path.casefold())
            file_size = _integer(item['size'], 0, MAX_FILE_BYTES)
            files.append(RuntimeFile(path, file_size, _sha(item['sha256'])))
            size += file_size
        if size != unpacked_size:
            raise ValueError('运行资源解压大小与清单不符')
        total_files += len(files)
        total_size += size
        bundles.append(RuntimeBundle(bundle_id, row['root'], row['url'], archive_size, archive_sha, unpacked_size, tuple(files)))
    if total_files > MAX_FILES or total_size > MAX_TOTAL_BYTES:
        raise ValueError('运行资源清单超过容量限制')
    return VerifiedRuntimeManifest(payload['resource_id'], payload['version'], start, end, tuple(bundles), hashlib.sha256(canonical).hexdigest())


def _check_cancel(cancelled):
    if cancelled and cancelled():
        raise InterruptedError('准备已暂停，稍后可继续下载')


def _progress(callback, bundle, phase, done, total):
    if callback:
        callback(bundle.id, phase, done, total)


def _ordinary(path: Path, *, directory=None, missing=False):
    path = Path(os.path.abspath(path))
    for part in (*reversed(path.parents), path):
        if not os.path.lexists(part):
            if missing:
                continue
            raise ValueError('运行资源缓存路径不存在')
        info = part.lstat()
        if stat.S_ISLNK(info.st_mode) or getattr(info, 'st_file_attributes', 0) & 0x400:
            raise ValueError('运行资源缓存不能使用重解析路径')
        if part != path and not stat.S_ISDIR(info.st_mode):
            raise ValueError('运行资源缓存父目录无效')
    if os.path.lexists(path):
        info = path.lstat()
        if directory is True and not stat.S_ISDIR(info.st_mode):
            raise ValueError('运行资源缓存目录无效')
        if directory is False and (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1):
            raise ValueError('运行资源缓存文件类型无效')
    return path


def _mkdir(path):
    path = _ordinary(Path(path), directory=True, missing=True)
    path.mkdir(parents=True, exist_ok=True)
    return _ordinary(path, directory=True)


def _hash_file(path, *, cancelled=None, callback=None):
    path = _ordinary(Path(path), directory=False)
    digest, done = hashlib.sha256(), 0
    with path.open('rb') as stream:
        while True:
            _check_cancel(cancelled)
            chunk = stream.read(CHUNK_BYTES)
            if not chunk:
                break
            done += len(chunk)
            digest.update(chunk)
            if callback:
                callback(done)
    return done, digest.hexdigest()


def _windows_normal_path(value):
    import ntpath
    if value.startswith('\\\\?\\UNC\\'):
        value = '\\\\' + value[8:]
    elif value.startswith('\\\\?\\'):
        value = value[4:]
    if not ntpath.isabs(value):
        raise ValueError('运行资源文件句柄路径无效')
    return ntpath.normcase(ntpath.normpath(value))


def _windows_expected_path(root, relative):
    import ntpath
    return _windows_normal_path(ntpath.join(root, *PurePosixPath(relative).parts))


class _WindowsBundleReader:
    """Pin directories and validate/hash the very file handle that was opened.

    This is a per-verification optimization, never a persistent trust cache.
    Every file byte is read and hashed on every invocation. Directory handles
    deny delete sharing; files deny write/delete sharing while being hashed.
    """
    def __init__(self, base):
        import ctypes
        from ctypes import wintypes
        self.ctypes, self.wintypes = ctypes, wintypes
        self.base = _ordinary(Path(base), directory=True)
        self.handles, self.dirs, self.files = [], {}, {}
        self.api = ctypes.WinDLL('kernel32', use_last_error=True)
        class Information(ctypes.Structure):
            _fields_ = [('attributes', wintypes.DWORD), ('created', wintypes.FILETIME),
                        ('accessed', wintypes.FILETIME), ('modified', wintypes.FILETIME),
                        ('volume', wintypes.DWORD), ('size_high', wintypes.DWORD),
                        ('size_low', wintypes.DWORD), ('links', wintypes.DWORD),
                        ('id_high', wintypes.DWORD), ('id_low', wintypes.DWORD)]
        self.Information = Information
        self.api.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
            ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
        self.api.CreateFileW.restype = wintypes.HANDLE
        self.api.GetFileInformationByHandle.argtypes = [wintypes.HANDLE, ctypes.POINTER(Information)]
        self.api.GetFileInformationByHandle.restype = wintypes.BOOL
        self.api.GetFinalPathNameByHandleW.argtypes = [wintypes.HANDLE, wintypes.LPWSTR, wintypes.DWORD, wintypes.DWORD]
        self.api.GetFinalPathNameByHandleW.restype = wintypes.DWORD
        self.api.CloseHandle.argtypes = [wintypes.HANDLE]
        self.api.CloseHandle.restype = wintypes.BOOL

    def _open(self, path, *, directory):
        # FILE_FLAG_OPEN_REPARSE_POINT prevents following the last component.
        flags = 0x00200000 | (0x02000000 if directory else 0x08000000)
        # Include FILE_LIST_DIRECTORY: metadata-only access does not establish
        # the intended share-delete exclusion on all Windows file systems.
        access, sharing = (0x81, 3) if directory else (0x80000000, 1)
        handle = self.api.CreateFileW(str(path), access, sharing, None, 3, flags, None)
        if handle in (None, self.ctypes.c_void_p(-1).value):
            code = self.ctypes.get_last_error()
            if code == 32:
                # A writer/scan temporarily holding a valid cache must not be
                # treated as corruption and trigger a multi-gigabyte download.
                raise RuntimeError('运行资源暂被其他进程占用，请稍后重新校验；已下载文件会保留')
            raise OSError(code, '无法锁定运行资源进行校验')
        return handle

    def _info(self, handle):
        info = self.Information()
        if not self.api.GetFileInformationByHandle(handle, self.ctypes.byref(info)):
            raise OSError(self.ctypes.get_last_error(), '无法读取运行资源文件身份')
        if info.attributes & 0x400:
            raise ValueError('运行资源不能使用重解析路径')
        return info

    def _final(self, handle):
        size = self.api.GetFinalPathNameByHandleW(handle, None, 0, 0)
        if not 0 < size <= 32768:
            raise ValueError('无法确认运行资源文件实际路径')
        buffer = self.ctypes.create_unicode_buffer(size + 1)
        result = self.api.GetFinalPathNameByHandleW(handle, buffer, len(buffer), 0)
        if not 0 < result < len(buffer):
            raise ValueError('运行资源文件实际路径已变化')
        return _windows_normal_path(buffer.value)

    @staticmethod
    def _identity(info):
        return info.volume, info.id_high, info.id_low

    def __enter__(self):
        try:
            # Pin ancestors once too, rather than repeatedly trusting path
            # strings whose parent can be renamed during a long verification.
            for path in (*reversed(self.base.parents), self.base):
                handle = self._open(path, directory=True)
                self.handles.append(handle)
                info = self._info(handle)
                if not info.attributes & 0x10:
                    raise ValueError('运行资源父路径不是目录')
            self.root_path = self._final(self.handles[-1])
            self.dirs[''] = (self.handles[-1], self._identity(info), self.root_path)
            return self
        except BaseException:
            self.__exit__(None, None, None)
            raise

    def __exit__(self, *args):
        while self.handles:
            self.api.CloseHandle(self.handles.pop())

    def hold_directory(self, relative):
        if relative in self.dirs:
            return
        handle = self._open(self.base / relative, directory=True)
        self.handles.append(handle)
        info = self._info(handle)
        expected = _windows_expected_path(self.root_path, relative)
        if not info.attributes & 0x10 or self._final(handle) != expected:
            raise ValueError('运行资源目录身份或实际路径无效')
        self.dirs[relative] = handle, self._identity(info), expected

    @contextmanager
    def file(self, relative):
        import msvcrt
        handle = self._open(self.base / relative, directory=False)
        transferred = False
        try:
            info = self._info(handle)
            if (info.attributes & (0x10 | 0x40) or info.links != 1
                    or self._final(handle) != _windows_expected_path(self.root_path, relative)):
                raise ValueError('运行资源文件类型、链接数或实际路径无效')
            descriptor = msvcrt.open_osfhandle(handle, os.O_RDONLY | os.O_BINARY)
            transferred = True  # CRT now owns the handle, including on errors.
            try:
                stream = os.fdopen(descriptor, 'rb')
            except BaseException:
                os.close(descriptor)
                raise
            with stream:
                before = os.fstat(stream.fileno())
                if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1:
                    raise ValueError('运行资源文件句柄类型无效')
                yield stream, before.st_size
                after = os.fstat(stream.fileno())
                # Windows path stat and CRT fstat expose different ctime
                # semantics on some Python/NTFS builds. File ID/size/mtime are
                # comparable; content is always fully hashed independently.
                identity = lambda row: (row.st_dev, row.st_ino, row.st_size, row.st_mtime_ns)
                if identity(before) != identity(after):
                    raise ValueError('运行资源文件在校验时被修改')
                self.files[relative] = identity(after)
        finally:
            if not transferred:
                self.api.CloseHandle(handle)

    def recheck(self, expected_files, expected_dirs, cancelled):
        # A final exact set and file identity check detects changes/additions
        # after enumeration, without using timestamps to skip any content hash.
        actual, directories = set(), set()
        for folder, dirs, files in os.walk(self.base, followlinks=False):
            _check_cancel(cancelled)
            current = Path(folder)
            for name in dirs:
                relative = (current / name).relative_to(self.base).as_posix()
                if relative not in expected_dirs:
                    return False
                directories.add(relative)
            for name in files:
                relative = (current / name).relative_to(self.base).as_posix()
                if relative not in expected_files:
                    return False
                info = (current / name).lstat()
                identity = (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns)
                if (not stat.S_ISREG(info.st_mode) or getattr(info, 'st_file_attributes', 0) & 0x400
                        or info.st_nlink != 1 or identity != self.files.get(relative)):
                    return False
                actual.add(relative)
        if actual != expected_files or directories != expected_dirs:
            return False
        for handle, identity, path in self.dirs.values():
            _check_cancel(cancelled)
            info = self._info(handle)
            if not info.attributes & 0x10 or self._identity(info) != identity or self._final(handle) != path:
                return False
        return True


def _verify_windows_bundle(bundle, base, *, progress, cancelled):
    expected = {row.path: row for row in bundle.files}
    expected_dirs = {parent.as_posix() for name in expected for parent in PurePosixPath(name).parents if parent.as_posix() != '.'}
    with _WindowsBundleReader(base) as reader:
        actual = set()
        for folder, dirs, files in os.walk(base, followlinks=False):
            _check_cancel(cancelled)
            current = Path(folder)
            for name in dirs:
                relative = (current / name).relative_to(base).as_posix()
                if relative not in expected_dirs:
                    return False
                reader.hold_directory(relative)
            for name in files:
                relative = (current / name).relative_to(base).as_posix()
                if relative not in expected:
                    return False
                actual.add(relative)
        if actual != set(expected):
            return False
        checked = 0
        for row in bundle.files:
            _check_cancel(cancelled)
            digest, size = hashlib.sha256(), 0
            with reader.file(row.path) as (stream, expected_size):
                if expected_size != row.size:
                    return False
                while chunk := stream.read(CHUNK_BYTES):
                    _check_cancel(cancelled)
                    size += len(chunk)
                    if size > row.size:
                        return False
                    digest.update(chunk)
                    _progress(progress, bundle, 'verify', checked + size, bundle.unpacked_size)
            if size != row.size or digest.hexdigest() != row.sha256:
                return False
            checked += size
        return reader.recheck(set(expected), expected_dirs, cancelled)


def verify_cached_bundle(manifest: VerifiedRuntimeManifest, bundle_id, path, *, progress=None, cancelled=None) -> bool:
    """Recheck exact member set and every hash; markers are never sufficient."""
    if not isinstance(manifest, VerifiedRuntimeManifest):
        raise TypeError('需要先验证运行资源签名')
    bundle = manifest.bundle(bundle_id)
    base = Path(path)
    try:
        if os.name == 'nt':
            return _verify_windows_bundle(bundle, base, progress=progress, cancelled=cancelled)
        _ordinary(base, directory=True)
        expected = {row.path: row for row in bundle.files}
        expected_dirs = {parent.as_posix() for name in expected for parent in PurePosixPath(name).parents if parent.as_posix() != '.'}
        actual = set()
        for folder, dirs, files in os.walk(base, followlinks=False):
            _check_cancel(cancelled)
            current = Path(folder)
            _ordinary(current, directory=True)
            for name in dirs:
                directory = current / name
                _ordinary(directory, directory=True)
                if directory.relative_to(base).as_posix() not in expected_dirs:
                    return False
            for name in files:
                target = current / name
                _ordinary(target, directory=False)
                relative = target.relative_to(base).as_posix()
                if relative not in expected:
                    return False
                actual.add(relative)
        if actual != set(expected):
            return False
        checked = 0
        for row in bundle.files:
            target = base / row.path
            if target.stat().st_size != row.size:
                return False
            size, digest = _hash_file(target, cancelled=cancelled,
                callback=lambda done: _progress(progress, bundle, 'verify', checked + done, bundle.unpacked_size))
            if size != row.size or digest != row.sha256:
                return False
            checked += size
        return True
    except InterruptedError:
        raise
    except (OSError, ValueError):
        return False


class _BundleLock:
    """An OS-released lock: no stale-PID deletion and no unlink-lock race."""
    def __init__(self, path):
        self.path = path
        self.stream = None

    def __enter__(self):
        _ordinary(self.path, directory=False, missing=True)
        self.stream = self.path.open('a+b')
        try:
            _ordinary(self.path, directory=False)
            if self.path.stat().st_size == 0:
                self.stream.write(b'0')
                self.stream.flush()
            self.stream.seek(0)
            if os.name == 'nt':
                import msvcrt
                msvcrt.locking(self.stream.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(self.stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            return self
        except OSError:
            self.stream.close()
            raise RuntimeError('该运行资源正在另一个窗口准备，请稍后重试') from None
        except Exception:
            self.stream.close()
            raise

    def __exit__(self, *args):
        # Closing releases the kernel lock even after a cancelled preparation.
        self.stream.close()


def cleanup_completed_archives(manifest, cache_root):
    """Best-effort exact ZIP cleanup, only after the caller registers all bundles.

    Never removes partial downloads, ready resources or unknown files. A busy
    bundle or unusual file is retained; cleanup cannot invalidate successful
    preparation and performs no recursive deletion or additional archive hash.
    """
    if not isinstance(manifest, VerifiedRuntimeManifest):
        raise TypeError('需要先验证完整运行资源清单')
    result = {'removed_bytes': 0, 'removed': [], 'retained': []}
    cache = Path(cache_root)
    for bundle in manifest.bundles:
        archive = cache / 'downloads' / (bundle.archive_sha256 + '.zip')
        try:
            if not os.path.lexists(archive):
                continue
            _ordinary(cache, directory=True)
            _ordinary(cache / 'downloads', directory=True)
            lock = cache / 'locks' / (bundle.id + '-' + bundle.archive_sha256 + '.lock')
            _ordinary(lock, directory=False)
            with _BundleLock(lock):
                _ordinary(archive, directory=False)
                if archive.stat().st_size != bundle.archive_size:
                    result['retained'].append(str(archive))
                    continue
                archive.unlink()
                result['removed'].append(str(archive))
                result['removed_bytes'] += bundle.archive_size
        except (OSError, ValueError, RuntimeError):
            result['retained'].append(str(archive))
    return result


def _download(bundle, cache, *, progress, cancelled, opener):
    downloads = _mkdir(cache / 'downloads')
    archive = downloads / (bundle.archive_sha256 + '.zip')
    part = downloads / (bundle.archive_sha256 + '.zip.part')
    if os.path.lexists(archive):
        _ordinary(archive, directory=False)
        if archive.stat().st_size == bundle.archive_size:
            size, digest = _hash_file(archive, cancelled=cancelled)
            if size == bundle.archive_size and digest == bundle.archive_sha256:
                return archive
        _ordinary(archive, directory=False).unlink()
    _ordinary(part, directory=False, missing=True)
    offset = part.stat().st_size if part.exists() else 0
    if offset == bundle.archive_size:
        size, digest = _hash_file(part, cancelled=cancelled)
        if size == bundle.archive_size and digest == bundle.archive_sha256:
            os.rename(part, archive)
            return archive
        part.unlink()
        offset = 0
    elif offset > bundle.archive_size:
        part.unlink()
        offset = 0
    if shutil.disk_usage(cache).free < bundle.archive_size - offset + bundle.unpacked_size + 64 * 1024**2:
        raise OSError('运行资源所在磁盘空间不足')
    headers = {'X-Voice-Client': 'desktop', 'Accept-Encoding': 'identity'}
    if offset:
        headers['Range'] = f'bytes={offset}-'
    _check_cancel(cancelled)
    request = urllib.request.Request(bundle.url, headers=headers)
    opener = opener or urllib.request.build_opener(NoRedirect())
    try:
        response = opener.open(request, timeout=30)
    except (urllib.error.URLError, TimeoutError):
        raise RuntimeError('无法连接运行资源服务，稍后可继续下载') from None
    with response:
        actual_url = response.geturl() if hasattr(response, 'geturl') else bundle.url
        if actual_url != bundle.url or response.headers.get('Content-Encoding', 'identity').lower() != 'identity':
            raise ValueError('运行资源下载发生了不允许的跳转或编码')
        if response.status == 200:
            offset = 0
        elif response.status == 206:
            expected = f'bytes {offset}-{bundle.archive_size - 1}/{bundle.archive_size}'
            if response.headers.get('Content-Range') != expected:
                raise ValueError('运行资源续传响应无效')
        else:
            raise ValueError('运行资源下载响应无效')
        content_length = response.headers.get('Content-Length')
        if content_length is not None and content_length != str(bundle.archive_size - offset):
            raise ValueError('运行资源下载长度无效')
        digest = hashlib.sha256()
        if offset:
            with part.open('rb') as source:
                while chunk := source.read(CHUNK_BYTES):
                    _check_cancel(cancelled)
                    digest.update(chunk)
        done = offset
        _progress(progress, bundle, 'download', done, bundle.archive_size)
        with part.open('ab' if offset else 'wb') as target:
            _ordinary(part, directory=False)
            while True:
                _check_cancel(cancelled)
                chunk = response.read(CHUNK_BYTES)
                if not chunk:
                    break
                done += len(chunk)
                if done > bundle.archive_size:
                    raise ValueError('运行资源下载超过清单大小')
                target.write(chunk)
                digest.update(chunk)
                _progress(progress, bundle, 'download', done, bundle.archive_size)
            target.flush()
            os.fsync(target.fileno())
    if done != bundle.archive_size:
        raise RuntimeError('运行资源下载未完成，稍后可继续下载')
    if digest.hexdigest() != bundle.archive_sha256:
        _ordinary(part, directory=False).unlink()
        raise ValueError('运行资源下载哈希校验失败，请重新下载')
    _ordinary(archive, directory=False, missing=True)
    os.rename(part, archive)
    return archive


def _zip_directory_preflight(path, expected_count):
    """Bound ZIP metadata before ZipFile allocates its central-directory list.

    Resource archives are below 2 GiB and 40,000 members, so global ZIP64 and
    comments are unnecessary. Per-file ZIP64 local headers remain supported.
    """
    size = path.stat().st_size
    if size < 22:
        raise ValueError('运行资源 ZIP 目录无效')
    with path.open('rb') as stream:
        stream.seek(-22, os.SEEK_END)
        signature, disk, cd_disk, disk_count, count, cd_size, cd_start, comment = struct.unpack('<4s4H2LH', stream.read(22))
        if (signature != b'PK\x05\x06' or disk or cd_disk or comment or count != expected_count
                or disk_count != count or not 0 < count <= MAX_FILES
                or cd_size > 64 * 1024**2 or cd_start + cd_size != size - 22):
            raise ValueError('运行资源 ZIP 目录数量或大小无效')
        stream.seek(cd_start)
        end = cd_start + cd_size
        for _ in range(count):
            if stream.tell() + 46 > end:
                raise ValueError('运行资源 ZIP 目录被截断')
            header = struct.unpack('<4s6H3L5H2L', stream.read(46))
            name_size, extra_size, comment_size = header[10:13]
            if (header[0] != b'PK\x01\x02' or not 0 < name_size <= 512
                    or extra_size > 1024 or comment_size > 1024 or header[13]
                    or any(header[index] == 0xffffffff for index in (8, 9, 16))
                    or stream.tell() + name_size + extra_size + comment_size > end):
                raise ValueError('运行资源 ZIP 目录成员无效')
            stream.seek(name_size + extra_size + comment_size, os.SEEK_CUR)
        if stream.tell() != end:
            raise ValueError('运行资源 ZIP 目录包含多余数据')


def _extract(bundle, archive, destination, *, progress, cancelled):
    expected = {row.path: row for row in bundle.files}
    _zip_directory_preflight(archive, len(expected))
    with zipfile.ZipFile(archive) as source:
        infos = source.infolist()
        if (len(infos) != len(expected) or len({info.filename.casefold() for info in infos}) != len(infos)
                or {info.filename for info in infos} != set(expected)):
            raise ValueError('运行资源归档内容与签名清单不符')
        for info in infos:
            validate_resource_path(info.filename, bundle.root)
            row = expected[info.filename]
            kind = stat.S_IFMT(info.external_attr >> 16)
            if (info.is_dir() or kind not in (0, stat.S_IFREG) or info.external_attr & 0x410
                    or info.flag_bits & 1 or info.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED)
                    or info.file_size != row.size or info.file_size > MAX_FILE_BYTES
                    or (info.file_size > 65536 and info.file_size > max(1, info.compress_size) * 1000)):
                raise ValueError('运行资源归档文件类型或压缩比无效')
        done = 0
        for info in infos:
            _check_cancel(cancelled)
            row = expected[info.filename]
            target = destination / row.path
            _mkdir(target.parent)
            _ordinary(target, directory=False, missing=True)
            size, digest = 0, hashlib.sha256()
            with source.open(info) as incoming, target.open('xb') as outgoing:
                _ordinary(target, directory=False)
                while True:
                    _check_cancel(cancelled)
                    chunk = incoming.read(min(CHUNK_BYTES, row.size - size + 1))
                    if not chunk:
                        break
                    size += len(chunk)
                    if size > row.size:
                        raise ValueError('运行资源解压超过签名大小')
                    outgoing.write(chunk)
                    digest.update(chunk)
                    _progress(progress, bundle, 'extract', done + size, bundle.unpacked_size)
            if size != row.size or digest.hexdigest() != row.sha256:
                raise ValueError('运行资源解压哈希校验失败')
            done += size


def prepare_runtime_bundle(manifest: VerifiedRuntimeManifest, bundle_id, cache_root, *, progress=None,
                           cancelled=None, opener=None) -> Path:
    if not isinstance(manifest, VerifiedRuntimeManifest):
        raise TypeError('需要先验证运行资源签名')
    if not manifest.not_before <= time.time() < manifest.expires_at:
        raise ValueError('运行资源清单尚未生效或已过期')
    bundle = manifest.bundle(bundle_id)
    cache = _mkdir(Path(cache_root))
    ready, staging, locks = (_mkdir(cache / name) for name in ('ready', 'staging', 'locks'))
    stem = bundle.id + '-' + bundle.archive_sha256
    _check_cancel(cancelled)
    with _BundleLock(locks / (stem + '.lock')):
        for candidate in sorted(ready.glob(stem + '-*')):
            if not re.fullmatch(re.escape(stem) + '-[a-f0-9]{32}', candidate.name):
                continue
            if verify_cached_bundle(manifest, bundle_id, candidate, progress=progress, cancelled=cancelled):
                _progress(progress, bundle, 'ready', bundle.unpacked_size, bundle.unpacked_size)
                return candidate
        archive = _download(bundle, cache, progress=progress, cancelled=cancelled, opener=opener)
        temporary = staging / (stem + '-' + uuid.uuid4().hex)
        destination = ready / (stem + '-' + uuid.uuid4().hex)
        _mkdir(temporary)
        try:
            _extract(bundle, archive, temporary, progress=progress, cancelled=cancelled)
            if not verify_cached_bundle(manifest, bundle_id, temporary, progress=progress, cancelled=cancelled):
                raise ValueError('运行资源暂存校验失败')
            _check_cancel(cancelled)
            if not manifest.not_before <= time.time() < manifest.expires_at:
                raise ValueError('运行资源清单已过期，请重新获取清单')
            _ordinary(destination, directory=True, missing=True)
            if os.path.lexists(destination):
                raise ValueError('运行资源提交目标已存在')
            for attempt in range(5):
                try:
                    os.rename(temporary, destination)
                    break
                except PermissionError as error:
                    # Windows scanners can briefly retain a directory after
                    # read handles close. Retry only this fresh atomic commit;
                    # never overwrite a ready directory or weaken permissions.
                    if getattr(error, 'winerror', None) not in (5, 32) or attempt == 4:
                        raise
                    _check_cancel(cancelled)
                    _ordinary(temporary, directory=True)
                    _ordinary(destination, directory=True, missing=True)
                    if os.path.lexists(destination):
                        raise ValueError('运行资源提交目标已存在')
                    time.sleep(.05 * 2 ** attempt)
        finally:
            # The target is a newly generated, bounded child of our staging dir.
            # Never remove cached/working runtime directories on a failure.
            if temporary.exists():
                _ordinary(temporary, directory=True)
                if temporary.parent != staging or not temporary.name.startswith(stem + '-'):
                    raise ValueError('运行资源暂存清理路径无效')
                shutil.rmtree(temporary)
        _progress(progress, bundle, 'ready', bundle.unpacked_size, bundle.unpacked_size)
        return destination


def prepare_runtime_resources(envelope, cache_root, *, progress=None, cancelled=None, trusted_keys=None,
                              expected_origin='https://example.com', allowed_origins=(), opener=None):
    manifest = (envelope if isinstance(envelope, VerifiedRuntimeManifest) else
                verify_runtime_manifest(envelope, trusted_keys=trusted_keys,
                    expected_origin=expected_origin, allowed_origins=allowed_origins))
    return {bundle.id: prepare_runtime_bundle(manifest, bundle.id, cache_root,
                progress=progress, cancelled=cancelled, opener=opener) for bundle in manifest.bundles}
