"""Read-only identity checks and an explicit, fixed-package elevation boundary.

The GUI stays unelevated. No path, executable, INF, hardware ID, format, shell
command, removal operation or reboot operation is accepted from the helper CLI.
An explicit install/repair may enable the one freshly verified disabled ROOT
instance. Read-only status checks and ordinary application startup never enable.
"""
import argparse
import hashlib
import json
from pathlib import Path
import re
import stat
import sys

from .driver_descriptors import DUBBING_AI_AUDIO as DESCRIPTOR


class DriverInstallError(RuntimeError):
    def __init__(self, reason, message, *, winerror=None):
        self.reason, self.winerror = reason, winerror
        super().__init__(message)


def _backend():
    from ._driver_windows import WindowsDriverBackend
    return WindowsDriverBackend()


def _result(status, message, **fields):
    return dict(status=status, message=message, descriptor_id=DESCRIPTOR.descriptor_id,
                driver_version=DESCRIPTOR.version, package_hash=DESCRIPTOR.package_hash,
                verified=(status == 'ready'), reboot_required=(status == 'reboot_required'), **fields)


def _error_result(error):
    return _result('blocked', str(error), reason=getattr(error, 'reason', 'windows_api_error'),
                   winerror=getattr(error, 'winerror', None), operation=getattr(error, 'operation', None),
                   **_cause_details(error))


def _cause_details(error):
    native = getattr(error, 'hresult', None)
    if not isinstance(native, int):
        candidate = error.args[0] if getattr(error, 'args', ()) else None
        native = candidate if isinstance(candidate, int) and (candidate < 0 or candidate >= 0x80000000) else None
    return dict(cause_type=type(error).__name__, cause_message=' '.join(str(error).split())[:512],
                cause_hresult=f'0x{native & 0xffffffff:08x}' if native is not None else None,
                cause_winerror=getattr(error, 'winerror', None), cause_reason=getattr(error, 'reason', None))


def _ordinary(path):
    path = Path(path).absolute()
    for item in (path, *path.parents):
        info = item.lstat()
        if item.is_symlink() or getattr(info, 'st_file_attributes', 0) & 0x400:
            raise DriverInstallError('linked_package', '驱动组件路径包含链接，已停止。')
    return path


def verify_package_bytes(package_root, *, exact_file_set=True):
    """Validate the frozen triad; byte identity is separate from catalog trust."""
    root = _ordinary(package_root)
    if not root.is_dir():
        raise DriverInstallError('package_missing', '缺少独立声卡驱动组件。')
    expected = {item.name.casefold() for item in DESCRIPTOR.files}
    if exact_file_set:
        entries = list(root.iterdir())
        if len(entries) != len(DESCRIPTOR.files) or {p.name.casefold() for p in entries} != expected:
            raise DriverInstallError('package_file_set', '驱动组件文件集合与发布包不符。')
    rows = []
    for item in DESCRIPTOR.files:
        path = _ordinary(root / item.name)
        if not stat.S_ISREG(path.stat().st_mode) or path.stat().st_size != item.size:
            raise DriverInstallError('package_size', '驱动组件大小与发布包不符。')
        with path.open('rb') as stream:
            data = stream.read(item.size + 1)
        if len(data) != item.size or hashlib.sha256(data).hexdigest() != item.sha256:
            raise DriverInstallError('package_hash', '驱动组件校验失败，请重新安装客户端。')
        rows.append(dict(path=item.name, size=item.size, sha256=item.sha256))
    if DESCRIPTOR.calculated_package_hash() != DESCRIPTOR.package_hash:
        raise DriverInstallError('descriptor_hash', '驱动描述信息无效。')
    return dict(verified=True, package_hash=DESCRIPTOR.package_hash, files=rows)


def bundled_package_root():
    packaged = bool(getattr(sys, 'frozen', False) or '__compiled__' in globals())
    base = Path(sys.executable).absolute().parent if packaged else Path(__file__).resolve().parents[2] / 'data'
    return base / 'drivers' / DESCRIPTOR.descriptor_id


def _validate_instance(instance):
    if not isinstance(instance, str) or not re.fullmatch(r'ROOT\\[A-Za-z0-9_&.\-]+\\[A-Za-z0-9_&.\-]+', instance, re.I):
        raise DriverInstallError('invalid_instance', '只能选择本机独立声卡的完整 ROOT 实例。')
    return instance


