"""Owned display-name changes for the exact signed compatibility driver.

Only PKEY_Device_FriendlyName on verified audio endpoints is written. Driver
identity, adapter description, security, defaults and endpoint state stay intact.
OpenPropertyStore write access may require administrator rights; failures are
reported and never trigger ACL changes or automatic elevation.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import threading

from .domain import atomic_json, user_root
from .driver_descriptors import DUBBING_AI_AUDIO as DESCRIPTOR

_LOCK = threading.Lock()
_SCHEMA = 'voxmod-dubbing-endpoint-alias-v1'
_NAMES = {1: '声域虚拟麦', 0: '声域虚拟声卡'}


class WindowsEndpointNames:
    """Use documented Core Audio property-store APIs, without registry writes."""

    def __init__(self):
        import comtypes
        from pycaw.pycaw import AudioUtilities
        from pycaw.api.mmdeviceapi.depend.structures import PROPERTYKEY
        comtypes.CoInitialize()
        self._comtypes = comtypes
        try:
            self.enumerator = AudioUtilities.GetDeviceEnumerator()
            self.key = PROPERTYKEY(comtypes.GUID('{a45c254e-df1c-4efd-8020-67d146a850e0}'), 14)
        except Exception:
            comtypes.CoUninitialize()
            raise

    def read(self, endpoint_id):
        store = self.enumerator.GetDevice(endpoint_id).OpenPropertyStore(0)
        value = store.GetValue(self.key)
        try:
            if value.vt != 31:
                raise ValueError('端点显示名不是字符串，未修改。')
            return value.GetValue()
        finally:
            value.clear()

    def write(self, endpoint_id, name):
        from ctypes import cast, create_unicode_buffer
        from ctypes.wintypes import LPWSTR
        from pycaw.api.mmdeviceapi.depend.structures import PROPVARIANT
        # Microsoft: non-administrative OpenPropertyStore is read-only.
        # https://learn.microsoft.com/windows/win32/api/mmdeviceapi/nf-mmdeviceapi-immdevice-openpropertystore
        store = self.enumerator.GetDevice(endpoint_id).OpenPropertyStore(2)
        buffer = create_unicode_buffer(name)
        value = PROPVARIANT()
        value.vt = 31
        value.union.pwszVal = cast(buffer, LPWSTR)
        store.SetValue(self.key, value)
        store.Commit()
        # buffer is Python-owned: do not PropVariantClear this input variant.

    def close(self):
        self.enumerator = None
        self._comtypes.CoUninitialize()


def _context(audio, verify_identity):
    from .driver_install import _endpoint_identifier, _matching_row
    from .compat_audio_descriptor import classify_metadata, driver_node
    identity = verify_identity()
    if (identity.get('verified') is not True or identity.get('descriptor_id') != DESCRIPTOR.descriptor_id
            or identity.get('package_verified') is not True or identity.get('package_hash') != DESCRIPTOR.package_hash
            or identity.get('version') != DESCRIPTOR.version
            or identity.get('catalog_trust', {}).get('verified') is not True):
        raise ValueError('兼容驱动的签名包身份未验证，未修改显示名。')
    rows = audio.endpoints(state_mask=0xF)
    ids = [row.get('id') or row.get('endpoint_id') for row in rows]
    if len(ids) != len(set(ids)):
        raise ValueError('Windows 端点身份重复，未修改显示名。')
    targets = {}
    for row in rows:
        node = driver_node(row)
        if row.get('family') != 'dubbingaiaudio' and node is None:
            continue
        flow = row.get('flow', row.get('endpoint_flow'))
        if type(flow) is not int or flow not in _NAMES:
            raise ValueError('兼容声卡端点方向不明，未修改显示名。')
        metadata = classify_metadata(row)
        if node is None or not metadata or metadata.get('route_status') != 'verified':
            raise ValueError('兼容声卡的驱动与 KS 端点身份未核验，未修改显示名。')
        instance = node.get('instance_id') or node.get('pnp_instance_id')
        if not isinstance(instance, str) or instance.casefold() != identity['instance_id'].casefold():
            raise ValueError('端点不属于已验证的兼容驱动实例，未修改显示名。')
        _matching_row(dict(node, instance_id=instance))
        identifier = _endpoint_identifier(row)
        if row.get('endpoint_flow', flow) != flow:
            raise ValueError('端点方向冲突，未修改显示名。')
        targets[identifier] = dict(flow=flow, name=_NAMES[flow])
    if not targets:
        raise ValueError('未找到已核验的兼容声卡音频端点，显示名可稍后重试。')
    return identity, targets


def _journal(path):
    if not path.exists():
        return dict(schema=_SCHEMA, descriptor_id=DESCRIPTOR.descriptor_id, endpoints={})
    value = json.loads(path.read_text(encoding='utf-8'))
    if (not isinstance(value, dict) or value.get('schema') != _SCHEMA
            or value.get('descriptor_id') != DESCRIPTOR.descriptor_id or not isinstance(value.get('endpoints'), dict)):
        raise ValueError('显示名备份无效，未修改端点。')
    for identifier, entry in value['endpoints'].items():
        if (not isinstance(identifier, str) or not isinstance(entry, dict)
                or not isinstance(entry.get('original'), str) or not isinstance(entry.get('instance_id'), str)
                or type(entry.get('flow')) is not int or entry['flow'] not in _NAMES
                or entry.get('alias') != _NAMES[entry['flow']]):
            raise ValueError('显示名备份条目无效，未修改端点。')
    return value


def _change(*, restore=False, root=None, audio=None, backend=None, verify_identity=None):
    if not _LOCK.acquire(blocking=False):
        return dict(status='blocked', renamed=[], unchanged=[], failures=[], message='显示名操作正在进行，请稍后重试。')
    owned_backend = None
    lock_file = None
    renamed, unchanged, failures = [], [], []
    try:
        from .driver_install import verify_installed_driver_identity
        from .routing import WindowsAudio
        path = Path(root or user_root()) / 'compat-endpoint-names.json'
        path.parent.mkdir(parents=True, exist_ok=True)
        lock_file = path.with_suffix('.lock').open('a+b')
        if lock_file.seek(0, 2) == 0:
            lock_file.write(b'0')
            lock_file.flush()
        lock_file.seek(0)
        if os.name == 'nt':
            import msvcrt
            msvcrt.locking(lock_file.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        journal = _journal(path)
        if restore and not journal['endpoints']:
            return dict(status='ready', renamed=[], unchanged=[], failures=[], message='没有需要恢复的兼容声卡显示名。')
        audio = audio or WindowsAudio()
        verify_identity = verify_identity or verify_installed_driver_identity
        identity, targets = _context(audio, verify_identity)
        if restore:
            for identifier, entry in journal['endpoints'].items():
                if identifier not in targets and entry.get('phase') != 'restored':
                    failures.append(dict(endpoint_id=identifier, message='备份端点当前不可用，尚未恢复；请连接原设备后重试。'))
        if backend is None:
            owned_backend = backend = WindowsEndpointNames()
        for identifier, target in targets.items():
            entry = journal['endpoints'].get(identifier)
            if restore and entry is None:
                continue
            if entry and (entry['instance_id'].casefold() != identity['instance_id'].casefold() or entry['flow'] != target['flow']):
                raise ValueError('备份端点的驱动实例已变化，未修改显示名。')
            current = backend.read(identifier)
            if not isinstance(current, str) or len(current) > 4096:
                raise ValueError('端点显示名无效，未修改。')
            desired = entry['original'] if restore else target['name']
            if restore and current not in (entry['alias'], entry['original']):
                failures.append(dict(endpoint_id=identifier, message='显示名已被其他程序或用户更改，保留当前名称。'))
                continue
            if current == desired:
                unchanged.append(identifier)
                continue
            if entry is None:
                entry = dict(original=current, alias=desired, flow=target['flow'], instance_id=identity['instance_id'])
                journal['endpoints'][identifier] = entry
            # Save the original before any write and retain it across retries.
            entry['phase'] = 'restore_pending' if restore else 'pending'
            atomic_json(path, journal)
            try:
                # Revalidate the driver instance and KS endpoint immediately.
                fresh_identity, fresh_targets = _context(audio, verify_identity)
                if fresh_identity['instance_id'] != identity['instance_id'] or fresh_targets.get(identifier) != target:
                    raise ValueError('端点身份已变化，已停止显示名写入。')
                backend.write(identifier, desired)
                if backend.read(identifier) != desired:
                    raise ValueError('Windows 未确认新显示名，原名备份已保留。')
                entry['phase'] = 'restored' if restore else 'applied'
                renamed.append(identifier)
                atomic_json(path, journal)
            except Exception as exc:
                failures.append(dict(endpoint_id=identifier, message=str(exc)))
        status = 'blocked' if failures else 'ready'
        message = ('显示名未全部更新，原名备份已保留，可重试。Windows 属性写入可能需要管理员权限；未修改安全设置。'
                   if failures else '兼容声卡音频端点显示名已核对。底层驱动及音频适配器描述保持原名。')
        if restore and not failures:
            message = '本软件修改的兼容声卡端点显示名已恢复。'
        return dict(status=status, renamed=renamed, unchanged=unchanged, failures=failures, message=message)
    except Exception as exc:
        return dict(status='blocked', renamed=renamed, unchanged=unchanged, failures=failures, message=str(exc))
    finally:
        try:
            if owned_backend is not None:
                owned_backend.close()
        finally:
            if lock_file is not None:
                lock_file.close()
            _LOCK.release()


def apply_dubbing_endpoint_aliases(**kwargs):
    return _change(**kwargs)


def restore_dubbing_endpoint_aliases(**kwargs):
    return _change(restore=True, **kwargs)
