"""Fail-closed integrity checks for a signed, complete thin-client installation.

The trusted public keys are embedded in publisher-built code, never loaded from
the release directory or an HTTP response. This is a local integrity check, not
remote attestation: a machine owner can patch executable code and its checks.
"""
from __future__ import annotations

import base64
import binascii
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import secrets
import stat
import sys
import time
from dataclasses import dataclass
from urllib.parse import urlsplit

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

SCHEMA = "voxmod-client-release-v1"
MANIFEST_NAME = "release-manifest.json"
SIGNATURE_NAME = "release-manifest.sig"
RESERVED_FILES = frozenset({MANIFEST_NAME, SIGNATURE_NAME})

# The release builder generates and compiles this module with reviewed raw
# 32-byte public roots. It never contains a corresponding private signing key.
try:
    from ._release_trust import TRUSTED_RELEASE_PUBLIC_KEYS
except ImportError:
    TRUSTED_RELEASE_PUBLIC_KEYS: dict[str, bytes] = {}

MAX_MANIFEST_BYTES = 4 * 1024 * 1024
MAX_FILES = 10000
MAX_FILE_BYTES = 2 * 1024 * 1024 * 1024
MAX_TOTAL_BYTES = 4 * 1024 * 1024 * 1024
MAX_PATH_BYTES = 1024
MAX_PATH_DEPTH = 32
MAX_RELEASE_LIFETIME = 180 * 24 * 3600
MAX_CLOCK_SKEW = 300
MAX_ROLLBACK_BYTES = 65536
MAX_ROLLBACK_ENTRIES = 64

_FIELDS = frozenset({"schema", "key_id", "release_id", "build", "channel", "sequence",
                     "created_at", "expires_at", "domain", "files"})
_IDENTIFIER = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,95}\Z")
_SHA256 = re.compile(r"[0-9a-f]{64}\Z")
_WINDOWS_DEVICES = {"con", "prn", "aux", "nul", *("com" + str(i) for i in range(1, 10)),
                    *("lpt" + str(i) for i in range(1, 10))}
_PRIVATE_SEGMENTS = frozenset({"engine", "models", "worker_vendor", "private", "secrets", "keys", ".git",
                              ".env", "torch", "torchaudio", "onnxruntime", "fairseq", "transformers",
                              "faiss", "infer_pack", "hubert_base", "rmvpe", "components"})
_PRIVATE_SUFFIXES = frozenset({".pth", ".pt", ".ckpt", ".onnx", ".index", ".npy", ".npz", ".safetensors",
                              ".bin", ".key", ".pem", ".pfx", ".p12", ".env", ".sqlite", ".sqlite3", ".db",
                              ".pdb", ".map", ".py", ".pyc", ".pyo", ".pyi", ".pyx", ".pxd", ".pxi",
                              ".c", ".cc", ".cpp", ".cxx", ".h", ".hpp", ".obj", ".o", ".lib",
                              ".ps1", ".cmd", ".bat", ".vbs"})


class ReleaseIntegrityError(RuntimeError):
    """The installation cannot safely request a cloud inference lease."""


def _is_packaged() -> bool:
    # Nuitka exposes __compiled__ rather than requiring PyInstaller's sys.frozen.
    return bool(getattr(sys, "frozen", False) or "__compiled__" in globals())


@dataclass(frozen=True)
class VerifiedRelease:
    release_id: str
    manifest_digest: str
    sequence: int
    build: str
    channel: str
    domain: str
    key_id: str
    created_at: int
    expires_at: int
    file_count: int
    total_bytes: int

    def approval_claim(self) -> dict:
        # These values identify a signed release, not proof of an unmodified
        # remote machine. The server independently checks its release allowlist.
        return {"release_id": self.release_id, "manifest_digest": self.manifest_digest,
                "sequence": self.sequence, "channel": self.channel, "build": self.build}


def canonical_manifest(value: dict) -> bytes:
    """Shared wire representation; builders retain private signing keys outside it."""
    try:
        return json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(",", ":"),
                          allow_nan=False).encode("ascii")
    except (TypeError, ValueError, UnicodeError):
        raise ReleaseIntegrityError("Invalid release manifest JSON") from None