def _matching_row(row, *, require_bound=True):
    _validate_instance(row.get('instance_id'))
    hardware = row.get('hardware_ids')
    if (not isinstance(hardware, (list, tuple))
            or DESCRIPTOR.hardware_id.casefold() not in [v.casefold() for v in hardware if isinstance(v, str)]
            or str(row.get('class_guid', '')).casefold() != DESCRIPTOR.class_guid.casefold()):
        raise DriverInstallError('device_identity', '设备硬件身份与固定驱动不符。')
    service, version = row.get('service'), row.get('driver_version')
    if require_bound:
        if str(service or '').casefold() != DESCRIPTOR.service.casefold() or version != DESCRIPTOR.version:
            raise DriverInstallError('different_driver', '此实例未绑定已验证版本的独立声卡驱动。')
    elif (service not in (None, '') and str(service).casefold() != DESCRIPTOR.service.casefold()
          or version not in (None, '', DESCRIPTOR.version)):
        raise DriverInstallError('different_driver', '已有实例使用其他驱动版本，未自动覆盖。')


def _catalog_verified(backend, root):
    result = backend.catalog_members(root)
    if (not isinstance(result, dict) or result.get('verified') is not True
            or {r.get('file') for r in result.get('members', []) if r.get('verified') is True}
            != {'DubbingAIAudio.inf', 'DubbingAIAudio.sys'}):
        raise DriverInstallError('catalog_trust', '驱动目录成员签名未通过 Windows 信任校验。')
    return result


def _installed_identity(backend, row):
    _matching_row(row)
    store = backend.driver_store_root(row.get('driver_inf'))
    package = verify_package_bytes(store, exact_file_set=False)
    catalog = _catalog_verified(backend, store)
    installed_sys = _ordinary(backend.system_directory() / 'drivers' / 'DubbingAIAudio.sys')
    expected = next(f for f in DESCRIPTOR.files if f.name.endswith('.sys'))
    with installed_sys.open('rb') as stream:
        data = stream.read(expected.size + 1)
    if len(data) != expected.size or hashlib.sha256(data).hexdigest() != expected.sha256:
        raise DriverInstallError('installed_sys_hash', '系统驱动文件与已验证驱动包不符。')
    return dict(package_verified=True, catalog_trust=catalog, sys_sha256=expected.sha256,
                version=DESCRIPTOR.version, package_hash=package['package_hash'])


def _inspect(backend):
    rows = backend.enumerate_devices()
    if not rows:
        return _result('missing', '尚未安装独立声卡。', reason='device_missing', devices=[])
    if len(rows) != 1:
        return _result('blocked', '检测到多个独立声卡实例，请明确处理已有设备。',
                       reason='multiple_instances', devices=rows)
    row = rows[0]
    try:
        identity = _installed_identity(backend, row)
    except Exception as error:
        result = _error_result(error)
        result['devices'] = rows
        return result
    fields = dict(devices=rows, instance_id=row['instance_id'], identity=identity)
    if row.get('problem_code') == 22:
        return _result('disabled', '独立声卡已安装但已禁用，可选择启用此实例。', reason='needs_enable', **fields)
    if row.get('problem_code') == 14:
        return _result('reboot_required', 'Windows 要求重启后完成驱动配置。', reason='device_requires_restart', **fields)
    if row.get('present') is not True or row.get('started') is not True or row.get('problem_code') != 0:
        return _result('blocked', '独立声卡尚未正常启动。', reason='device_not_started', **fields)
    return _result('ready', '独立声卡驱动已就绪。', **fields)


def driver_status():
    """Read-only, name-independent, fresh system/package identity inspection."""
    try:
        return _inspect(_backend())
    except Exception as error:
        if sys.platform != 'win32':
            return _result('unsupported', '独立声卡只支持 64 位 Windows。', reason='unsupported_platform')
        return _error_result(error)


def verify_installed_driver_identity():
    """Worker gate. Returns verified identity or raises; never installs/enables."""
    result = driver_status()
    if result.get('status') != 'ready' or result.get('verified') is not True:
        raise DriverInstallError(result.get('reason', 'driver_not_ready'), result['message'],
                                 winerror=result.get('winerror'))
    return dict(verified=True, descriptor_id=DESCRIPTOR.descriptor_id,
                instance_id=result['instance_id'], **result['identity'])


def _enable(backend, instance_id, events):
    # Repeat full installed identity immediately before the one explicit enable.
    current = _inspect(backend)
    if current.get('instance_id', '').casefold() != instance_id.casefold():
        raise DriverInstallError('instance_changed', '独立声卡实例已变化，请重新选择。')
    if current['status'] == 'ready':
        return current
    if current['status'] != 'disabled':
        raise DriverInstallError('enable_not_verified', '只有已验证且被禁用的指定实例可以启用。')
    event = backend.pnputil(['/enable-device', current['instance_id']])
    events.append(dict(operation='enable_exact_instance', **event))
    if event['returncode'] not in (0, 3010):
        raise DriverInstallError('enable_failed', 'Windows 未能启用指定独立声卡实例。', winerror=event['returncode'])
    after = _inspect(backend)
    if after['status'] == 'blocked':
        return after
    if event['returncode'] == 3010:
        return _result('reboot_required', '已提交启用，Windows 要求重启。', reason='enable_reboot', devices=after.get('devices', []))
    return after


