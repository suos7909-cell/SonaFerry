"""One speaker, up to two readings. Only protected feature tensors go to disk."""
from __future__ import annotations

import ctypes
import json
import os
from pathlib import Path
import tempfile

_MAGIC = b'VoxModFocus\x01'
_MULTI = b'VoxModFocus\x02'
_ONE_MAX = 12 * 1024 * 1024
_MAX = 2 * _ONE_MAX + 4096
SLOTS = ('standard', 'dialect')
_INVALID = '声纹文件无法读取。请重新录入，或删除声纹后关闭「只听我说」。'
FILTER_MODES = ('continuous', 'strict')


class _Blob(ctypes.Structure):
    _fields_ = [('size', ctypes.c_uint32), ('data', ctypes.c_void_p)]


def _protect(payload, *, decrypt=False):
    if os.name != 'nt':
        raise ValueError('本机声纹保护需要 Windows 用户账户。')
    if not isinstance(payload, bytes) or not 0 < len(payload) <= _MAX:
        raise ValueError(_INVALID)
    api = ctypes.WinDLL('crypt32', use_last_error=True)
    call = api.CryptUnprotectData if decrypt else api.CryptProtectData
    call.argtypes = [ctypes.POINTER(_Blob), ctypes.c_void_p, ctypes.POINTER(_Blob),
                     ctypes.c_void_p, ctypes.c_void_p, ctypes.c_uint32, ctypes.POINTER(_Blob)]
    call.restype = ctypes.c_int
    release = ctypes.WinDLL('kernel32').LocalFree
    release.argtypes, release.restype = [ctypes.c_void_p], ctypes.c_void_p
    # UI_FORBIDDEN, current user only. No machine-wide key or plaintext fallback.
    raw = ctypes.create_string_buffer(payload, len(payload))
    src = _Blob(len(payload), ctypes.addressof(raw))
    dst = _Blob()
    try:
        if not call(ctypes.byref(src), None, None, None, None, 1, ctypes.byref(dst)):
            raise ValueError(_INVALID if decrypt else '无法在此 Windows 账户下保护声纹，本次未保存。')
        if not dst.data or not 0 < dst.size <= _MAX:
            raise ValueError(_INVALID)
        return ctypes.string_at(dst.data, dst.size)
    finally:
        ctypes.memset(ctypes.addressof(raw), 0, len(payload))
        if dst.data:
            ctypes.memset(dst.data, 0, dst.size)
            release(dst.data)


class SpeakerProfile:
    """A missing file means not enrolled. A damaged one must not disable filtering."""
    def __init__(self, directory: Path):
        self.path = Path(directory) / 'speaker-focus.bin'
        self.mode_path = self.path.with_name('speaker-focus-mode.json')

    def mode(self):
        # This preference never requires opening or rewriting the biometric data.
        try:
            if self.mode_path.stat().st_size <= 1024:
                obj = json.loads(self.mode_path.read_text(encoding='utf-8'))
                if isinstance(obj, dict) and obj.get('mode') in FILTER_MODES:
                    return obj['mode']
        except FileNotFoundError:
            return 'continuous'
        except (ValueError, OSError):
            pass
        return 'strict'

    def set_mode(self, mode):
        from .domain import atomic_json
        if mode not in FILTER_MODES:
            raise ValueError('请选择连贯优先或严格过滤。')
        atomic_json(self.mode_path, {'mode': mode})

    def present(self):
        try:
            self.path.stat()
            return True
        except FileNotFoundError:
            return False

    @staticmethod
    def _header(stream):
        magic = stream.read(len(_MAGIC))
        if magic not in (_MAGIC, _MULTI):
            raise ValueError(_INVALID)
        flag = stream.read(1)
        if flag not in (b'1', b'0'):
            raise ValueError(_INVALID)
        mask = stream.read(1) if magic == _MULTI else b'1'
        if mask not in ((b'2', b'3') if magic == _MULTI else (b'1',)):
            raise ValueError(_INVALID)
        return flag == b'1', tuple(s for i, s in enumerate(SLOTS) if int(mask) & (1 << i))

    def slots(self):
        try:
            with self.path.open('rb') as stream:
                return self._header(stream)[1]
        except FileNotFoundError:
            return ()

    def enabled(self):
        try:
            with self.path.open('rb') as stream:
                return self._header(stream)[0]
        except FileNotFoundError:
            return False

    def _read(self, *, active):
        try:
            with self.path.open('rb') as stream:
                enabled, slots = self._header(stream)
                if not enabled and active:
                    raise ValueError('请先开启「只听我说」。')
                data = stream.read(_MAX + 1)
        except FileNotFoundError:
            raise ValueError('请先录入本人的声纹。') from None
        payload = _protect(data, decrypt=True)
        if slots == ('standard',):
            if len(payload) > _ONE_MAX or payload.startswith(_MULTI):
                raise ValueError(_INVALID)
            return {'standard': payload}
        if not payload.startswith(_MULTI):
            raise ValueError(_INVALID)
        offset = len(_MULTI)
        length = int.from_bytes(payload[offset:offset+4], 'little')
        body = payload[offset+4:]
        if not 0 <= length <= _ONE_MAX or not 0 < len(body)-length <= _ONE_MAX:
            raise ValueError(_INVALID)
        if bool(length) != ('standard' in slots):
            raise ValueError(_INVALID)
        records = {'standard': body[:length]} if length else {}
        records['dialect'] = body[length:]
        return records

    def samples(self):
        return self._read(active=True)

    def read_active(self):
        return next(iter(self.samples().values()))

    def _write(self, records, enabled):
        if (not records or set(records) - set(SLOTS)
                or any(not isinstance(v, bytes) or not 0 < len(v) <= _ONE_MAX for v in records.values())):
            raise ValueError(_INVALID)
        flag = b'1' if enabled else b'0'
        payload = records.get('standard', b'')
        header = _MAGIC + flag
        if 'dialect' in records:
            # One protected unit and one atomic replace, even when re-recording
            # just one reading. Keep the original layout for standard-only files.
            header = _MULTI + flag + (b'3' if payload else b'2')
            payload = _MULTI + len(payload).to_bytes(4, 'little') + payload + records['dialect']
        encrypted = _protect(payload)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, name = tempfile.mkstemp(prefix='.focus-', dir=self.path.parent)
        try:
            with os.fdopen(fd, 'wb') as stream:
                stream.write(header)
                stream.write(encrypted)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(name, self.path)
        finally:
            Path(name).unlink(missing_ok=True)

    def store(self, payload):
        self._write({'standard': payload}, True)

    def replace_sample(self, slot, payload):
        if slot not in SLOTS:
            raise ValueError('请选择普通话或方言。')
        # A failed recording must never erase its sibling. If there is no
        # sibling, a damaged recording should still be possible to replace.
        siblings = set(self.slots()) - {slot}
        records = self._read(active=False) if siblings else {}
        records[slot] = payload
        self._write(records, True)

    def remove_sample(self, slot):
        slots = self.slots()
        if slot not in slots:
            raise ValueError('这份声音尚未录入。')
        if len(slots) == 1:
            self.delete()
            return
        records = self._read(active=False)
        del records[slot]
        self._write(records, self.enabled())

    def enable(self, enabled):
        if type(enabled) is not bool:
            raise ValueError('声纹开关状态无效。')
        self._write(self._read(active=False), enabled)

    def delete(self):
        self.path.unlink(missing_ok=True)