def _unique_object(items):
    result = {}
    for key, value in items:
        if key in result:
            raise ReleaseIntegrityError("Duplicate manifest JSON member")
        result[key] = value
    return result


def _integer(value, minimum=0, maximum=(1 << 63) - 1):
    if type(value) is not int or not minimum <= value <= maximum:
        raise ReleaseIntegrityError("Invalid release manifest integer")
    return value


def _identifier(value):
    if not isinstance(value, str) or not _IDENTIFIER.fullmatch(value):
        raise ReleaseIntegrityError("Invalid release identifier")
    return value


def validate_domain(value: str) -> str:
    """Canonical host[:port], including bracketed IPv6 for isolated QA only."""
    if not isinstance(value, str) or len(value) > 253 or value != value.lower() or not value.isascii():
        raise ReleaseIntegrityError("Invalid release domain")
    try:
        parsed = urlsplit("https://" + value)
        port = parsed.port
    except ValueError:
        raise ReleaseIntegrityError("Invalid release domain") from None
    if (not value or not parsed.hostname or parsed.netloc != value or parsed.username or parsed.password
            or parsed.path or parsed.query or parsed.fragment or value.endswith(".")
            or (port is not None and not 1 <= port <= 65535)
            or any(c.isspace() for c in value) or "\\" in value):
        raise ReleaseIntegrityError("Invalid release domain")
    if ":" not in parsed.hostname:
        labels = parsed.hostname.split(".")
        if any(not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label) for label in labels):
            raise ReleaseIntegrityError("Invalid release domain")
    return value


def assert_public_path(value: str) -> PurePosixPath:
    if (not isinstance(value, str) or not value or not value.isascii() or len(value) > MAX_PATH_BYTES
            or any(ord(c) < 32 or ord(c) == 127 for c in value) or any(c in value for c in "\\:\x00<>\"|?*")):
        raise ReleaseIntegrityError("Unsafe release path")
    path = PurePosixPath(value)
    if (not path.parts or path.is_absolute() or path.as_posix() != value or len(path.parts) > MAX_PATH_DEPTH
            or any(part in {".", ".."} or part.endswith((" ", ".")) for part in path.parts)
            or any(part.split(".", 1)[0].lower() in _WINDOWS_DEVICES for part in path.parts)):
        raise ReleaseIntegrityError("Unsafe release path")
    lowered = value.lower()
    if (any(part.lower() in _PRIVATE_SEGMENTS for part in path.parts)
            or path.suffix.lower() in _PRIVATE_SUFFIXES
            or any(fragment in lowered for fragment in ("onnxruntime_providers_", "torch_cuda", "libtorch", "cublas", "cudnn"))):
        raise ReleaseIntegrityError("Private inference or executable script asset in thin client")
    if path.name.lower() in {name.lower() for name in RESERVED_FILES} and value not in RESERVED_FILES:
        raise ReleaseIntegrityError("Reserved manifest filename alias")
    return path


def _safe_stat(path: Path, *, directory=False):
    try:
        info = path.lstat()
    except OSError:
        raise ReleaseIntegrityError("Missing or unreadable release entry") from None
    if (stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400
            or not (stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode))):
        raise ReleaseIntegrityError("Release symlink, reparse point or special entry")
    if not directory and info.st_nlink > 1:
        raise ReleaseIntegrityError("Release hard links are forbidden")
    return info


def _root(root: Path) -> Path:
    root = Path(root).absolute()
    # Include parent junctions: the installation must not redirect through a
    # user-controlled junction even if its final path remains inside the root.
    for parent in reversed((root, *root.parents)):
        _safe_stat(parent, directory=True)
    return root


def _read_bounded(path: Path, limit: int) -> bytes:
    before = _safe_stat(path)
    if before.st_size > limit:
        raise ReleaseIntegrityError("Release metadata exceeds size limit")
    try:
        with path.open("rb") as stream:
            value = stream.read(limit + 1)
    except OSError:
        raise ReleaseIntegrityError("Unreadable release metadata") from None
    if len(value) > limit:
        raise ReleaseIntegrityError("Release metadata exceeds size limit")
    after = _safe_stat(path)
    if (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns) != (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns):
        raise ReleaseIntegrityError("Release metadata changed during verification")
    return value