def install_driver(*, enable_instance_id=None):
    """Explicit admin transaction, fixed package only; never remove/reboot/force."""
    events, created, reused = [], False, False
    try:
        if enable_instance_id is not None:
            _validate_instance(enable_instance_id)
        backend = _backend()
        if not backend.is_admin():
            return _result('blocked', '安装独立声卡需要管理员批准。', reason='administrator_required')
        with backend.installation_lock():
            before = _inspect(backend)
            rows = before.get('devices', [])
            if len(rows) > 1:
                return before
            if enable_instance_id is not None:
                if len(rows) != 1 or rows[0]['instance_id'].casefold() != enable_instance_id.casefold():
                    raise DriverInstallError('instance_mismatch', '指定实例与当前独立声卡不符。')
            if before['status'] == 'ready':
                return dict(before, reused=True, created=False, operations=[])
            if before['status'] == 'disabled':
                # This function is reachable only from an explicit install or
                # repair. _enable repeats the complete package/instance check.
                result = _enable(backend, before['instance_id'], events)
                return dict(result, reused=True, created=False, operations=events)
            if before['status'] == 'reboot_required':
                return before
            if rows:
                _matching_row(rows[0], require_bound=False)
                # A disabled foreign/untrusted package is not repaired by
                # silently enabling or replacing it under the same HWID.
                if rows[0].get('problem_code') == 22:
                    raise DriverInstallError('disabled_identity_unverified', '禁用实例的驱动身份未验证，未自动修改。')
                reused = True
            package_root = bundled_package_root()
            verify_package_bytes(package_root)
            _catalog_verified(backend, package_root)
            with backend.secure_package_stage(package_root) as protected:
                verify_package_bytes(protected)
                _catalog_verified(backend, protected)
                inf = str(Path(protected) / 'DubbingAIAudio.inf')
                staged = backend.pnputil(['/add-driver', inf])
                events.append(dict(operation='stage_fixed_package', **staged))
                if staged['returncode'] not in (0, 259, 3010):
                    raise DriverInstallError('stage_failed', 'Windows 拒绝暂存独立声卡驱动包。', winerror=staged['returncode'])
                # PnPUtil may reuse an existing same-INF cache. The backend
                # completes a fixed NOOVERWRITE stage to obtain its actual OEM
                # INF. Even an already-present result must pass full checks.
                store = backend.staged_package_root(inf)
                verify_package_bytes(protected)
                try:
                    store_package = verify_package_bytes(store, exact_file_set=False)
                    store_trust = _catalog_verified(backend, store)
                    verify_package_bytes(store, exact_file_set=False)
                except Exception as error:
                    failure = _error_result(error)
                    failure.update(reason='staged_package_unverified',
                        message='Windows 驱动库中的兼容声卡包与本次固定包不符或尚未通过信任校验；已停止创建或绑定设备，未删除其他驱动。',
                        package_location='driver_store', created=created, reused=reused, operations=events)
                    return failure
                events[-1].update(package_hash=store_package['package_hash'], catalog_verified=store_trust['verified'],
                                  driver_store=str(store))
                fresh = backend.enumerate_devices()
                if len(fresh) > 1:
                    raise DriverInstallError('multiple_instances', '安装过程中检测到多个实例，已停止。')
                if fresh:
                    _matching_row(fresh[0], require_bound=False)
                    reused = True
                else:
                    try:
                        instance = backend.create_root_device()
                        events.append(dict(operation='create_fixed_root_device', instance_id=instance))
                        created = True
                    except OSError:
                        # A concurrent prior registration may have won. Never
                        # manufacture another identifier or delete an instance.
                        fresh = backend.enumerate_devices()
                        if len(fresh) != 1:
                            raise
                        _matching_row(fresh[0], require_bound=False)
                        reused = True
                bound = backend.pnputil(['/add-driver', inf, '/install'])
                events.append(dict(operation='bind_fixed_package', **bound))
                if bound['returncode'] not in (0, 259, 3010):
                    raise DriverInstallError('bind_failed', 'Windows 未能绑定独立声卡驱动，系统安全策略保持不变。', winerror=bound['returncode'])
                after = _inspect(backend)
                if bound['returncode'] == 259 and after.get('reason') == 'different_driver':
                    result = _result('blocked', 'Windows 未选择此驱动，未强制覆盖已有驱动。', reason='driver_rank_not_selected', devices=after.get('devices', []))
                elif after['status'] == 'blocked':
                    # A real Code 37/52 or package failure cannot be converted
                    # into an apparently successful pending-reboot install.
                    result = after
                elif any(event.get('returncode') == 3010 for event in events):
                    result = _result('reboot_required', '驱动已提交安装，Windows 要求重启。', reason='install_reboot', devices=after.get('devices', []))
                elif after['status'] == 'disabled' and enable_instance_id is not None:
                    result = _enable(backend, enable_instance_id, events)
                elif bound['returncode'] == 259 and after['status'] != 'ready':
                    result = _result('blocked', 'Windows 未选择此驱动，未强制覆盖已有驱动。', reason='driver_rank_not_selected', devices=after.get('devices', []))
                else:
                    result = after
                return dict(result, created=created, reused=reused, operations=events)
    except Exception as error:
        return dict(_error_result(error), created=created, reused=reused, operations=events)


