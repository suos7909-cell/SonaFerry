"""Explicit physical-device scenes with durable, per-role Windows recovery."""
from __future__ import annotations

from contextlib import contextmanager
import copy
import ctypes
import json
import os
from pathlib import Path
import threading

from .domain import atomic_json, user_root
from .routing import WindowsAudio

ROLES = tuple(f'{flow}:{role}' for flow in (0, 1) for role in range(3))
SCENES = ('game', 'daily')
APP_FIELDS = {'input_key', 'output_key', 'monitor_key', 'hostapi', 'preview_output_id',
              'preview_output_present', 'audio_sink', 'route_mode'}
_locks = {}
_locks_guard = threading.Lock()


def _identifier(value):
    return (isinstance(value, str) and 0 < len(value) <= 4096
            and not any(ord(char) < 32 for char in value))


def _defaults(value, *, allow_none=False):
    if (not isinstance(value, dict) or set(value) != set(ROLES)
            or any(not _identifier(item) and not (allow_none and item is None) for item in value.values())):
        raise ValueError('无法完整读取六个默认音频角色，尚未更改电脑设置。')
    return dict(value)


def _app_snapshot(value):
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ValueError('软件音频偏好快照无效。')
    selected = {key: value[key] for key in APP_FIELDS if key in value}
    for key, item in selected.items():
        if key == 'preview_output_present':
            valid = type(item) is bool
        elif key == 'audio_sink':
            valid = item is None or isinstance(item, dict)
        else:
            valid = item is None or isinstance(item, str)
        if not valid:
            raise ValueError('软件音频偏好快照无效：' + key)
    return json.loads(json.dumps(selected, allow_nan=False))