def _hash_file(path: Path, expected_size: int) -> str:
    before = _safe_stat(path)
    if before.st_size != expected_size or before.st_size > MAX_FILE_BYTES:
        raise ReleaseIntegrityError("Release file size mismatch")
    digest = hashlib.sha256()
    count = 0
    try:
        with path.open("rb") as stream:
            while chunk := stream.read(512 * 1024):
                count += len(chunk)
                if count > expected_size:
                    raise ReleaseIntegrityError("Release file changed during verification")
                digest.update(chunk)
    except OSError:
        raise ReleaseIntegrityError("Unreadable release file") from None
    after = _safe_stat(path)
    if count != expected_size or (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns) != (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns):
        raise ReleaseIntegrityError("Release file changed during verification")
    return digest.hexdigest()


def _entries(root: Path) -> dict[str, int]:
    entries = {}
    folded = set()
    total = 0
    directory_count = 0
    pending = [(root, 0)]
    while pending:
        directory, depth = pending.pop()
        _safe_stat(directory, directory=True)
        if depth >= MAX_PATH_DEPTH:
            raise ReleaseIntegrityError("Release path depth limit exceeded")
        try:
            with os.scandir(directory) as listing:
                for item in listing:
                    name = Path(item.path).relative_to(root).as_posix()
                    assert_public_path(name)
                    key = name.casefold()
                    if key in folded:
                        raise ReleaseIntegrityError("Case-aliased release path")
                    folded.add(key)
                    info = item.stat(follow_symlinks=False)
                    if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
                        raise ReleaseIntegrityError("Release symlink or reparse point")
                    if stat.S_ISDIR(info.st_mode):
                        directory_count += 1
                        if directory_count > MAX_FILES:
                            raise ReleaseIntegrityError("Too many release directories")
                        pending.append((Path(item.path), depth + 1))
                    elif stat.S_ISREG(info.st_mode):
                        _safe_stat(Path(item.path))
                        if name in RESERVED_FILES:
                            continue
                        if len(entries) >= MAX_FILES or info.st_size > MAX_FILE_BYTES:
                            raise ReleaseIntegrityError("Release file limit exceeded")
                        entries[name] = info.st_size
                        total += info.st_size
                        if total > MAX_TOTAL_BYTES:
                            raise ReleaseIntegrityError("Release total size limit exceeded")
                    else:
                        raise ReleaseIntegrityError("Special release entry")
        except OSError:
            raise ReleaseIntegrityError("Unreadable release directory") from None
    return entries


def collect_release_files(root: Path) -> list[dict]:
    """Build-tool helper: hash the same exact set the runtime will verify."""
    root = _root(root)
    entries = _entries(root)
    return [{"path": name, "size": entries[name], "sha256": _hash_file(root / name, entries[name])}
            for name in sorted(entries)]


def _validate_manifest(value, expected_domain, expected_channel, now):
    if not isinstance(value, dict) or set(value) != _FIELDS or value.get("schema") != SCHEMA:
        raise ReleaseIntegrityError("Unsupported release manifest schema")
    for field in ("key_id", "release_id", "build", "channel"):
        _identifier(value[field])
    _integer(value["sequence"], 1)
    created = _integer(value["created_at"], 1)
    expires = _integer(value["expires_at"], 1)
    if not created < expires <= created + MAX_RELEASE_LIFETIME or created > now + MAX_CLOCK_SKEW or expires <= now:
        raise ReleaseIntegrityError("Release signature is expired or not yet valid")
    if validate_domain(value["domain"]) != validate_domain(expected_domain):
        raise ReleaseIntegrityError("Release service domain mismatch")
    if expected_channel is not None and value["channel"] != expected_channel:
        raise ReleaseIntegrityError("Release channel mismatch")
    files = value["files"]
    if not isinstance(files, list) or not 1 <= len(files) <= MAX_FILES:
        raise ReleaseIntegrityError("Invalid release file count")
    names, folded, total = [], set(), 0
    for item in files:
        if not isinstance(item, dict) or set(item) != {"path", "size", "sha256"}:
            raise ReleaseIntegrityError("Invalid release file record")
        assert_public_path(item["path"])
        if item["path"] in RESERVED_FILES or item["path"].casefold() in folded:
            raise ReleaseIntegrityError("Duplicate or reserved release file")
        folded.add(item["path"].casefold())
        names.append(item["path"])
        total += _integer(item["size"], 0, MAX_FILE_BYTES)
        if not isinstance(item["sha256"], str) or not _SHA256.fullmatch(item["sha256"]):
            raise ReleaseIntegrityError("Invalid release file digest")
    if names != sorted(names) or total > MAX_TOTAL_BYTES:
        raise ReleaseIntegrityError("Noncanonical or oversized release file list")
    return total