HELPER_EXIT = {'ready': 0, 'reboot_required': 3010, 'disabled': 12, 'missing': 13,
               'unsupported': 15, 'blocked': 10}


def request_driver_install(*, enable_instance_id=None):
    """Called only by a user's install/enable action, preferably on a UI thread worker."""
    try:
        if enable_instance_id is not None:
            _validate_instance(enable_instance_id)
        backend = _backend()
        # Explicit repair must enter the helper even for a ready PnP node:
        # capture visibility and endpoint names may still need admin access.
        # Ordinary startup uses driver_status(), which never reaches elevation.
        if backend.is_admin():
            return install_driver(enable_instance_id=enable_instance_id)
        if not (getattr(sys, 'frozen', False) or '__compiled__' in globals()):
            return _result('unsupported', '请使用已签名客户端完成管理员安装。', reason='packaged_helper_required')
        # The release check runs again in the elevated entry point. The child
        # accepts no alternate Python interpreter, script or package directory.
        from .release_integrity import check_current_release
        check_current_release()
        arguments = ['--compat-driver-install-helper']
        if enable_instance_id is not None:
            arguments += ['--enable-instance', enable_instance_id]
        code = backend.elevate(Path(sys.executable), arguments)
        after = driver_status()
        if after['status'] == 'blocked':
            return dict(after, helper_exit_code=code)
        if code == 3010:
            return _result('reboot_required', '驱动安装需要重启后完成。', reason='helper_reboot', helper_exit_code=code,
                           devices=after.get('devices', []))
        if code == 0 and after['status'] == 'ready':
            return dict(after, helper_exit_code=code)
        return dict(after if after['status'] != 'ready' else _result('blocked', '管理员安装未完成。', reason='helper_failed'), helper_exit_code=code)
    except Exception as error:
        code = getattr(error, 'winerror', None)
        if code == 1223:
            return _result('blocked', '已取消管理员授权，驱动设置未继续。', reason='uac_denied', uac_denied=True, winerror=code)
        return _error_result(error)


def helper_main(argv=None):
    """Fixed frozen-client dispatch; release verification precedes all mutation."""
    parser = argparse.ArgumentParser(description='安装已发布的独立声卡组件')
    parser.add_argument('--enable-instance')
    args = parser.parse_args(argv)
    if getattr(sys, 'frozen', False) or '__compiled__' in globals():
        from .release_integrity import check_current_release
        check_current_release()
    result = install_driver(enable_instance_id=args.enable_instance)
    result = _finish_install(result)
    if sys.stdout is not None:
        print(json.dumps(result, ensure_ascii=False), flush=True)
    return HELPER_EXIT.get(result['status'], 10)


def install_main(argv=None):
    parser = argparse.ArgumentParser(description='请求安装已发布的独立声卡组件')
    parser.add_argument('--enable-instance')
    args = parser.parse_args(argv)
    result = request_driver_install(enable_instance_id=args.enable_instance)
    result = _finish_install(result)
    if sys.stdout is not None:
        print(json.dumps(result, ensure_ascii=False), flush=True)
    return HELPER_EXIT.get(result['status'], 10)


