"""Windows CNG P-256 proof keys: TPM preferred, explicit software fallback.

Private material is never exported. A provider label is not remote attestation;
the server must treat both providers as ordinary, untrusted proof-of-possession.
"""
from __future__ import annotations
import base64
import ctypes
import hashlib
import json
import os
import re
import struct
import threading
from pathlib import Path
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec, utils
from .domain import atomic_json, user_root

PROVIDERS = ('Microsoft Platform Crypto Provider', 'Microsoft Software Key Storage Provider')


class DeviceKeyError(RuntimeError):
    pass


class WindowsDeviceKey:
    def __init__(self, root: Path | None = None, *, prefer_tpm=True):
        # Refresh signs on a background thread; cancellation can close the key
        # concurrently. Never release a native CNG handle during SignHash.
        self._lock = threading.RLock()
        if os.name != 'nt':
            raise DeviceKeyError('此客户端的设备密钥需要 Windows CNG')
        from ctypes import wintypes as w
        self.root = Path(root or user_root())
        scope = hashlib.sha256(str(self.root.resolve()).casefold().encode()).hexdigest()[:32]
        self.key_name = 'VoxMod.SecurityV2.' + scope
        self.provider = ctypes.c_void_p()
        self.key = ctypes.c_void_p()
        self.lib = ctypes.WinDLL('ncrypt')
        handle = ctypes.c_void_p
        signatures = {
            'NCryptOpenStorageProvider': ([ctypes.POINTER(handle), w.LPCWSTR, w.DWORD], w.LONG),
            'NCryptOpenKey': ([handle, ctypes.POINTER(handle), w.LPCWSTR, w.DWORD, w.DWORD], w.LONG),
            'NCryptCreatePersistedKey': ([handle, ctypes.POINTER(handle), w.LPCWSTR, w.LPCWSTR, w.DWORD, w.DWORD], w.LONG),
            'NCryptSetProperty': ([handle, w.LPCWSTR, ctypes.c_void_p, w.DWORD, w.DWORD], w.LONG),
            'NCryptGetProperty': ([handle, w.LPCWSTR, ctypes.c_void_p, w.DWORD, ctypes.POINTER(w.DWORD), w.DWORD], w.LONG),
            'NCryptFinalizeKey': ([handle, w.DWORD], w.LONG),
            'NCryptExportKey': ([handle, handle, w.LPCWSTR, ctypes.c_void_p, ctypes.c_void_p, w.DWORD, ctypes.POINTER(w.DWORD), w.DWORD], w.LONG),
            'NCryptSignHash': ([handle, ctypes.c_void_p, ctypes.c_void_p, w.DWORD, ctypes.c_void_p, w.DWORD, ctypes.POINTER(w.DWORD), w.DWORD], w.LONG),
            'NCryptDeleteKey': ([handle, w.DWORD], w.LONG),
            'NCryptFreeObject': ([handle], w.LONG),
        }
        for name, (args, result) in signatures.items():
            fn = getattr(self.lib, name)
            fn.argtypes, fn.restype = args, result
        path = self.root / 'device-public-v2.json'
        if path.exists():
            try:
                saved = json.loads(path.read_text(encoding='utf-8'))
                if saved['provider'] not in PROVIDERS or saved['key_name'] != self.key_name:
                    raise ValueError('Invalid device key reference')
                self._open(saved['provider'], create=False)
                self._public()
                if saved['public_key'] != self.public_key:
                    raise ValueError('Device key reference changed')
            except Exception as exc:
                self.close()
                raise DeviceKeyError('无法打开已绑定的设备密钥，请重新绑定设备') from exc
        else:
            for provider in PROVIDERS if prefer_tpm else PROVIDERS[1:]:
                try:
                    self._open(provider, create=True)
                    self._public()
                    atomic_json(path, dict(provider=self.provider_name, key_name=self.key_name,
                                           public_key=self.public_key, device_id=self.device_id,
                                           assurance='unattested-pop'))
                    break
                except Exception:
                    self.close()
            else:
                raise DeviceKeyError('无法创建受 Windows 保护的设备密钥')
        self.storage = 'windows-cng-tpm' if self.provider_name == PROVIDERS[0] else 'windows-cng'
        self.assurance = 'unattested-pop'

    @staticmethod
    def _check(status):
        if status:
            raise DeviceKeyError(f'Windows CNG 操作失败 ({status & 0xffffffff:08x})')

    def _open(self, provider, *, create):
        self._check(self.lib.NCryptOpenStorageProvider(ctypes.byref(self.provider), provider, 0))
        self.provider_name = provider
        status = self.lib.NCryptOpenKey(self.provider, ctypes.byref(self.key), self.key_name, 0, 0)
        if not status:
            return
        if not create:
            self._check(status)
        self._check(self.lib.NCryptCreatePersistedKey(self.provider, ctypes.byref(self.key), 'ECDSA_P256', self.key_name, 0, 0))
        policy = ctypes.c_ulong(0)  # Neither plaintext nor encrypted private export.
        try:
            self._check(self.lib.NCryptSetProperty(self.key, 'Export Policy', ctypes.byref(policy), ctypes.sizeof(policy), 0))
            self._check(self.lib.NCryptFinalizeKey(self.key, 0))
        except Exception:
            self.lib.NCryptDeleteKey(self.key, 0)
            self.key = ctypes.c_void_p()
            raise

    def _public(self):
        policy, length = ctypes.c_ulong(), ctypes.c_ulong()
        self._check(self.lib.NCryptGetProperty(self.key, 'Export Policy', ctypes.byref(policy), ctypes.sizeof(policy), ctypes.byref(length), 0))
        if length.value != ctypes.sizeof(policy) or policy.value != 0:
            raise DeviceKeyError('设备密钥不符合非导出策略')
        size = ctypes.c_ulong()
        self._check(self.lib.NCryptExportKey(self.key, None, 'ECCPUBLICBLOB', None, None, 0, ctypes.byref(size), 0))
        if size.value != 72:
            raise DeviceKeyError('设备公钥格式无效')
        output = ctypes.create_string_buffer(size.value)
        self._check(self.lib.NCryptExportKey(self.key, None, 'ECCPUBLICBLOB', None, output, len(output), ctypes.byref(size), 0))
        magic, width = struct.unpack('<II', output.raw[:8])
        if magic != 0x31534345 or width != 32:
            raise DeviceKeyError('设备公钥不是 P-256')
        public = ec.EllipticCurvePublicNumbers(int.from_bytes(output.raw[8:40], 'big'), int.from_bytes(output.raw[40:72], 'big'), ec.SECP256R1()).public_key()
        der = public.public_bytes(serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)
        self.public_key = base64.b64encode(der).decode('ascii')
        self.device_id = hashlib.sha256(der).hexdigest()

    def sign(self, payload: bytes) -> str:
        with self._lock:
            if not self.key.value:
                raise DeviceKeyError('设备密钥已关闭，请重新连接')
            return self._sign_locked(payload)

    def _sign_locked(self, payload: bytes) -> str:
        if not isinstance(payload, bytes) or not 1 <= len(payload) <= 8192:
            raise DeviceKeyError('设备签名请求无效')
        digest = hashlib.sha256(payload).digest()
        incoming = ctypes.create_string_buffer(digest)
        output = ctypes.create_string_buffer(64)
        length = ctypes.c_ulong()
        self._check(self.lib.NCryptSignHash(self.key, None, incoming, len(digest), output, len(output), ctypes.byref(length), 0))
        if length.value != 64:
            raise DeviceKeyError('设备签名格式无效')
        signature = utils.encode_dss_signature(int.from_bytes(output.raw[:32], 'big'), int.from_bytes(output.raw[32:64], 'big'))
        return base64.b64encode(signature).decode('ascii')

    def close(self):
        with self._lock:
            for name in ('key', 'provider'):
                handle = getattr(self, name, None)
                if handle and handle.value:
                    self.lib.NCryptFreeObject(handle)
                    setattr(self, name, ctypes.c_void_p())

    def delete_for_test(self):
        # Only ever removes the exact key scoped to this instance's user root.
        with self._lock:
            if self.key.value:
                self._check(self.lib.NCryptDeleteKey(self.key, 0))
                self.key = ctypes.c_void_p()
            (self.root / 'device-public-v2.json').unlink(missing_ok=True)
            self.close()

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()