def verify_release(root: Path, *, expected_domain: str, expected_channel: str | None = None,
                   trusted_keys: dict[str, bytes] | None = None, now: int | None = None,
                   rollback_store: "DpapiRollbackStore | None" = None) -> VerifiedRelease:
    """Validate signatures, constraints and all installation files on every call.

    No result cache is authoritative. Test root injection is prohibited whenever
    sys.frozen is true; a signed manifest cannot introduce its own trusted key.
    """
    if trusted_keys is not None and _is_packaged():
        raise ReleaseIntegrityError("Frozen clients cannot inject release trust roots")
    keys = TRUSTED_RELEASE_PUBLIC_KEYS if trusted_keys is None else trusted_keys
    if not isinstance(keys, dict) or not keys:
        raise ReleaseIntegrityError("This build has no embedded release trust root")
    root = _root(root)
    try:
        raw = _read_bounded(root / MANIFEST_NAME, MAX_MANIFEST_BYTES)
        value = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_object,
                           parse_constant=lambda _: (_ for _ in ()).throw(ReleaseIntegrityError("Nonfinite release JSON")))
    except (ValueError, UnicodeError, RecursionError):
        raise ReleaseIntegrityError("Invalid release manifest JSON") from None
    total = _validate_manifest(value, expected_domain, expected_channel, time.time() if now is None else now)
    key = keys.get(value["key_id"])
    if not isinstance(key, bytes) or len(key) != 32:
        raise ReleaseIntegrityError("Untrusted release signing key")
    try:
        signature = base64.b64decode(_read_bounded(root / SIGNATURE_NAME, 128).strip(), validate=True)
        if len(signature) != 64:
            raise ValueError("signature length")
        canonical = canonical_manifest(value)
        Ed25519PublicKey.from_public_bytes(key).verify(signature, canonical)
    except (ValueError, binascii.Error, InvalidSignature):
        raise ReleaseIntegrityError("Release signature verification failed") from None
    entries = _entries(root)
    expected = {item["path"]: item for item in value["files"]}
    if set(entries) != set(expected):
        raise ReleaseIntegrityError("Release contains missing or additional files")
    for name, item in expected.items():
        if entries[name] != item["size"] or _hash_file(root / name, item["size"]) != item["sha256"]:
            raise ReleaseIntegrityError("Release file digest mismatch")
    # Detect ordinary concurrent replacement/addition during a long scan as well.
    if _entries(root) != entries or _read_bounded(root / MANIFEST_NAME, MAX_MANIFEST_BYTES) != raw:
        raise ReleaseIntegrityError("Release changed during verification")
    result = VerifiedRelease(value["release_id"], hashlib.sha256(canonical).hexdigest(), value["sequence"],
                             value["build"], value["channel"], value["domain"], value["key_id"],
                             value["created_at"], value["expires_at"], len(entries), total)
    if rollback_store is not None:
        rollback_store.check_and_record(result)
    return result