def _finish_install(result):
    """A successful PnP bind alone is not a working branded capture endpoint."""
    from .domain import atomic_json, user_root
    if result.get('status') == 'ready':
        try:
            capture = capture_endpoint_status()
            if capture.get('status') == 'capture_disabled':
                capture = request_capture_endpoint_enable(capture['capture_endpoint_id'])
            if capture.get('status') != 'ready':
                result = dict(capture, driver_ready=True)
            else:
                from .route_adapters import compat_feed_preflight
                ready = compat_feed_preflight(capture['audio_sink'], _audio().endpoints())
                if ready.get('ready') is not True:
                    result = dict(ready, status='blocked', driver_ready=True)
                else:
                    from .endpoint_alias import apply_dubbing_endpoint_aliases
                    aliases = apply_dubbing_endpoint_aliases()
                    result = dict(capture, audio_client_preflight=ready.get('audio_client_preflight'),
                        endpoint_alias=aliases, captured_audio_verified=False)
                    if aliases.get('status') != 'ready':
                        result.update(status='blocked', verified=False, reason='endpoint_alias_pending',
                            message='兼容声卡已安装，但显示名称设置未完成。请点击安装 / 修复声域声卡完成管理员配置。')
        except Exception as error:
            result = _error_result(error)
    try:
        atomic_json(user_root() / 'dubbing-audio-driver-last-operation.json', result)
    except Exception as error:
        return _result('blocked', '兼容声卡安装记录无法保存，请检查用户目录可写空间。',
            reason='diagnostic_write_failed', cause_type=type(error).__name__, previous_status=result.get('status'))
    return result


def _audio():
    from .routing import WindowsAudio
    return WindowsAudio()


def _capture_journal_file():
    from .domain import user_root
    return user_root() / 'independent-capture-visibility.json'


def _read_capture_journal():
    path = _capture_journal_file()
    if not path.exists():
        return None
    _ordinary(path)
    if path.stat().st_size > 262144:
        raise DriverInstallError('capture_journal_invalid', '端点恢复记录过大，已停止修改。')
    data = json.loads(path.read_text(encoding='utf-8'))
    if (not isinstance(data, dict) or data.get('schema') != 'voxmod-capture-visibility-v1'
            or data.get('descriptor_id') != DESCRIPTOR.descriptor_id
            or data.get('package_hash') != DESCRIPTOR.package_hash
            or data.get('original_state') != 2
            or not isinstance(data.get('endpoint_id'), str)
            or not isinstance(data.get('before'), dict)):
        raise DriverInstallError('capture_journal_invalid', '端点恢复记录无效，已停止修改。')
    return data


def _save_capture_journal(data):
    import os
    import secrets
    path = _capture_journal_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    _ordinary(path.parent)
    encoded = json.dumps(data, ensure_ascii=False, indent=2).encode('utf-8')
    if len(encoded) > 262144:
        raise DriverInstallError('capture_journal_invalid', '端点恢复记录过大，已停止修改。')
    pending = path.with_name(path.name + '.' + secrets.token_hex(8) + '.pending')
    try:
        with pending.open('xb') as stream:
            stream.write(encoded)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(pending, path)
    finally:
        pending.unlink(missing_ok=True)


def _visibility_lock():
    from contextlib import contextmanager
    @contextmanager
    def held():
        import msvcrt
        path = _capture_journal_file().with_suffix('.lock')
        path.parent.mkdir(parents=True, exist_ok=True)
        _ordinary(path.parent)
        if path.exists():
            _ordinary(path)
        with path.open('a+b') as stream:
            if stream.seek(0, 2) == 0:
                stream.write(b'0')
                stream.flush()
            stream.seek(0)
            try:
                msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
            except OSError:
                raise DriverInstallError('capture_change_busy', '另一个端点配置正在进行，请稍后重试。') from None
            try:
                yield
            finally:
                stream.seek(0)
                msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
    return held()


def _endpoint_identifier(row):
    identifier = row.get('id', row.get('endpoint_id'))
    if (not isinstance(identifier, str) or not 1 <= len(identifier) <= 4096
            or any(ord(c) < 32 for c in identifier)
            or row.get('endpoint_id', identifier) != identifier):
        raise DriverInstallError('capture_identity', '端点身份无效或相互冲突。')
    return identifier