class AudioSceneController:
    def __init__(self, root=None, *, audio=None):
        self.root = Path(root or user_root())
        self.audio = WindowsAudio() if audio is None else audio
        self.path = self.root / 'audio-scenes.json'
        self.backup_path = self.root / 'audio-scene-backup.json'

    @contextmanager
    def _session(self):
        # Each async presenter operation owns its own COM initialization; no
        # COM interface or apartment is carried between the GUI and worker.
        initialized, ole = None, None
        if os.name == 'nt' and isinstance(self.audio, WindowsAudio):
            ole = ctypes.WinDLL('ole32')
            ole.CoInitializeEx.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
            ole.CoInitializeEx.restype = ctypes.c_long
            ole.CoUninitialize.argtypes = []
            initialized = ole.CoInitializeEx(None, 0)
            if initialized < 0 and initialized != -2147417850:
                raise OSError('无法初始化 Windows 音频配置。')
        try:
            yield
        finally:
            if initialized is not None and initialized >= 0:
                ole.CoUninitialize()

    @contextmanager
    def _locked(self):
        self.root.mkdir(parents=True, exist_ok=True)
        key = os.path.normcase(str(self.root.resolve()))
        with _locks_guard:
            lock = _locks.setdefault(key, threading.Lock())
        if not lock.acquire(blocking=False):
            raise ValueError('另一个音频场景操作正在进行，请稍后重试。')
        stream = None
        acquired = False
        try:
            stream = (self.root / 'audio-scenes.lock').open('a+b')
            if stream.seek(0, 2) == 0:
                stream.write(b'0'); stream.flush()
            stream.seek(0)
            try:
                if os.name == 'nt':
                    import msvcrt
                    msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                acquired = True
            except OSError:
                raise ValueError('另一个程序正在修改音频场景，请稍后重试。') from None
            with self._session():
                yield
        finally:
            if stream is not None:
                if acquired:
                    stream.seek(0)
                    if os.name == 'nt':
                        import msvcrt
                        msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
                    else:
                        import fcntl
                        fcntl.flock(stream.fileno(), fcntl.LOCK_UN)
                stream.close()
            lock.release()

    @staticmethod
    def _endpoint(rows, endpoint, flow, *, physical=False):
        matches = [row for row in rows if row.get('id', row.get('endpoint_id')) == endpoint]
        if (not _identifier(endpoint) or len(matches) != 1 or matches[0].get('flow') != flow
                or type(matches[0].get('state')) is not int or matches[0]['state'] != 1
                or physical and matches[0].get('classification') != 'physical'):
            raise ValueError('所选' + ('麦克风' if flow else '耳机 / 扬声器') + '已断开或身份未确认，请重新选择；不会按名称替换。')
        row = matches[0]
        if row.get('endpoint_id', endpoint) != endpoint:
            raise ValueError('音频端点标识冲突，请重新检测。')
        return row

    def inventory(self):
        with self._session():
            raw = self.audio.endpoints()
            defaults = _defaults(self.audio.defaults(), allow_none=True)
        if not isinstance(raw, list) or not all(isinstance(row, dict) for row in raw):
            raise ValueError('无法读取 Windows 音频端点。')
        rows = []
        for row in raw:
            endpoint = row.get('id', row.get('endpoint_id'))
            if not _identifier(endpoint) or row.get('endpoint_id', endpoint) != endpoint:
                raise ValueError('Windows 音频端点标识无效。')
            rows.append(dict(id=endpoint, endpoint_id=endpoint,
                             name=str(row.get('name') or row.get('display') or ''),
                             flow=row.get('flow'), state=row.get('state', row.get('endpoint_state')),
                             classification=row.get('classification', 'unknown')))
        return dict(endpoints=rows, defaults=defaults)

    @staticmethod
    def _read(path):
        if path.stat().st_size > 1024 * 1024:
            raise ValueError('音频场景记录过大，已保留原文件。')
        return json.loads(path.read_text(encoding='utf-8'))

    def _profiles(self):
        if not self.path.exists():
            return {}
        try:
            data = self._read(self.path)
            if not isinstance(data, dict) or data.get('schema') != 1 or not isinstance(data.get('scenes'), dict):
                raise ValueError()
            profiles = data['scenes']
            for key, value in profiles.items():
                if (key not in SCENES or not isinstance(value, dict)
                        or not all(_identifier(value.get(field)) for field in ('input_endpoint_id', 'playback_endpoint_id'))):
                    raise ValueError()
            return copy.deepcopy(profiles)
        except (OSError, ValueError, TypeError):
            raise ValueError('无法确认已保存的音频场景，原文件已保留。') from None

    def _journal(self):
        try:
            data = self._read(self.backup_path)
            if (not isinstance(data, dict) or data.get('schema') != 1
                    or data.get('phase') not in ('prepared', 'applied', 'rollback_failed')
                    or 'scene_id' not in data
                    or data.get('scene_id') not in (*SCENES, None)):
                raise ValueError()
            _defaults(data['original'])
            _defaults(data['applied'], allow_none=True)
            preserved = data.get('preserved_defaults', {})
            if (not isinstance(preserved, dict) or any(key not in ROLES or
                    not (_identifier(value) or value is None) for key, value in preserved.items())):
                raise ValueError()
            data['app_settings'] = _app_snapshot(data.get('app_settings'))
            operation = data.get('operation')
            if operation is not None:
                if not isinstance(operation, dict):
                    raise ValueError()
                _defaults(operation['before'], allow_none=True)
                _defaults(operation['target'], allow_none=True)
                if (not isinstance(operation['roles'], list)
                        or any(role not in ROLES for role in operation['roles'])):
                    raise ValueError()
                owned = operation.get('owned_values', {})
                if (not isinstance(owned, dict) or any(key not in ROLES or not isinstance(values, list)
                        or not all(_identifier(value) for value in values) for key, values in owned.items())):
                    raise ValueError()
            elif data['phase'] != 'applied':
                raise ValueError()
            return data
        except (OSError, ValueError, KeyError, TypeError):
            raise ValueError('音频恢复记录无法确认，已保留记录，不会覆盖原设置。') from None

    def _legacy(self):
        path = self.root / 'audio-route-backup.json'
        if not path.exists():
            return dict(legacy_restore_available=False, legacy_blocking=False, legacy_message='')
        try:
            data = self._read(path)
            blocking = not isinstance(data, dict) or data.get('defaults_changed', True) is not False
        except (OSError, ValueError, TypeError):
            blocking = True
        return dict(legacy_restore_available=True, legacy_blocking=blocking,
                    legacy_message='请先通过音频快速设置恢复旧线路，再保存新的使用前声音快照。' if blocking else '')

    def _scene(self, scene_id, profile, inventory):
        value = dict(id=scene_id, saved=profile is not None, input_endpoint_id='', playback_endpoint_id='',
                     input_name='', playback_name='', available=False, reason='尚未保存此场景。')
        if profile is None:
            return value
        value.update({key: profile.get(key, '') for key in (
            'input_endpoint_id', 'playback_endpoint_id', 'input_name', 'playback_name')})
        try:
            for field, flow, name in (('input_endpoint_id', 1, 'input_name'), ('playback_endpoint_id', 0, 'playback_name')):
                row = self._endpoint(inventory['endpoints'], value[field], flow, physical=True)
                value[name] = row.get('name', '')
            value.update(available=True, reason='')
        except ValueError as error:
            value['reason'] = str(error)
        return value

    def summary(self, inventory=None):
        inventory = self.inventory() if inventory is None else inventory
        profiles = self._profiles()
        error, active = '', None
        if self.backup_path.exists():
            try:
                journal = self._journal()
                active = journal['scene_id'] if journal['phase'] == 'applied' else None
                if journal['phase'] != 'applied':
                    error = '上次场景操作尚未完成，请恢复使用前的声音设置。'
            except ValueError as failure:
                error = str(failure)
        return dict(scenes={key: self._scene(key, profiles.get(key), inventory) for key in SCENES},
                    restore_available=self.backup_path.exists(), active_scene=active,
                    defaults=dict(inventory['defaults']), endpoints=copy.deepcopy(inventory['endpoints']),
                    recovery_error=error, **self._legacy())

    def save_scene(self, scene_id, input_endpoint_id, playback_endpoint_id):
        if scene_id not in SCENES:
            raise ValueError('音频场景无效。')
        with self._locked():
            inventory = self.inventory()
            mic = self._endpoint(inventory['endpoints'], input_endpoint_id, 1, physical=True)
            playback = self._endpoint(inventory['endpoints'], playback_endpoint_id, 0, physical=True)
            profiles = self._profiles()
            profiles[scene_id] = dict(input_endpoint_id=input_endpoint_id, playback_endpoint_id=playback_endpoint_id,
                                      input_name=mic.get('name', ''), playback_name=playback.get('name', ''))
            atomic_json(self.path, dict(schema=1, scenes=profiles))
            return self._scene(scene_id, profiles[scene_id], inventory)

    @staticmethod
    def _callbacks(apply_app, rollback_app):
        if (apply_app is None) != (rollback_app is None) or (apply_app is not None
                and (not callable(apply_app) or not callable(rollback_app))):
            raise ValueError('软件偏好变更必须同时提供保存与补偿操作。')

    def _transaction(self, journal, before, target, roles, *, payload, apply_app, rollback_app, commit):
        previous = self.backup_path.read_bytes() if self.backup_path.exists() else None
        prepared = copy.deepcopy(journal)
        operation = dict(before=before, target=target, roles=list(roles), owned_values={})
        prepared.update(phase='prepared', operation=operation)
        atomic_json(self.backup_path, prepared)  # no Windows or app changes before this succeeds
        expected = dict(before)
        external, owned = {}, {key: set() for key in ROLES}
        app_started, attempted = False, False

        def read():
            return _defaults(self.audio.defaults(), allow_none=True)

        def protect(current):
            changed = {key: current[key] for key in ROLES if current[key] != expected[key]}
            external.update(changed)
            if changed:
                prepared.setdefault('preserved_defaults', {}).update(changed)
            return changed

        def converge(desired, *, compensating=False):
            nonlocal expected, attempted
            # Console and Multimedia may move together in either direction.
            # Re-read the entire group after every call, then repair affected
            # roles in normal order. Split targets can be unreachable; bound
            # retries and keep the journal rather than claiming success.
            for _ in range(3):
                for key in ROLES:
                    current = read()
                    changed = protect(current)
                    expected = current
                    if changed:
                        if not compensating:
                            raise ValueError('Windows 默认设备已在操作期间变化，请重新检测。')
                        desired.update(changed)
                    if current[key] == desired[key]:
                        continue
                    flow, role = map(int, key.split(':'))
                    endpoint = desired[key]
                    self._endpoint(self.audio.endpoints(), endpoint, flow)
                    # Persist intent before the API call, including roles that
                    # the same-flow Windows policy may couple to that endpoint.
                    # Readback of an unrelated third endpoint never grants
                    # ownership and must not be overwritten during compensation.
                    for affected in ROLES:
                        if int(affected[0]) == flow:
                            owned[affected].add(endpoint)
                            operation['owned_values'][affected] = sorted(owned[affected])
                    atomic_json(self.backup_path, prepared)
                    attempted = True
                    failure = None
                    try:
                        self.audio.set_default(endpoint, role)
                    except Exception as error:
                        failure = error
                    finally:
                        after = read()
                        unexpected = {affected: after[affected] for affected in ROLES
                                      if after[affected] != current[affected] and after[affected] != endpoint}
                        external.update(unexpected)
                        if unexpected:
                            prepared.setdefault('preserved_defaults', {}).update(unexpected)
                        expected = after
                    if failure is not None:
                        raise failure
                    if unexpected:
                        if not compensating:
                            raise ValueError('操作期间出现其他默认设备选择，已保留该选择。')
                        desired.update(unexpected)
                    if after[key] != endpoint and key not in unexpected:
                        raise ValueError('Windows 尚未读回所选默认设备：' + key)
                current = read()
                changed = protect(current)
                expected = current
                if changed:
                    if not compensating:
                        raise ValueError('Windows 默认设备在确认期间再次变化。')
                    desired.update(changed)
                if current == desired:
                    return
            raise ValueError('Windows 默认音频角色会联动，无法精确读回全部角色；恢复记录已保留。')

        try:
            converge(dict(target))
            if apply_app is not None:
                app_started = True
                apply_app(copy.deepcopy(payload))
            commit()
        except Exception as failure:
            errors = []
            if app_started:
                try:
                    rollback_app()
                except Exception as error:
                    errors.append('软件偏好补偿失败：' + str(error))
            try:
                current = read()
                protect(current)
                expected = current
                desired = {**before, **external}
                # Never acquire ownership merely by observing a third value.
                for key in ROLES:
                    if current[key] != before[key] and current[key] not in owned[key]:
                        external[key] = current[key]
                        desired[key] = current[key]
                        prepared.setdefault('preserved_defaults', {})[key] = current[key]
                converge(desired, compensating=True)
            except Exception as error:
                errors.append(str(error))
            if attempted and external:
                errors.append('已保留操作期间的外部默认设备选择：' + ', '.join(sorted(external)))
            if not errors:
                try:
                    if previous is None:
                        self.backup_path.unlink(missing_ok=True)
                    else:
                        atomic_json(self.backup_path, json.loads(previous))
                except Exception as error:
                    errors.append('恢复记录提交失败：' + str(error))
            if errors:
                prepared.update(phase='rollback_failed', recovery_errors=errors)
                try:
                    atomic_json(self.backup_path, prepared)
                except OSError:
                    pass  # the already-durable prepared journal remains recoverable
                raise RuntimeError(str(failure) + '；恢复尚未完成，记录已保留：' + '; '.join(errors)) from failure
            raise

    def apply_scene(self, scene_id, app_settings=None, *, apply_app=None, rollback_app=None):
        self._callbacks(apply_app, rollback_app)
        with self._locked():
            if self._legacy()['legacy_blocking']:
                raise ValueError(self._legacy()['legacy_message'])
            inventory = self.inventory()
            profiles = self._profiles()
            if scene_id not in SCENES or scene_id not in profiles:
                raise ValueError('请先保存此音频场景。')
            scene = self._scene(scene_id, profiles[scene_id], inventory)
            if not scene['available']:
                raise ValueError(scene['reason'])
            before = _defaults(inventory['defaults'])
            for key, endpoint in before.items():
                self._endpoint(inventory['endpoints'], endpoint, int(key[0]))
            if self.backup_path.exists():
                journal = self._journal()
                if journal['phase'] != 'applied':
                    raise ValueError('上次场景操作尚未恢复，原快照已保留，请先恢复使用前设置。')
            else:
                journal = dict(schema=1, phase='applied', scene_id=None, original=before,
                               applied=before, app_settings=_app_snapshot(app_settings))
            target = {key: scene['playback_endpoint_id'] if key[0] == '0' else scene['input_endpoint_id'] for key in ROLES}
            committed = {**journal, 'phase': 'applied', 'scene_id': scene_id, 'applied': target}
            committed.pop('operation', None)
            self._transaction(journal, before, target, ROLES, payload=scene, apply_app=apply_app,
                              rollback_app=rollback_app, commit=lambda: atomic_json(self.backup_path, committed))
            return dict(scene_id=scene_id, app_settings=copy.deepcopy(journal['app_settings']),
                        changed_roles=[key for key in ROLES if before[key] != target[key]], defaults=self.audio.defaults())

    def restore(self, *, apply_app=None, rollback_app=None):
        self._callbacks(apply_app, rollback_app)
        with self._locked():
            if not self.backup_path.exists():
                raise ValueError('没有需要恢复的音频场景。')
            journal = self._journal()
            inventory = self.inventory()
            before = inventory['defaults']
            target = dict(before)
            eligible, preserved, pending = [], [], []
            protected = journal.setdefault('preserved_defaults', {})
            for key in ROLES:
                current = before[key]
                original = protected.get(key, journal['original'][key])
                if key in protected:
                    preserved.append(key)
                if current == original:
                    continue
                owned = {journal['applied'][key]}
                operation = journal.get('operation')
                if operation:
                    if key in operation['roles']:
                        owned.add(operation['target'][key])
                    owned.update(operation.get('owned_values', {}).get(key, []))
                if current not in owned:
                    protected[key] = current
                    if key not in preserved:
                        preserved.append(key)
                    continue
                try:
                    self._endpoint(inventory['endpoints'], original, int(key[0]))
                except ValueError as error:
                    pending.append(dict(role=key, reason=str(error)))
                    continue
                target[key] = original
                eligible.append(key)
            def commit():
                if pending:
                    owned = dict(journal['applied'])
                    # An interrupted second apply can leave its NEW target in
                    # a pending role. Retain that exact ownership after removing
                    # the operation, so reconnecting the original stays retryable.
                    owned.update({item['role']: before[item['role']] for item in pending})
                    remaining = {**journal, 'phase': 'applied', 'scene_id': None, 'applied': owned}
                    remaining.pop('operation', None)
                    atomic_json(self.backup_path, remaining)
                else:
                    self.backup_path.unlink()
            self._transaction(journal, before, target, eligible, payload=journal['app_settings'],
                              apply_app=apply_app, rollback_app=rollback_app, commit=commit)
            return dict(app_settings=copy.deepcopy(journal['app_settings']), restored=[key for key in eligible if key not in preserved],
                        preserved=preserved, pending=pending, complete=not pending,
                        defaults=self.audio.defaults())