class DpapiRollbackStore:
    """Same-user DPAPI history, advisory against accidental local downgrades.

    Deleting the history or patching client code defeats it. Server release
    minimums/revocations are the independent, authoritative security boundary.
    """
    def __init__(self, path: Path):
        self.path = Path(path)

    def _protect(self, value: bytes, decrypt=False):
        from .account import protect
        return protect(value, decrypt)

    def check_and_record(self, release: VerifiedRelease) -> None:
        value = {"schema": 1, "entries": {}}
        if self.path.exists():
            try:
                encoded = _read_bounded(self.path, MAX_ROLLBACK_BYTES)
                value = json.loads(self._protect(encoded, True), object_pairs_hook=_unique_object)
                if (not isinstance(value, dict) or set(value) != {"schema", "entries"} or type(value["schema"]) is not int or value["schema"] != 1
                        or not isinstance(value["entries"], dict) or len(value["entries"]) > MAX_ROLLBACK_ENTRIES):
                    raise ValueError("invalid rollback history")
                for entry in value["entries"].values():
                    if (not isinstance(entry, dict) or set(entry) != {"sequence", "release_id", "manifest_digest"}
                            or not _SHA256.fullmatch(entry["manifest_digest"])):
                        raise ValueError("invalid rollback entry")
                    _integer(entry["sequence"], 1)
                    _identifier(entry["release_id"])
            except (OSError, ValueError, TypeError, RuntimeError):
                raise ReleaseIntegrityError("Local release history cannot be verified") from None
        identity = release.domain + "/" + release.channel
        entry = value["entries"].get(identity)
        if entry and (release.sequence < entry["sequence"] or
                      release.sequence == entry["sequence"] and release.manifest_digest != entry["manifest_digest"]):
            raise ReleaseIntegrityError("Local release downgrade or sequence reuse rejected")
        if entry and release.sequence == entry["sequence"]:
            return
        if identity not in value["entries"] and len(value["entries"]) >= MAX_ROLLBACK_ENTRIES:
            raise ReleaseIntegrityError("Local release history capacity exceeded")
        value["entries"][identity] = {"sequence": release.sequence, "release_id": release.release_id,
                                      "manifest_digest": release.manifest_digest}
        encoded = self._protect(canonical_manifest(value))
        if len(encoded) > MAX_ROLLBACK_BYTES:
            raise ReleaseIntegrityError("Local release history exceeds size limit")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        pending = self.path.with_name(self.path.name + "." + secrets.token_hex(8) + ".pending")
        try:
            with pending.open("xb") as stream:
                stream.write(encoded)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(pending, self.path)
        finally:
            pending.unlink(missing_ok=True)


def check_current_release(root: Path | None = None, *, expected_domain: str | None = None,
                          rollback_path: Path | None = None) -> VerifiedRelease | None:
    """Entry-point and pre-lease check using only compiled publisher trust roots.

    Source development must opt in to unsigned execution explicitly. Frozen
    clients never honor that opt-in and always scan their actual executable's
    entire containing directory, including bundled DLLs and public resources.
    """
    frozen = _is_packaged()
    if not frozen and os.environ.get("VOICE_STUDIO_ALLOW_UNSIGNED_SOURCE") == "1":
        return None
    if frozen:
        actual_root = Path(sys.executable).absolute().parent
        if root is not None and Path(root).absolute() != actual_root:
            raise ReleaseIntegrityError("Frozen release root must contain this executable")
        root = actual_root
    else:
        root = Path(root) if root is not None else Path(__file__).resolve().parents[2]
    if expected_domain is None:
        # Both resource layouts are signed as part of the full installation.
        candidates = [root / "data/service.json", root / "_internal/data/service.json"]
        service = next((candidate for candidate in candidates if candidate.is_file()), None)
        if service is None:
            raise ReleaseIntegrityError("Signed cloud service configuration is missing")
        try:
            origin = json.loads(_read_bounded(service, 8192))["url"]
            parsed = urlsplit(origin)
            if (parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password
                    or parsed.path not in {"", "/"} or parsed.query or parsed.fragment):
                raise ValueError("invalid cloud origin")
            expected_domain = validate_domain(parsed.netloc)
        except (KeyError, TypeError, ValueError, UnicodeError):
            raise ReleaseIntegrityError("Invalid signed cloud service configuration") from None
    if rollback_path is None:
        from .domain import user_root
        rollback_path = user_root() / "release-history.dpapi"
    return verify_release(root, expected_domain=expected_domain,
                          rollback_store=DpapiRollbackStore(rollback_path))