def _supported_endpoint(row, identity, flow):
    identifier = _endpoint_identifier(row)
    actual_flow = row.get('flow', row.get('endpoint_flow'))
    if (type(actual_flow) is not int or actual_flow != flow
            or row.get('endpoint_flow', actual_flow) != actual_flow
            or row.get('classification') != 'virtual' or row.get('family') != 'dubbingaiaudio'
            or row.get('route_kind') != DESCRIPTOR.sink_kind or row.get('route_status') != 'verified'
            or row.get('route_direction') != ('capture' if flow == 1 else 'render')
            or row.get('driver_descriptor_id') != DESCRIPTOR.descriptor_id):
        raise DriverInstallError('capture_identity', '端点不是已核验的独立声卡通道。')
    nodes = [row, *(row.get('ancestry') or [])]
    matched = [node for node in nodes if str(node.get('instance_id') or node.get('pnp_instance_id') or '').casefold()
               == identity['instance_id'].casefold()]
    if not matched:
        raise DriverInstallError('capture_driver_instance', '端点与已验证驱动实例不一致。')
    for node in matched:
        value = dict(node, instance_id=node.get('instance_id') or node.get('pnp_instance_id'))
        _matching_row(value)
    reference = str(row.get('adapter_id') or '').rsplit('\\', 1)[-1].casefold()
    allowed = DESCRIPTOR.capture_references if flow == 1 else DESCRIPTOR.render_references
    if reference not in {r.casefold() for r in allowed}:
        raise DriverInstallError('capture_driver_reference', '驱动端点引用尚未验证，未按名称猜测。')
    return identifier


def _capture_context(audio, identity):
    rows = audio.endpoints(state_mask=0xF)
    ids = [_endpoint_identifier(row) for row in rows]
    if len(ids) != len(set(ids)):
        raise DriverInstallError('duplicate_endpoints', 'Windows 返回重复端点身份，已停止修改。')
    candidates = [row for row in rows if row.get('family') == 'dubbingaiaudio'
                  and row.get('flow', row.get('endpoint_flow')) == 1]
    if len(candidates) != 1:
        raise DriverInstallError('capture_not_unique', '无法唯一确认独立虚拟麦端点。')
    capture = candidates[0]
    _supported_endpoint(capture, identity, 1)
    state = capture.get('state', capture.get('endpoint_state'))
    if type(state) is not int or state not in (1, 2) or capture.get('endpoint_state', state) != state:
        raise DriverInstallError('capture_not_connected', '虚拟麦端点未连接或状态未知，未自动修改。')
    return capture, rows


def _capture_snapshot(audio, identity):
    capture, rows = _capture_context(audio, identity)
    defaults = audio.defaults()
    keys = {f'{flow}:{role}' for flow in (0, 1) for role in (0, 1, 2)}
    if (not isinstance(defaults, dict) or set(defaults) != keys
            or any(value is not None and not isinstance(value, str) for value in defaults.values())):
        raise DriverInstallError('defaults_unknown', '无法完整读取 Windows 六项默认音频设置。')
    renders, owned = {}, []
    for row in rows:
        if type(row.get('flow')) is int and row['flow'] == 0:
            identifier = _endpoint_identifier(row)
            state = row.get('state', row.get('endpoint_state'))
            if type(state) is not int or state not in (1, 2, 4, 8):
                raise DriverInstallError('render_state_unknown', '无法核对播放端点原状态，已停止修改。')
            renders[identifier] = state
            if row.get('family') == 'dubbingaiaudio':
                _supported_endpoint(row, identity, 0)
                owned.append(identifier)
    return dict(defaults=dict(defaults), renders=renders, owned_render_ids=owned,
                capture_state=capture.get('state', capture.get('endpoint_state'))), capture, rows


def _capture_status(audio, identity):
    capture, rows = _capture_context(audio, identity)
    identifier = _endpoint_identifier(capture)
    raw_group = capture.get('pnp_instance_id') or capture.get('adapter_id')
    if not isinstance(raw_group, str) or not raw_group:
        raise DriverInstallError('capture_group_unknown', '无法核对虚拟麦硬件关联。')
    group = 'sha256:' + hashlib.sha256(raw_group.encode('utf-8')).hexdigest()
    if capture.get('hardware_group', group) != group:
        raise DriverInstallError('capture_group_conflict', '虚拟麦硬件关联信息冲突。')
    state = capture.get('state', capture.get('endpoint_state'))
    fields = dict(capture_endpoint_id=identifier, capture_state=state, hardware_group=group,
                  instance_id=identity['instance_id'], driver_ready=True, audio_ready=state == 1)
    if state == 2:
        return _result('capture_disabled', '独立虚拟麦端点已禁用，可单独启用虚拟麦。', reason='capture_disabled', **fields)
    return _result('ready', '独立虚拟麦端点已就绪。', audio_sink=dict(
        kind=DESCRIPTOR.sink_kind, descriptor_id=DESCRIPTOR.descriptor_id,
        capture_endpoint_id=identifier, hardware_group=group), **fields)


def has_capture_endpoint_backup():
    try:
        journal = _read_capture_journal()
        return bool(journal and journal.get('phase') not in ('restored', 'rolled_back', 'aborted_unmodified'))
    except Exception:
        return True


def capture_endpoint_status():
    """Read-only endpoint readiness, separately from driver readiness."""
    try:
        journal = _read_capture_journal()
        if journal and journal.get('phase') not in ('applied', 'restored', 'rolled_back', 'aborted_unmodified'):
            return _result('blocked', '上次端点修改尚未恢复，请先点击恢复原设置。', reason='capture_recovery_pending')
        return _capture_status(_audio(), verify_installed_driver_identity())
    except Exception as error:
        return _error_result(error)


def _rollback_capture(audio, identity, journal):
    """Restore only the exact target, proven same-driver side effects and known defaults."""
    errors = []
    try:
        snapshot, capture, rows = _capture_snapshot(audio, identity)
        if _endpoint_identifier(capture) != journal['endpoint_id']:
            raise DriverInstallError('capture_identity_changed', '恢复时虚拟麦端点身份已变化。')
        if snapshot['capture_state'] == 1:
            audio.set_endpoint_visibility(journal['endpoint_id'], False)
        current, capture, rows = _capture_snapshot(audio, identity)
        for identifier, state in journal['before']['renders'].items():
            actual = current['renders'].get(identifier)
            if actual == state:
                continue
            if identifier not in journal['before']['owned_render_ids'] or state not in (1, 2) or actual not in (1, 2):
                errors.append('unrelated_or_disconnected_render_changed:' + identifier)
                continue
            row = next(r for r in rows if _endpoint_identifier(r) == identifier)
            _supported_endpoint(row, identity, 0)
            audio.set_endpoint_visibility(identifier, state == 1)
        current, capture, rows = _capture_snapshot(audio, identity)
        for key, original in journal['before']['defaults'].items():
            if current['defaults'].get(key) == original:
                continue
            flow, role = (int(v) for v in key.split(':'))
            valid = [r for r in rows if _endpoint_identifier(r) == original and r.get('flow') == flow
                     and r.get('state', r.get('endpoint_state')) == 1]
            if original is None or len(valid) != 1:
                errors.append('original_default_not_available:' + key)
                continue
            audio.set_default(original, role)
        after, capture, rows = _capture_snapshot(audio, identity)
        if after['capture_state'] != 2 or after['defaults'] != journal['before']['defaults'] or after['renders'] != journal['before']['renders']:
            errors.append('rollback_readback_differs')
        journal['rollback_after'] = after
    except Exception as error:
        errors.append(str(error))
    journal['rollback_errors'] = errors
    return errors


def request_capture_endpoint_enable(capture_endpoint_id):
    """Explicit normal-user capture-only visibility transaction with durable rollback."""
    try:
        with _visibility_lock():
            identity = verify_installed_driver_identity()
            audio = _audio()
            before, capture, rows = _capture_snapshot(audio, identity)
            if _endpoint_identifier(capture) != capture_endpoint_id:
                raise DriverInstallError('capture_identity_changed', '所选虚拟麦已变化，请重新检测。')
            if before['capture_state'] == 1:
                return _capture_status(audio, identity)
            old = _read_capture_journal()
            if old and old.get('phase') not in ('restored', 'rolled_back', 'aborted_unmodified'):
                raise DriverInstallError('capture_recovery_pending', '已保留端点恢复记录，请先恢复原设置。')
            history = (old.get('previous_attempts', []) + [{k: v for k, v in old.items() if k != 'previous_attempts'}])[-8:] if old else []
            journal = dict(schema='voxmod-capture-visibility-v1', descriptor_id=DESCRIPTOR.descriptor_id,
                           package_hash=DESCRIPTOR.package_hash, endpoint_id=capture_endpoint_id,
                           original_state=2, instance_id=identity['instance_id'], phase='prepared',
                           before=before, previous_attempts=history)
            _save_capture_journal(journal)  # Must persist before the first Windows write.
            write_attempted = False
            try:
                # Fresh hardware/package verification after the durable write.
                fresh_identity = verify_installed_driver_identity()
                fresh, current, rows = _capture_snapshot(audio, fresh_identity)
                if fresh_identity['instance_id'] != identity['instance_id'] or fresh != before or _endpoint_identifier(current) != capture_endpoint_id:
                    raise DriverInstallError('capture_precondition_changed', '端点或默认设置在确认后发生变化。')
                write_attempted = True
                audio.set_endpoint_visibility(capture_endpoint_id, True)
                after, current, rows = _capture_snapshot(audio, identity)
                for attempt in range(8):
                    if after['capture_state'] == 1 or after['defaults'] != before['defaults'] or after['renders'] != before['renders']:
                        break
                    import time
                    time.sleep(.05)
                    after, current, rows = _capture_snapshot(audio, identity)
                journal['visibility_after'] = after
                if after['capture_state'] == 1 and after['renders'] == before['renders'] and after['defaults'] != before['defaults']:
                    # Windows may automatically promote a newly enabled capture
                    # endpoint to the three default capture roles. Undo only
                    # those exact promotions; never select a fallback device.
                    changed = [key for key in before['defaults'] if after['defaults'][key] != before['defaults'][key]]
                    for key in changed:
                        original = before['defaults'][key]
                        valid = [row for row in rows if _endpoint_identifier(row) == original
                                 and type(row.get('flow')) is int and row['flow'] == 1
                                 and row.get('state', row.get('endpoint_state')) == 1]
                        if not key.startswith('1:') or after['defaults'][key] != capture_endpoint_id or len(valid) != 1:
                            raise DriverInstallError('capture_default_change_unknown', '默认设备出现非预期变化，未按名称选择替代设备。')
                    journal['default_compensation'] = []
                    _save_capture_journal(journal)
                    for key in changed:
                        current_defaults = audio.defaults()
                        # Windows can couple role changes: setting one role
                        # may restore another to its original endpoint too.
                        # Accept only original or this exact promoted target.
                        if (set(current_defaults) != set(before['defaults'])
                                or any(value != before['defaults'][role]
                                       and not (role in changed and value == capture_endpoint_id)
                                       for role, value in current_defaults.items())):
                            raise DriverInstallError('capture_defaults_changed_during_compensation', '默认设置出现第三个端点，已停止补偿。')
                        original = before['defaults'][key]
                        if current_defaults[key] == original:
                            journal['default_compensation'].append(dict(role=key, restored_endpoint_id=original, already_original=True))
                            continue
                        audio.set_default(original, int(key.split(':')[1]))
                        journal['default_compensation'].append(dict(role=key, restored_endpoint_id=original))
                    after, current, rows = _capture_snapshot(audio, identity)
                    stable = 0
                    for attempt in range(8):
                        if after['capture_state'] == 1 and after['defaults'] == before['defaults'] and after['renders'] == before['renders']:
                            stable += 1
                            if stable >= 2:
                                break
                        else:
                            stable = 0
                        import time
                        time.sleep(.05)
                        after, current, rows = _capture_snapshot(audio, identity)
                    if stable < 2:
                        raise DriverInstallError('capture_defaults_not_stable', '默认音频设置未稳定恢复，正在恢复原设置。')
                journal['after'] = after
                if after['capture_state'] != 1 or after['defaults'] != before['defaults'] or after['renders'] != before['renders']:
                    raise DriverInstallError('capture_side_effect', '端点启用结果与预期不符，正在恢复原设置。')
                journal['phase'] = 'applied'
                _save_capture_journal(journal)
                return dict(_capture_status(audio, identity),
                            defaults_compensated=bool(journal.get('default_compensation')))
            except Exception as error:
                journal['error'] = str(error)
                journal['cause'] = _cause_details(error)
                if not write_attempted:
                    journal['phase'] = 'aborted_unmodified'
                    _save_capture_journal(journal)
                    return _result('blocked', '端点确认信息发生变化，尚未修改 Windows 设置。', reason='capture_precondition_changed', **journal['cause'])
                errors = _rollback_capture(audio, identity, journal)
                journal['phase'] = 'rollback_failed' if errors else 'rolled_back'
                _save_capture_journal(journal)
                return _result('blocked', '虚拟麦端点启用未完成，' + ('恢复未完成，请保留记录后重试。' if errors else '已恢复原设置。'),
                               reason='capture_enable_failed', rollback_errors=errors, rolled_back=not errors, **journal['cause'])
    except Exception as error:
        return _error_result(error)


def restore_capture_endpoint_visibility():
    """Explicit recovery, called after restoring the route's six default roles."""
    try:
        with _visibility_lock():
            journal = _read_capture_journal()
            if not journal or journal.get('phase') in ('restored', 'rolled_back', 'aborted_unmodified'):
                return _result('ready', '没有待恢复的虚拟麦端点设置。', noop=True, audio_ready=False)
            identity = verify_installed_driver_identity()
            if identity['instance_id'] != journal.get('instance_id'):
                raise DriverInstallError('capture_identity_changed', '恢复记录的驱动实例已变化。')
            errors = _rollback_capture(_audio(), identity, journal)
            journal['phase'] = 'restore_failed' if errors else 'restored'
            _save_capture_journal(journal)
            if errors:
                return _result('blocked', '虚拟麦端点恢复未完成，恢复记录已保留。', reason='capture_restore_failed', rollback_errors=errors)
            return _result('ready', '已恢复虚拟麦端点原来的禁用状态。', restored=True, audio_ready=False)
    except Exception as error:
        return _error_result(error)
