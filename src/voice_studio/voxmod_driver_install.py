"""Own signed-driver installation and reversible endpoint enable boundary.

Draft descriptors are rejected before DLLs, files, elevation or mutation. The
future signed package uses a fixed triad and fixed helper, never caller paths.
"""
from __future__ import annotations
import argparse
import copy
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import sys

from .voxmod_audio_descriptor import (DESCRIPTOR, PackageFile, IndependentDescriptor, WIRE_SCHEMA, require_wire_descriptor,
    driver_node, classify_metadata, hardware_group)

# Publisher-pinned migration allowlist. Only a reviewed signed client build may
# add a previous package. No path, descriptor or hash is accepted from the CLI,
# environment, recovery record or downloaded user configuration.
_REVIEWED_1000 = IndependentDescriptor(stage='wire-v1', protocol_schema=WIRE_SCHEMA,
    driver_version='1.0.0.0', package_sha256='771683fb873f12ed798b82ea426197cf853c0dfe4a928f5cdf508a97b43af034',
    files=(
        PackageFile('VoxModAudio.cat', 27879, '1f7cc7a88fe8b9cd00feac50b82b55f83bcf2a8e0628d8ed46e32d233aefacbb'),
        PackageFile('VoxModAudio.inf', 8580, 'a531ec1c439029a0e2ee572dbaf1d2624c47c354681153f793778279d0693b39'),
        PackageFile('VoxModAudio.sys', 67648, '9de81a30b38edf1cf217e758dce7735cdabbd485c66ca8e72e01f7e16fcf5518'),
    ))
_RESIGNED_1002_TARGET = '39aff074a0cd45759d9d2391ef40c6ab2a07a4fe63217d97e7f45c442753a810'
_REVIEWED_1002 = IndependentDescriptor(stage='wire-v1', protocol_schema=WIRE_SCHEMA,
    driver_version='1.0.0.2', package_sha256='7091843056bd48c4a3ed4a79359fbb964d7a5d5918f18e8412b164bbec6a8187',
    files=(
        PackageFile('VoxModAudio.cat', 14078, '81b363cdb8a91b8072fef2edb17b695483a703e16c8cf6c3afcca57a74820b2b'),
        PackageFile('VoxModAudio.inf', 8942, 'deacc6c8ed585724e2a0009c7dc8910c94202e72688e4de60fa846ed84ddecfa'),
        PackageFile('VoxModAudio.sys', 55480, '6f583bcc4fee9c77b44b321b5372ad8f7a3b18995802e0e91e6fda8c9f814cf9'),
    ))
# Only the reviewed successor build can migrate the exact previously installed
# package. The sealed draft and historical 1.0.0.0 build retain an empty list.
APPROVED_PREVIOUS_DESCRIPTORS = (_REVIEWED_1000,) if (
    DESCRIPTOR.stage == 'wire-v1' and DESCRIPTOR.driver_version == '1.0.0.2') else ()
if DESCRIPTOR.package_sha256 == _RESIGNED_1002_TARGET:
    APPROVED_PREVIOUS_DESCRIPTORS += (_REVIEWED_1002,)


class DriverInstallError(RuntimeError):
    def __init__(self, reason, message, *, winerror=None):
        self.reason, self.winerror = reason, winerror
        super().__init__(message)


def package_manifest_sha256(descriptor):
    """SHA256 of canonical UTF8 JSON triad; distinct from CAT member hashes.

    JSON uses ensure_ascii=False, sort_keys=True, separators=(',',':'); the
    payload has schema='voxmod-native-driver-package-v1' and files sorted by
    exact basename, each {name,size,sha256}. Publishers may initially provide a
    placeholder package_sha256; this function calculates its replacement.
    """
    files = getattr(descriptor, 'files', ())
    if (not isinstance(files, tuple) or len(files) != 3 or any(not isinstance(f, PackageFile) for f in files)
            or {f.name for f in files} != {'VoxModAudio.inf', 'VoxModAudio.sys', 'VoxModAudio.cat'}
            or any(type(f.size) is not int or f.size <= 0 or not re.fullmatch('[a-f0-9]{64}', str(f.sha256)) for f in files)):
        raise DriverInstallError('descriptor_files', '独立驱动固定清单无效。')
    payload = dict(schema='voxmod-native-driver-package-v1', files=[dict(name=f.name, size=f.size, sha256=f.sha256)
                   for f in sorted(files, key=lambda f: f.name)])
    return hashlib.sha256(json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode('utf-8')).hexdigest()


def _version(value):
    if not isinstance(value, str) or not re.fullmatch(r'(?:0|[1-9][0-9]{0,4})(?:\.(?:0|[1-9][0-9]{0,4})){3}', value):
        raise DriverInstallError('descriptor_version', '驱动版本必须是四段固定数值。')
    result = tuple(map(int, value.split('.')))
    if any(v > 65535 for v in result):
        raise DriverInstallError('descriptor_version', '驱动版本超出 Windows 支持范围。')
    return result


def _require_descriptor(d):
    require_wire_descriptor(d)
    _version(d.driver_version)
    if package_manifest_sha256(d) != d.package_sha256:
        raise DriverInstallError('descriptor_package_hash', '驱动包清单摘要与已审查发布信息不符。')
    return d


def _require_package():
    try:
        d = require_wire_descriptor(DESCRIPTOR)
    except ValueError as e:
        raise DriverInstallError('independent_driver_unreleased',
            '声域独立虚拟声卡尚未通过 Windows 驱动信任与运行验收，当前未开放安装。') from e
    return _require_descriptor(d)


def _backend():
    _require_package()
    from ._voxmod_driver_windows import WindowsDriverBackend
    return WindowsDriverBackend(DESCRIPTOR)


def _audio():
    # GUI/helper only; worker trust proof needs no Qt/pycaw/comtypes import.
    from .routing import WindowsAudio
    return WindowsAudio()


def _result(status, message, **fields):
    result = dict(status=status, message=message, descriptor_id=DESCRIPTOR.descriptor_id,
        driver_version=DESCRIPTOR.driver_version, package_sha256=DESCRIPTOR.package_sha256,
        verified=False, driver_ready=False, audio_ready=False, reboot_required=status == 'reboot_required')
    result.update(fields)
    return result


def _error(e):
    result = _result('blocked', str(e), reason=getattr(e, 'reason', 'windows_api_error'),
        winerror=getattr(e, 'winerror', None), operation=getattr(e, 'operation', None))
    for name in ('package_scope', 'cause_reason', 'cache_replacement_error', 'service_snapshot',
                 'device_problem_code', 'device_problem_status', 'device_problem_status_hex',
                 'device_problem_status_query_error'):
        if hasattr(e, name):
            result[name] = getattr(e, name)
    return result


def _driver_status_error(result):
    error = DriverInstallError(result.get('reason', 'driver_not_ready'), result['message'],
                               winerror=result.get('winerror'))
    for name in ('device_problem_code', 'device_problem_status', 'device_problem_status_hex',
                 'device_problem_status_query_error'):
        if name in result:
            setattr(error, name, result[name])
    return error


def _ordinary(path):
    path = Path(path)
    if '..' in path.parts:
        raise DriverInstallError('linked_path', '驱动路径不能包含父目录跳转。')
    path = path.absolute()
    for part in (path, *path.parents):
        info = part.lstat()
        if stat.S_ISLNK(info.st_mode) or getattr(info, 'st_file_attributes', 0) & 0x400:
            raise DriverInstallError('linked_path', '驱动或恢复路径包含链接，已停止。')
    return path


def verify_package_bytes(package_root, *, exact_file_set=True, descriptor=None):
    _require_package()
    d = _require_descriptor(descriptor or DESCRIPTOR)
    root = _ordinary(package_root)
    if not root.is_dir():
        raise DriverInstallError('package_missing', '缺少声域独立驱动组件。')
    if exact_file_set:
        entries = list(root.iterdir())
        if len(entries) != 3 or {p.name for p in entries} != {f.name for f in d.files}:
            raise DriverInstallError('package_file_set', '独立驱动文件集合不符。')
    for item in d.files:
        path = _ordinary(root / item.name)
        info = path.stat()
        if not stat.S_ISREG(info.st_mode) or info.st_size != item.size:
            raise DriverInstallError('package_size', f'独立驱动组件大小不符：{item.name}（实际 {info.st_size}，应为 {item.size} 字节）。')
        with path.open('rb') as stream:
            raw = stream.read(item.size + 1)
        if len(raw) != item.size or hashlib.sha256(raw).hexdigest() != item.sha256:
            raise DriverInstallError('package_hash', f'独立驱动组件摘要校验失败：{item.name}。')
    return dict(verified=True, package_sha256=d.package_sha256)


def bundled_package_root():
    _require_package()
    base = Path(sys.executable).absolute().parent if _is_packaged() else Path(__file__).resolve().parents[2] / 'data'
    return base / 'drivers' / DESCRIPTOR.descriptor_id


def _instance(value):
    if not isinstance(value, str) or not re.fullmatch(r'ROOT\\[A-Za-z0-9_&.\-]+\\[A-Za-z0-9_&.\-]+', value, re.I):
        raise DriverInstallError('invalid_instance', '必须使用声域完整 ROOT 设备实例。')
    return value


def _matching_row(row, *, bound=True, descriptor=None):
    d = descriptor or DESCRIPTOR
    _instance(row.get('instance_id'))
    ids = row.get('hardware_ids')
    if (not isinstance(ids, (list, tuple)) or d.hardware_id.casefold() not in
            {v.casefold() for v in ids if isinstance(v, str)}
            or str(row.get('class_guid', '')).casefold() != d.class_guid.casefold()):
        raise DriverInstallError('device_identity', '设备硬件 ID 或设备类与声域独立驱动不符。')
    service, version = row.get('service'), row.get('driver_version')
    valid = (str(service or '').casefold() == d.service.casefold() and version == d.driver_version) if bound else (service in (None, '') and version in (None, ''))
    if not valid:
        raise DriverInstallError('different_driver', '已有实例未绑定此签名版本；不会自动覆盖其他驱动或版本。')


def _catalog(backend, root, *, descriptor=None):
    proof = backend.catalog_members(root)
    if (not isinstance(proof, dict) or proof.get('schema') != 'voxmod-catalog-trust-v2'
            or proof.get('verified') is not True or proof.get('kernel_policy_verified') is not False
            or proof.get('policy') != 'AUTHENTICODE_AND_CONFIG_CI'
            or proof.get('publisher_policy') != '{00AAC56B-CD44-11D0-8CC2-00C04FC295EE}'
            or proof.get('configuration_policy') != '{6078065B-8F22-4B13-BD9B-5B762776F386}'
            or proof.get('publisher_verified') is not True or proof.get('configuration_policy_verified') is not True
            or proof.get('runtime_code_integrity_compatibility') != 'requires_actual_start'
            or len(proof.get('members', [])) != 2
            or {r.get('file') for r in proof['members'] if isinstance(r, dict) and r.get('verified') is True
                and type(r.get('authenticode_result')) is int and r['authenticode_result'] == 0
                and type(r.get('config_ci_result')) is int and r['config_ci_result'] == 0
                and r.get('member_digest_algorithm') in ('SHA256', 'SHA1')}
                != {'VoxModAudio.inf', 'VoxModAudio.sys'}):
        raise DriverInstallError('kernel_catalog_trust', '驱动 INF/SYS 目录成员、发布者或当前 Windows 代码完整性策略未通过。')
    verify_package_bytes(root, exact_file_set=False, descriptor=descriptor)
    return proof


def verify_signed_package(package_root):
    """Read-only fixed-triad/catalog preflight; never an installation test."""
    _require_package()
    package = verify_package_bytes(package_root)
    catalog = _catalog(_backend(), package_root)
    return dict(package, catalog_trusted=True, catalog_trust=catalog,
                descriptor_id=DESCRIPTOR.descriptor_id, driver_version=DESCRIPTOR.driver_version)


def _verify_package_scope(backend, root, scope, *, descriptor=None, exact_file_set=False):
    """Keep source/staging/store diagnostics distinct without relaxing checks."""
    try:
        verify_package_bytes(root, exact_file_set=exact_file_set, descriptor=descriptor)
        return _catalog(backend, root, descriptor=descriptor)
    except Exception as cause:
        label = {
            'bundled_source': '安装包内的声卡源文件',
            'protected_stage': '受保护暂存目录中的声卡文件',
            'driverstore': 'Windows 驱动库中的声卡文件',
            'protected_backup': '受保护的旧声卡备份',
        }.get(scope, '声卡文件')
        error = DriverInstallError(getattr(cause, 'reason', 'driver_package_verification'),
            label + '未通过核验：' + str(cause), winerror=getattr(cause, 'winerror', None))
        error.package_scope, error.cause_reason = scope, getattr(cause, 'reason', 'windows_api_error')
        error.operation = getattr(cause, 'operation', None)
        raise error from cause


def _interface(backend, instance, *, allow_inactive=False):
    rows = backend.registered_interfaces(include_nonpresent=True) if allow_inactive else backend.registered_interfaces()
    return _interface_rows(rows, instance, allow_inactive=allow_inactive)


def _interface_rows(rows, instance, *, allow_inactive=False):
    if not isinstance(rows, list) or any(not isinstance(r, dict) for r in rows):
        raise DriverInstallError('interface_identity', '无法读取独立驱动注册接口。')
    own = [r for r in rows if str(r.get('instance_id', '')).casefold() == instance.casefold()]
    if len(own) != 1:
        raise DriverInstallError('interface_not_unique', '声域实例的控制接口缺失或不唯一。')
    row, suffix = own[0], DESCRIPTOR.interface_guid.casefold() + '\\voxmodfeed'
    path = row.get('interface_path')
    if (str(row.get('interface_guid', '')).casefold() != DESCRIPTOR.interface_guid.casefold()
            or (row.get('active') is not True and not (allow_inactive and row.get('active') is False))
            or not isinstance(path, str) or not path.startswith('\\\\?\\') or not path.casefold().endswith(suffix)
            or len(path) > 4096 or any(ord(c) < 32 for c in path)):
        raise DriverInstallError('interface_identity', '注册接口不属于当前声域实例的 VoxModFeed 引用。')
    return path


def _installed_identity(backend, row, *, descriptor=None):
    d = _require_descriptor(descriptor or DESCRIPTOR)
    _matching_row(row, descriptor=d)
    root = _ordinary(backend.driver_store_root(row.get('driver_inf')))
    verify_package_bytes(root, exact_file_set=False, descriptor=d)
    catalog = _catalog(backend, root, descriptor=d)
    # DIRID 13: the service must load this exact verified DriverStore SYS.
    expected, binary = _ordinary(root / 'VoxModAudio.sys'), _ordinary(backend.service_binary())
    if os.path.normcase(str(binary)) != os.path.normcase(str(expected)):
        raise DriverInstallError('service_binary_identity', '内核服务未绑定已核验的 DriverStore SYS。')
    return dict(verified=True, catalog_trusted=True, descriptor_id=d.descriptor_id,
        package_sha256=d.package_sha256, driver_version=d.driver_version,
        hardware_id=d.hardware_id, service=d.service, instance_id=row['instance_id'],
        interface_path=None, catalog_trust=catalog,
        sys_sha256=next(f.sha256 for f in d.files if f.name == 'VoxModAudio.sys'))


def _inspect(backend):
    rows = backend.enumerate_devices()
    if not isinstance(rows, list):
        raise DriverInstallError('enumeration_invalid', '驱动枚举结果无效。')
    if not rows:
        return _result('missing', '尚未安装声域独立虚拟声卡。', reason='device_missing', devices=[])
    if len(rows) != 1:
        return _result('blocked', '检测到多个声域实例；不会排序选择或新建重复设备。', reason='multiple_instances', devices=rows)
    row = rows[0]
    try:
        identity = _installed_identity(backend, row)
        fields = dict(verified=True, devices=rows, instance_id=row['instance_id'], identity=identity)
        if row.get('present') is not True:
            return _result('blocked', '仅发现历史声域实例，未自动启用或新建重复设备。', reason='device_not_present', **fields)
        if row.get('problem_code') == 22:
            return _result('disabled', '此声域实例已验证但被禁用，请明确选择启用。', reason='needs_enable', **fields)
        if row.get('problem_code') == 14:
            return _result('reboot_required', 'Windows 要求重启后完成声域驱动配置。', reason='device_requires_restart', **fields)
        if row.get('problem_code') == 52:
            return _result('blocked',
                'Windows 未通过声域内核驱动的数字签名校验（设备代码 52）。'
                '请联系技术支持更新驱动包；重复安装不能解决当前签名问题。',
                reason='kernel_signature_rejected', device_problem_code=52, **fields)
        if type(row.get('problem_code')) is int and row['problem_code'] == 37:
            problem = dict(device_problem_code=37)
            # NTSTATUS is diagnostic only. Keep it out of enumeration rows
            # used for exact ownership/precondition comparisons.
            diagnostic_rows = copy.deepcopy(rows)
            row = diagnostic_rows[0]
            query = getattr(backend, 'device_problem_status', None)
            if callable(query):
                try:
                    detail = query(row['instance_id'])
                    if not isinstance(detail, dict):
                        detail = dict(problem_status=None, problem_status_query_error=13)
                except Exception as error:
                    code = getattr(error, 'winerror', None)
                    detail = dict(problem_status=None,
                        problem_status_query_error=code if type(code) is int and 0 <= code <= 0xFFFFFFFF else 'query_failed')
                row.update({key: detail[key] for key in
                    ('problem_status', 'problem_status_hex', 'problem_status_query_error') if key in detail})
            fields['devices'] = diagnostic_rows
            value = row.get('problem_status')
            message = 'Windows 无法初始化声域声卡驱动（设备代码 37）'
            if type(value) is int and 0 <= value <= 0xFFFFFFFF:
                problem.update(device_problem_status=value, device_problem_status_hex=f'0x{value:08X}')
                row['problem_status_hex'] = problem['device_problem_status_hex']
                if value:
                    message += f'，初始化状态 0x{value:08X}'
            if row.get('problem_status_query_error') is not None:
                problem['device_problem_status_query_error'] = row['problem_status_query_error']
            return _result('blocked', message +
                '。驱动文件核验已通过，但设备未能启动。请保留本次安装记录交给技术支持，不要反复重装。',
                reason='device_not_started', **problem, **fields)
        if row.get('present') is not True or row.get('started') is not True or type(row.get('problem_code')) is not int or row['problem_code'] != 0:
            return _result('blocked', '声域独立驱动尚未正常启动。', reason='device_not_started', **fields)
        identity['interface_path'] = _interface(backend, row['instance_id'])
        return _result('ready', '声域驱动已就绪，虚拟麦端点状态需单独检查。', driver_ready=True, **fields)
    except Exception as e:
        return dict(_error(e), devices=rows)


def driver_status():
    try:
        _require_package()
        _check_install_recovery()
        return _inspect(_backend())
    except Exception as e:
        return _error(e)


def verify_installed_driver_identity():
    _require_package()
    _check_install_recovery()
    result = _inspect(_backend())
    if result['status'] != 'ready' or result.get('verified') is not True:
        raise DriverInstallError(result.get('reason', 'driver_not_ready'), result['message'], winerror=result.get('winerror'))
    return dict(result['identity'])


def _journal_file(kind='capture'):
    # Current-token KnownFolder, never inherited LOCALAPPDATA or the optional
    # application testing environment variable VOICE_STUDIO_USER_DATA.
    _require_package()
    return _backend().user_data_directory() / ('voxmod-native-' + kind + '-transaction.json')


def _prepare_journal_directory(path):
    # KnownFolder already exists. Check its ancestry before creating our one
    # fixed child; never follow a pre-existing junction during parents=True.
    parent = Path(path).parent
    _ordinary(parent.parent)
    if parent.exists() or parent.is_symlink():
        _ordinary(parent)
    else:
        parent.mkdir()
    if not _ordinary(parent).is_dir():
        raise DriverInstallError('journal_directory', '恢复记录目录无效。')


def _save_journal(data, kind='capture'):
    import secrets
    path = _journal_file(kind)
    _prepare_journal_directory(path)
    if path.exists():
        _ordinary(path)
        if path.stat().st_nlink != 1:
            raise DriverInstallError('journal_linked', '恢复记录存在额外硬链接。')
    raw = json.dumps(data, ensure_ascii=False, sort_keys=True, indent=2).encode('utf-8')
    if len(raw) > 262144:
        raise DriverInstallError('journal_invalid', '恢复记录过大。')
    pending = path.with_name(path.name + '.' + secrets.token_hex(8) + '.pending')
    try:
        with pending.open('xb') as stream:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(pending, path)
    finally:
        pending.unlink(missing_ok=True)


def _read_journal(kind='capture'):
    path = _journal_file(kind)
    if not path.exists():
        return None
    _ordinary(path)
    if not path.is_file() or path.stat().st_nlink != 1 or path.stat().st_size > 262144:
        raise DriverInstallError('journal_invalid', '恢复记录无效或存在链接。')
    data = json.loads(path.read_text(encoding='utf-8'))
    allowed_packages = {DESCRIPTOR.package_sha256}
    if kind == 'install' or kind == 'capture' and isinstance(data, dict) and data.get('phase') in _FINISHED:
        # An old *completed* journal remains evidence after a pinned package
        # migration. Unfinished records still fail _check_install_recovery.
        # Validate the entire compiled allowlist before accepting any old hash.
        _pinned_descriptor(dict(driver_version=DESCRIPTOR.driver_version), package_sha256=DESCRIPTOR.package_sha256)
        allowed_packages.update(item.package_sha256 for item in APPROVED_PREVIOUS_DESCRIPTORS)
    if (not isinstance(data, dict) or data.get('schema') != 'voxmod-native-' + kind + '-v1'
            or data.get('descriptor_id') != DESCRIPTOR.descriptor_id or data.get('package_sha256') not in allowed_packages
            or not isinstance(data.get('before'), dict) or data.get('phase') not in {
                'prepared', 'applied', 'creating_own_instance', 'completed', 'reboot_required',
                'restored', 'rolled_back', 'aborted_unmodified', 'rollback_failed', 'restore_failed'}):
        raise DriverInstallError('journal_invalid', '恢复记录与此声域签名包不符，已保留记录。')
    _validate_snapshot(data['before'])
    if kind == 'capture':
        target = data.get('endpoint_id')
        _instance(data.get('instance_id'))
        if (not isinstance(target, str) or target not in data['before']['endpoints']
                or data['before']['endpoints'][target] != dict(flow=1, state=2)):
            raise DriverInstallError('journal_invalid', '恢复目标或原始状态无效。')
    if 'after' in data:
        _validate_snapshot(data['after'])
    return data


@contextmanager
def _visibility_lock():
    import msvcrt
    path = _journal_file().with_suffix('.lock')
    _prepare_journal_directory(path)
    if path.exists():
        _ordinary(path)
        if path.stat().st_nlink != 1:
            raise DriverInstallError('journal_linked', '恢复锁文件存在链接。')
    with path.open('a+b') as stream:
        if stream.seek(0, 2) == 0:
            stream.write(b'0')
            stream.flush()
        stream.seek(0)
        try:
            msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError:
            raise DriverInstallError('capture_busy', '另一个声域端点配置正在进行。') from None
        try:
            yield
        finally:
            stream.seek(0)
            msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)


_FINISHED = {'restored', 'rolled_back', 'aborted_unmodified'}


def _check_install_recovery():
    old = _read_journal('install')
    if old and old['phase'] not in _FINISHED | {'completed', 'reboot_required'}:
        raise DriverInstallError('install_recovery_pending', '上次独立驱动安装尚未完整恢复，请保留记录并处理后重试。')


def _endpoint_id(row):
    value = row.get('id', row.get('endpoint_id'))
    if (not isinstance(value, str) or not 1 <= len(value) <= 4096 or any(ord(c) < 32 for c in value)
            or row.get('endpoint_id', value) != value):
        raise DriverInstallError('endpoint_identity', '音频端点 ID 无效或冲突。')
    return value


def _validate_snapshot(snapshot):
    keys = {f'{flow}:{role}' for flow in (0, 1) for role in (0, 1, 2)}
    if (not isinstance(snapshot, dict) or set(snapshot) != {'defaults', 'endpoints'}
            or not isinstance(snapshot['defaults'], dict) or set(snapshot['defaults']) != keys
            or any(v is not None and (not isinstance(v, str) or not v or len(v) > 4096
                or any(ord(c) < 32 for c in v)) for v in snapshot['defaults'].values())
            or not isinstance(snapshot['endpoints'], dict)):
        raise DriverInstallError('journal_snapshot_invalid', '恢复记录的六项角色或端点快照不完整。')
    for identifier, item in snapshot['endpoints'].items():
        _endpoint_id(dict(id=identifier))
        if (not isinstance(item, dict) or set(item) != {'flow', 'state'}
                or type(item['flow']) is not int or item['flow'] not in (0, 1)
                or type(item['state']) is not int or item['state'] not in (1, 2, 4, 8)):
            raise DriverInstallError('journal_snapshot_invalid', '恢复记录的端点方向或状态无效。')
    return snapshot


def _snapshot(audio):
    rows, defaults = audio.endpoints(state_mask=15), audio.defaults()
    keys = {f'{flow}:{role}' for flow in (0, 1) for role in (0, 1, 2)}
    if not isinstance(rows, list) or any(not isinstance(r, dict) for r in rows):
        raise DriverInstallError('endpoints_unknown', '无法读取 Windows 音频端点。')
    ids = [_endpoint_id(r) for r in rows]
    if len(ids) != len(set(ids)):
        raise DriverInstallError('duplicate_endpoints', '存在重复端点 ID，已停止修改。')
    if (not isinstance(defaults, dict) or set(defaults) != keys
            or any(v is not None and (not isinstance(v, str) or not v) for v in defaults.values())):
        raise DriverInstallError('defaults_unknown', '无法完整读取 Windows 六项默认音频角色。')
    states = {}
    for row in rows:
        flow, state = row.get('flow', row.get('endpoint_flow')), row.get('state', row.get('endpoint_state'))
        if (type(flow) is not int or flow not in (0, 1) or type(state) is not int or state not in (1, 2, 4, 8)
                or row.get('endpoint_flow', flow) != flow or row.get('endpoint_state', state) != state):
            raise DriverInstallError('endpoint_state_unknown', '音频端点方向或状态冲突。')
        states[_endpoint_id(row)] = dict(flow=flow, state=state)
    return dict(defaults=dict(defaults), endpoints=states), rows


def _capture_context(audio, identity):
    snapshot, rows = _snapshot(audio)
    candidates = [r for r in rows if driver_node(r, DESCRIPTOR) is not None]
    if len(candidates) != 1:
        raise DriverInstallError('capture_not_unique', '无法唯一确认声域捕获端点；不会按名称选择。')
    row = candidates[0]
    metadata, node = classify_metadata(row, DESCRIPTOR), driver_node(row, DESCRIPTOR)
    actual_instance = str(node.get('instance_id') or node.get('pnp_instance_id') or '')
    if (not metadata or metadata.get('route_status') != 'verified'
            or actual_instance.casefold() != identity['instance_id'].casefold()
            or snapshot['endpoints'][_endpoint_id(row)] not in (dict(flow=1, state=1), dict(flow=1, state=2))
            or not hardware_group(row)):
        raise DriverInstallError('capture_identity', '声域虚拟麦的实例、方向、KS 引用或状态未核验。')
    return snapshot, row, rows


def _capture_status(audio, identity):
    snapshot, row, _ = _capture_context(audio, identity)
    identifier, group = _endpoint_id(row), hardware_group(row)
    state = snapshot['endpoints'][identifier]['state']
    fields = dict(verified=True, driver_ready=True, audio_ready=False, instance_id=identity['instance_id'],
                  capture_endpoint_id=identifier, capture_state=state, hardware_group=group)
    if state == 2:
        return _result('capture_disabled', '声域驱动已就绪，但虚拟麦端点已禁用，可单独启用。', reason='capture_disabled', **fields)
    try:
        proof = _backend().probe_capture_audio_client(identifier)
        fmt, period = proof.get('format', {}), proof.get('period', {})
        if (proof.get('verified') is not True or proof.get('endpoint_id') != identifier
                or proof.get('scope') != 'shared_audio_client_readonly_preflight'
                or proof.get('stream_initialized') is not False or proof.get('captured_audio_verified') is not False
                or fmt.get('sample_rate') != 48000 or fmt.get('channels') != 2
                or fmt.get('encoding') not in ('pcm_integer', 'ieee_float')
                or type(period.get('minimum_hns')) is not int or type(period.get('default_hns')) is not int
                or not 0 < period['minimum_hns'] <= period['default_hns'] <= 10_000_000):
            raise DriverInstallError('capture_audio_proof_invalid', '声域虚拟麦音频接口验证结果不完整。')
        after, current, _ = _capture_context(audio, identity)
        if _endpoint_id(current) != identifier or after['endpoints'][identifier]['state'] != 1:
            raise DriverInstallError('capture_changed_during_probe', '音频检测期间声域虚拟麦状态发生变化。')
    except Exception as e:
        code = getattr(e, 'winerror', None)
        hresult = f'0x{code & 0xffffffff:08X}' if type(code) is int else None
        detail = ('（' + hresult + '）') if hresult else ''
        hint = ('Windows 拒绝访问声域虚拟麦音频接口，请重新检测或修复安装声域声卡。'
                if type(code) is int and code & 0xffffffff == 0x80070005 else
                '声域虚拟麦音频接口尚不可用，请重新检测或修复安装声域声卡。')
        return _result('audio_unavailable', hint + detail + ' 当前物理麦克风选择已保留。',
            reason='capture_audio_client_unavailable', hresult=hresult,
            operation=getattr(e, 'operation', None), audio_client_preflight=False, **fields)
    fields['audio_ready'] = True
    return _result('ready', '声域虚拟麦共享音频接口已通过检查，实际音频送达仍需捕获验证。',
        audio_client_preflight=proof,
        audio_sink=dict(kind=DESCRIPTOR.sink_kind, descriptor_id=DESCRIPTOR.descriptor_id,
                        capture_endpoint_id=identifier, hardware_group=group), **fields)


def capture_endpoint_status():
    try:
        _require_package()
        journal = _read_journal()
        if journal and journal['phase'] not in _FINISHED | {'applied'}:
            raise DriverInstallError('capture_recovery_pending', '上次端点配置尚未恢复，请先恢复原设置。')
        identity = verify_installed_driver_identity()
        return _capture_status(_audio(), identity)
    except Exception as e:
        return _error(e)


def has_capture_endpoint_backup():
    try:
        _require_package()
    except DriverInstallError:
        return False
    try:
        journal = _read_journal()
        return bool(journal and journal['phase'] not in _FINISHED)
    except Exception:
        return True  # Do not hide an invalid recovery record.


def _compensate_defaults(audio, before, allowed_ids):
    # Only undo promotion to an exact own endpoint. Never overwrite a third
    # device selected concurrently by a user, nor guess a missing old default.
    for key, original in before['defaults'].items():
        current, _ = _snapshot(audio)
        actual = current['defaults'][key]
        if actual == original:
            continue
        flow, role = map(int, key.split(':'))
        if actual not in allowed_ids or original is None or current['endpoints'].get(original) != dict(flow=flow, state=1):
            raise DriverInstallError('defaults_changed_concurrently', '默认音频出现无法归因的变化，未覆盖用户选择。')
        audio.set_default(original, role)
    if _snapshot(audio)[0]['defaults'] != before['defaults']:
        raise DriverInstallError('defaults_restore_readback', '六项默认角色读回与原设置不符。')


def _reconcile_installed_audio(audio, before, instance):
    """Keep a verified installed driver even when Windows audio choices change.

    This is completion of an installation, not an exact-state rollback. Plan
    all six roles first and only undo promotion to this instance's own capture
    when the original endpoint is still active. Re-read before each write;
    another selection, a missing endpoint or a previously empty role wins.
    Malformed snapshots/identities still raise instead of becoming warnings.
    """
    _validate_snapshot(before)
    current, rows = _snapshot(audio)
    own_ids = _own_endpoint_ids(rows, instance)
    plans, reasons, restored, restore_errors = {}, {}, [], []
    for key, original in before['defaults'].items():
        actual = current['defaults'][key]
        if actual == original:
            continue
        flow, role = map(int, key.split(':'))
        if actual not in own_ids:
            reasons[key] = 'current_selection_preserved'
        elif original is None:
            reasons[key] = 'original_default_absent'
        elif current['endpoints'].get(original) != dict(flow=flow, state=1):
            reasons[key] = 'original_endpoint_unavailable'
        else:
            plans[key] = (actual, original, flow, role)
    for key, (expected, original, flow, role) in plans.items():
        fresh, rows = _snapshot(audio)
        actual = fresh['defaults'][key]
        fresh_own = _own_endpoint_ids(rows, instance)
        if actual != expected:
            reasons[key] = 'selection_changed_before_restore'
            continue
        if expected not in fresh_own:
            reasons[key] = 'own_endpoint_changed'
            continue
        if fresh['endpoints'].get(original) != dict(flow=flow, state=1):
            reasons[key] = 'original_endpoint_unavailable'
            continue
        try:
            audio.set_default(original, role)
        except Exception as error:
            # A failure to restore a preference does not invalidate a driver
            # already proven ready. The following snapshot must still succeed.
            reasons[key] = 'default_restore_failed'
            restore_errors.append(dict(role=key, operation='set_default',
                error_type=type(error).__name__, detail=str(error)[:1024],
                winerror=getattr(error, 'winerror', None), hresult=getattr(error, 'hresult', None)))
        else:
            readback, _ = _snapshot(audio)
            if readback['defaults'][key] == original:
                restored.append(key)
            else:
                reasons[key] = 'selection_changed_after_restore'
    final, rows = _snapshot(audio)
    _own_endpoint_ids(rows, instance)  # Retain the strict capture-only check.
    changed = [key for key, original in before['defaults'].items()
               if final['defaults'][key] != original]
    endpoint_changes = [identifier for identifier, state in before['endpoints'].items()
                        if final['endpoints'].get(identifier) != state]
    warnings = [
        dict(role=key, reason=reasons.get(key, 'selection_changed_during_install'),
             original_endpoint=before['defaults'][key], current_endpoint=final['defaults'][key])
        for key in changed
    ]
    return final, dict(
        audio_configuration_required=bool(changed or endpoint_changes),
        preserved_changed_roles=changed, restored_default_roles=restored,
        changed_existing_endpoint_ids=endpoint_changes, audio_configuration_warnings=warnings,
        audio_restore_errors=restore_errors,
    )


def _restore_capture(audio, identity, journal, *, persist=None):
    if journal.get('instance_id', '').casefold() != identity['instance_id'].casefold():
        raise DriverInstallError('capture_identity_changed', '恢复记录的驱动实例已变化。')
    before = journal['before']
    _validate_snapshot(before)
    current, row, _ = _capture_context(audio, identity)
    target = _endpoint_id(row)
    if journal.get('endpoint_id') != target or before.get('endpoints', {}).get(target) != dict(flow=1, state=2):
        raise DriverInstallError('capture_journal_invalid', '恢复目标或原始禁用状态无效。')
    from .routing import restore_default_roles
    def validate_capture():
        fresh, selected, _ = _capture_context(audio, identity)
        if _endpoint_id(selected) != target:
            raise DriverInstallError('capture_identity_changed', '恢复期间声域端点身份已变化。')
    def save_recovery(value):
        journal['default_restore_recovery'] = value
        if persist is not None:
            persist(journal)
    try:
        restore_default_roles(audio, before['defaults'],
            {key: target for key in before['defaults'] if key.startswith('1:')},
            recovery=journal.get('default_restore_recovery'), save_recovery=save_recovery,
            before_write=validate_capture)
    except (OSError, ValueError) as error:
        raise DriverInstallError('capture_defaults_restore_incomplete',
            str(error) + ' 尚未禁用声域端点，恢复记录已保留。') from error
    current, selected, _ = _capture_context(audio, identity)
    if (_endpoint_id(selected) != target or target in current['defaults'].values()):
        raise DriverInstallError('capture_default_requires_selection',
            '声域仍被选为默认设备，请先选择可用的麦克风后再恢复；尚未禁用端点。')
    if current['endpoints'][target]['state'] == 1:
        audio.set_endpoint_visibility(target, False)
    after, _, _ = _capture_context(audio, identity)
    if after['endpoints'][target] != dict(flow=1, state=2) or target in after['defaults'].values():
        raise DriverInstallError('capture_restore_readback', '端点恢复未完全读回，已保留恢复记录。')
    journal['restore_preserved_default_roles'] = [key for key, original in before['defaults'].items()
                                                  if after['defaults'][key] != original]
    return after


def request_capture_endpoint_enable(capture_endpoint_id):
    try:
        _require_package()
        with _visibility_lock():
            identity, audio = verify_installed_driver_identity(), _audio()
            before, row, _ = _capture_context(audio, identity)
            target = _endpoint_id(row)
            if target != capture_endpoint_id:
                raise DriverInstallError('capture_identity_changed', '所选声域端点已变化，请重新检测。')
            if before['endpoints'][target]['state'] == 1:
                return _capture_status(audio, identity)
            old = _read_journal()
            if old and old['phase'] not in _FINISHED:
                raise DriverInstallError('capture_recovery_pending', '已有原设置备份，请先恢复；不会覆盖旧备份。')
            journal = dict(schema='voxmod-native-capture-v1', descriptor_id=DESCRIPTOR.descriptor_id,
                package_sha256=DESCRIPTOR.package_sha256, instance_id=identity['instance_id'],
                endpoint_id=target, before=before, phase='prepared')
            _save_journal(journal)
            attempted = False
            try:
                fresh_identity = verify_installed_driver_identity()
                fresh, selected, _ = _capture_context(audio, fresh_identity)
                if fresh_identity['instance_id'] != identity['instance_id'] or fresh != before or _endpoint_id(selected) != target:
                    raise DriverInstallError('capture_precondition_changed', '确认后硬件或默认设置已变化。')
                attempted = True
                audio.set_endpoint_visibility(target, True)
                import time
                for _ in range(8):
                    after, _, _ = _capture_context(audio, identity)
                    if after['endpoints'][target]['state'] == 1:
                        break
                    time.sleep(.05)
                _compensate_defaults(audio, before, {target})
                after, _, _ = _capture_context(audio, identity)
                expected = json.loads(json.dumps(before))
                expected['endpoints'][target]['state'] = 1
                if after != expected:
                    raise DriverInstallError('capture_side_effect', '虚拟麦启用未完全读回或影响了其他端点。')
                journal.update(phase='applied', after=after)
                _save_journal(journal)
                return _capture_status(audio, identity)
            except Exception as e:
                errors = []
                if attempted:
                    try:
                        journal['rollback_after'] = _restore_capture(audio, verify_installed_driver_identity(), journal,
                                                                    persist=_save_journal)
                    except Exception as recovery:
                        errors.append(str(recovery))
                journal.update(phase=('rollback_failed' if errors else 'rolled_back') if attempted else 'aborted_unmodified',
                               error=str(e), rollback_errors=errors)
                _save_journal(journal)
                return _result('blocked', '虚拟麦启用未完成。' + ('恢复未完成，请保留记录。' if errors else '已恢复原状态或尚未修改。'),
                    reason='capture_enable_failed', rolled_back=attempted and not errors, rollback_errors=errors, cause=str(e))
    except Exception as e:
        return _error(e)


def restore_capture_endpoint_visibility():
    try:
        _require_package()
        with _visibility_lock():
            journal = _read_journal()
            if not journal or journal['phase'] in _FINISHED:
                return _result('ready', '没有待恢复的声域端点设置。', noop=True)
            try:
                after = _restore_capture(_audio(), verify_installed_driver_identity(), journal, persist=_save_journal)
                journal.update(phase='restored', restored_after=after)
                _save_journal(journal)
                return _result('ready', '已恢复本软件启用的声域端点；你后来选择的音频设备已保留。',
                    restored=True, preserved_default_roles=journal.get('restore_preserved_default_roles', []))
            except Exception as e:
                journal.update(phase='restore_failed', restore_error=str(e))
                _save_journal(journal)
                return _error(e)
    except Exception as e:
        return _error(e)


def _own_endpoint_ids(rows, instance):
    result = set()
    for row in rows:
        # During upgrade, the endpoint may still expose the exact approved
        # previous version. Keep its default roles in the same ownership scope.
        node = driver_node(row, DESCRIPTOR)
        if node and (node.get('driver_version') not in
                     {d.driver_version for d in (DESCRIPTOR, *APPROVED_PREVIOUS_DESCRIPTORS)}
                     or str(node.get('class_guid', '')).casefold() != DESCRIPTOR.class_guid.casefold()):
            node = None
        if node and str(node.get('instance_id') or node.get('pnp_instance_id') or '').casefold() == instance.casefold():
            if row.get('flow', row.get('endpoint_flow')) != 1:
                raise DriverInstallError('unexpected_render_endpoint', '捕获专用驱动出现了未预期的播放端点。')
            result.add(_endpoint_id(row))
    return result


_MACHINE_FINISHED = {'completed', 'removed', 'rolled_back', 'aborted_unmodified'}


def _machine_read(backend, name):
    raw = backend.read_lifecycle_record(name)
    if raw is None:
        return None
    if not isinstance(raw, bytes) or not raw or len(raw) > 262144:
        raise DriverInstallError('lifecycle_record_invalid', '机器驱动记录无效，已停止操作并保留记录。')
    try:
        value = json.loads(raw.decode('utf-8'))
    except (ValueError, UnicodeError) as e:
        raise DriverInstallError('lifecycle_record_invalid', '机器驱动记录无法解析。') from e
    if not isinstance(value, dict) or value.get('schema') != 'voxmod-native-' + ('ownership' if name == 'ownership.json' else 'lifecycle') + '-v1':
        raise DriverInstallError('lifecycle_record_invalid', '机器驱动记录格式不符。')
    if (value.get('descriptor_id') != DESCRIPTOR.descriptor_id or value.get('hardware_id') != DESCRIPTOR.hardware_id
            or value.get('service') != DESCRIPTOR.service):
        raise DriverInstallError('lifecycle_identity_invalid', '机器记录不属于声域独立声卡。')
    if name == 'ownership.json':
        _instance(value.get('instance_id'))
        if (value.get('origin') != 'created_by_this_installer' or type(value.get('owned')) is not bool
                or not re.fullmatch('[a-f0-9]{64}', str(value.get('package_sha256', '')))):
            raise DriverInstallError('lifecycle_ownership_invalid', '机器驱动所有权凭据无效。')
        _version(value.get('driver_version'))
        _validate_snapshot(value.get('before'))
    else:
        if (value.get('action') not in ('install', 'uninstall', 'upgrade') or value.get('phase') not in
                _MACHINE_FINISHED | {'prepared', 'mutating', 'creating', 'reboot_required', 'recovery_required'}):
            raise DriverInstallError('lifecycle_record_invalid', '机器驱动事务阶段无效。')
        _validate_snapshot(value.get('before'))
        if value.get('instance_id') is not None:
            _instance(value['instance_id'])
        if 'cache_replacement' in value:
            _cache_previous(value)
    return value


def _machine_save(backend, name, value):
    raw = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode('utf-8')
    backend.write_lifecycle_record(name, raw)
    if _machine_read(backend, name) != value:
        raise DriverInstallError('lifecycle_record_readback', '机器驱动记录写入后核验失败。')


def _machine_record(action, before, **fields):
    import secrets
    value = dict(schema='voxmod-native-lifecycle-v1', descriptor_id=DESCRIPTOR.descriptor_id,
        hardware_id=DESCRIPTOR.hardware_id, service=DESCRIPTOR.service, action=action,
        phase='prepared', before=before, transaction_id=secrets.token_hex(16),
        target_package_sha256=DESCRIPTOR.package_sha256, target_driver_version=DESCRIPTOR.driver_version)
    value.update(fields)
    return value


def _check_machine_recovery(backend):
    previous = _machine_read(backend, 'lifecycle-transaction.json')
    if previous and previous['phase'] not in _MACHINE_FINISHED:
        raise DriverInstallError('lifecycle_recovery_pending', '上次声域驱动操作尚未完成，请先运行驱动恢复。')


def _write_ownership(backend, instance, before, *, descriptor=None):
    d = descriptor or DESCRIPTOR
    old = _machine_read(backend, 'ownership.json')
    if old and old.get('owned') and old['instance_id'].casefold() != instance.casefold():
        raise DriverInstallError('lifecycle_owner_conflict', '已有另一声域实例的机器凭据，未覆盖。')
    value = dict(schema='voxmod-native-ownership-v1', descriptor_id=d.descriptor_id,
        hardware_id=d.hardware_id, service=d.service, package_sha256=d.package_sha256,
        driver_version=d.driver_version, instance_id=instance, origin='created_by_this_installer',
        owned=True, before=old['before'] if old and old.get('owned') else before)
    _machine_save(backend, 'ownership.json', value)
    return value


def _same_version_replacement(previous):
    """One publisher-reviewed re-sign transition, never a general equal-version rule."""
    return (DESCRIPTOR.driver_version == previous.driver_version == '1.0.0.2'
            and DESCRIPTOR.package_sha256 == _RESIGNED_1002_TARGET
            and previous.package_sha256 == _REVIEWED_1002.package_sha256)


def _pinned_candidates():
    if not isinstance(APPROVED_PREVIOUS_DESCRIPTORS, tuple) or len(APPROVED_PREVIOUS_DESCRIPTORS) > 16:
        raise DriverInstallError('migration_allowlist_invalid', '驱动迁移许可表无效。')
    candidates = [DESCRIPTOR]
    seen = {(DESCRIPTOR.driver_version, DESCRIPTOR.package_sha256)}
    for item in APPROVED_PREVIOUS_DESCRIPTORS:
        _require_descriptor(item)
        key = (item.driver_version, item.package_sha256)
        if ((_version(item.driver_version) >= _version(DESCRIPTOR.driver_version) and not _same_version_replacement(item))
                or key in seen
                or any(getattr(item, k) != getattr(DESCRIPTOR, k) for k in
                    ('descriptor_id', 'hardware_id', 'service', 'class_guid', 'interface_guid', 'protocol_schema'))):
            raise DriverInstallError('migration_allowlist_invalid', '迁移许可表存在重复、未来版本或不同硬件身份。')
        if any(item.driver_version == value.driver_version for value in candidates) and not _same_version_replacement(item):
            raise DriverInstallError('migration_allowlist_invalid', '迁移许可表存在未核准的同版本包。')
        seen.add(key)
        candidates.append(item)
    return candidates


def _pinned_descriptor(row, *, package_sha256=None):
    candidates = _pinned_candidates()
    if package_sha256 is not None and (not isinstance(package_sha256, str)
            or not re.fullmatch('[a-f0-9]{64}', package_sha256)):
        raise DriverInstallError('migration_package_identity', '迁移包摘要格式无效。')
    matches = [item for item in candidates if item.driver_version == row.get('driver_version')]
    if package_sha256 is not None:
        matches = [item for item in matches if item.package_sha256 == package_sha256]
    if len(matches) != 1:
        raise DriverInstallError('unapproved_previous_driver', '此旧驱动版本未列入当前签名客户端的迁移许可表。')
    return matches[0]


def _bound_pinned_descriptor(backend, row):
    """Resolve same-version variants from actual fixed DriverStore bytes only."""
    candidates = [item for item in _pinned_candidates() if item.driver_version == row.get('driver_version')]
    if not candidates:
        raise DriverInstallError('unapproved_previous_driver', '当前驱动包未列入迁移许可表。')
    root = _ordinary(backend.driver_store_root(row.get('driver_inf')))
    matches = []
    for item in candidates:
        try:
            verify_package_bytes(root, exact_file_set=False, descriptor=item)
        except DriverInstallError as error:
            if error.reason not in ('package_size', 'package_hash'):
                raise
        else:
            matches.append(item)
    if len(matches) != 1:
        raise DriverInstallError('unapproved_previous_package', 'DriverStore 文件不符合唯一的已核准驱动包。')
    return matches[0]


_CACHE_PHASES = {'prepared', 'awaiting_service_stop', 'deleting', 'delete_reboot_required', 'deleted', 'restaging',
                 'completed', 'rollback_required', 'rolled_back'}
_CACHE_SERVICE_WAIT = {'cache_service_running', 'cache_service_unknown', 'cache_service_identity',
                       'cache_service_consumers'}


def _published_name(value):
    if not isinstance(value, str) or not re.fullmatch(r'oem[0-9]+\.inf', value, re.I):
        raise DriverInstallError('cache_published_identity', 'Windows 未返回可核验的声卡 OEM INF。')
    return value


def _cache_previous(machine):
    """Resolve only a publisher-pinned backup; records cannot introduce paths."""
    cache = machine.get('cache_replacement')
    if (not isinstance(cache, dict) or cache.get('schema') != 'voxmod-cache-replacement-v1'
            or machine.get('action') != 'install' or machine.get('original_instances') != []
            or not re.fullmatch('[a-f0-9]{32}', str(machine.get('transaction_id') or ''))
            or cache.get('transaction_id') != machine.get('transaction_id')
            or cache.get('phase') not in _CACHE_PHASES
            or machine.get('target_package_sha256') != DESCRIPTOR.package_sha256
            or machine.get('target_driver_version') != DESCRIPTOR.driver_version):
        raise DriverInstallError('cache_recovery_identity', '旧驱动库迁移记录不完整或与当前签名包不一致。')
    _published_name(cache.get('source_published_inf'))
    if cache.get('target_published_inf') is not None:
        _published_name(cache['target_published_inf'])
    matches = [value for value in _pinned_candidates()[1:]
               if value.package_sha256 == cache.get('source_package_sha256')
               and value.driver_version == cache.get('source_driver_version')]
    if len(matches) != 1:
        raise DriverInstallError('cache_recovery_identity', '旧缓存备份未命中当前客户端固定迁移许可表。')
    return matches[0]


def _cache_save(backend, machine, phase, **fields):
    machine['cache_replacement'].update(phase=phase, **fields)
    _machine_save(backend, 'lifecycle-transaction.json', machine)


def _cache_no_consumers(backend, published):
    consumers = backend.published_inf_consumers(_published_name(published))
    if not isinstance(consumers, list):
        raise DriverInstallError('cache_consumer_enumeration', '无法完整确认旧声卡驱动的使用状态。')
    if consumers:
        raise DriverInstallError('cache_package_in_use',
            '旧声卡驱动仍被设备使用，已保留原驱动；本次不会强制删除已绑定的驱动包。')


def _cache_verify_old(backend, published, expected_root, old):
    actual = backend.published_package_root(_published_name(published))
    if actual is None or _ordinary(actual) != _ordinary(expected_root):
        raise DriverInstallError('cache_store_changed', 'Windows 返回的旧驱动库位置已变化，未删除。')
    _verify_package_scope(backend, actual, 'driverstore', descriptor=old)
    _cache_no_consumers(backend, published)
    return actual


def _cache_service_check(backend, old_root):
    """Read-only guard; an unused OEM INF does not prove its service is idle."""
    evidence = {}
    try:
        snapshot = backend.driver_service_snapshot()
        if not isinstance(snapshot, dict) or snapshot.get('service') != 'VoxModAudio':
            raise ValueError('Invalid fixed-service snapshot')
        # Bound support data only; no stored snapshot authorizes later deletion.
        for key in ('service', 'exists', 'registry_absent', 'state', 'service_type',
                    'scm_service_type', 'registry_service_type', 'scm_image_path', 'registry_image_path'):
            value = snapshot.get(key)
            if type(value) in (bool, int) or isinstance(value, str) and len(value) <= 32768:
                evidence[key] = value
        consumers = backend.driver_service_consumers()
        if (not isinstance(consumers, list) or len(consumers) > 16384
                or any(not isinstance(value, str) or not value or len(value) > 4096 for value in consumers)):
            raise ValueError('Invalid fixed-service consumer enumeration')
        evidence['consumer_count'] = len(consumers)
        if consumers:
            evidence['consumer_sample'] = [value[:512] for value in consumers[:8]]
            raise DriverInstallError('cache_service_consumers',
                '仍有设备引用声域驱动服务，已保留旧驱动库和恢复事务；不会强制清理。')
        if snapshot.get('exists') is False and snapshot.get('registry_absent') is True:
            return evidence
        if (snapshot.get('exists') is not True or type(snapshot.get('state')) is not int
                or snapshot['state'] not in range(1, 8)):
            raise ValueError('Unknown fixed-service state')
        if any(type(snapshot.get(key)) is not int or snapshot[key] != 1
               for key in ('service_type', 'scm_service_type', 'registry_service_type')):
            raise DriverInstallError('cache_service_identity',
                '声域服务类型与独立内核驱动不一致，已保留旧驱动库和恢复事务。')
        scm = _ordinary(snapshot.get('scm_image_path'))
        registry = _ordinary(snapshot.get('registry_image_path'))
        if os.path.normcase(str(scm)) != os.path.normcase(str(registry)):
            raise DriverInstallError('cache_service_identity',
                '声域服务与注册表的驱动路径不一致，已保留旧驱动库和恢复事务。')
        store = _ordinary(Path(backend.system_directory()) / 'DriverStore' / 'FileRepository')
        if scm.name.casefold() != 'voxmodaudio.sys' or not scm.parent.is_relative_to(store):
            raise DriverInstallError('cache_service_identity', '声域服务路径不属于固定驱动库，未删除任何包。')
        is_old = old_root is not None and os.path.normcase(str(scm.parent)) == os.path.normcase(str(_ordinary(old_root)))
        candidates = _pinned_candidates() if is_old else (DESCRIPTOR,)
        matched = []
        for candidate in candidates:
            try:
                verify_package_bytes(scm.parent, exact_file_set=False, descriptor=candidate)
            except DriverInstallError as error:
                if error.reason not in ('package_size', 'package_hash'):
                    raise
            else:
                matched.append(candidate)
        if len(matched) != 1:
            raise DriverInstallError('cache_service_identity',
                '声域服务未指向已核验的旧包或当前目标包，已保留驱动库和恢复事务。')
        _verify_package_scope(backend, scm.parent, 'driverstore', descriptor=matched[0])
        if snapshot['state'] != 1:  # Only SERVICE_STOPPED authorizes cleanup.
            raise DriverInstallError('cache_service_running',
                '声域驱动服务尚未停止，已保留旧驱动包和安装事务。请保存工作并重启 Windows，再继续安装。')
        return evidence
    except DriverInstallError as error:
        if error.reason in _CACHE_SERVICE_WAIT:
            error.service_snapshot = evidence
            raise
        cause = error
    except Exception as error:
        cause = error
    blocked = DriverInstallError('cache_service_unknown',
        '无法可靠确认声域驱动服务已停止，未删除旧驱动包；安装事务已保留，请将记录交给技术支持。',
        winerror=getattr(cause, 'winerror', None))
    blocked.operation = getattr(cause, 'operation', None)
    blocked.service_snapshot = evidence
    raise blocked from cause


def _cache_wait_for_service(backend, machine, error):
    _cache_save(backend, machine, 'awaiting_service_stop',
        waiting_reason=error.reason, service_snapshot=getattr(error, 'service_snapshot', {}),
        service_query_winerror=getattr(error, 'winerror', None))


def _cache_wait_result(error, machine, **fields):
    status = 'reboot_required' if error.reason == 'cache_service_running' else 'blocked'
    return _result(status, str(error), reason=error.reason,
        winerror=getattr(error, 'winerror', None), operation=getattr(error, 'operation', None),
        service_snapshot=getattr(error, 'service_snapshot', {}),
        cache_replacement=copy.deepcopy(machine['cache_replacement']), **fields)


def _cache_restore_previous(backend, machine, events):
    """Restore an unreferenced cache or retain an already verified new cache.

    Never remove a device or a new package to perform rollback. A package
    returned by Windows is verified against old/current pins before recording
    either result. A bound new target always stops this recovery path.
    """
    old = _cache_previous(machine)
    cache = machine['cache_replacement']
    if backend.enumerate_devices():
        raise DriverInstallError('cache_recovery_device_present',
            '迁移期间出现声卡设备，已保留当前驱动；不会为恢复旧缓存删除或解绑设备。')
    backup = backend.protected_package_backup(machine['transaction_id'], old)
    _verify_package_scope(backend, backup, 'protected_backup', descriptor=old, exact_file_set=True)
    source = backend.published_package_root(cache['source_published_inf'])
    if source is not None:
        try:
            verify_package_bytes(source, exact_file_set=False, descriptor=old)
        except DriverInstallError as error:
            if error.reason not in ('package_size', 'package_hash'):
                raise
            _verify_package_scope(backend, source, 'driverstore')
            _cache_no_consumers(backend, cache['source_published_inf'])
            _cache_save(backend, machine, 'completed',
                        target_published_inf=cache['source_published_inf'], restored_previous=False)
            return 'completed'
        _verify_package_scope(backend, source, 'driverstore', descriptor=old)
        _cache_no_consumers(backend, cache['source_published_inf'])
        _cache_save(backend, machine, 'rolled_back', restored_previous=True)
        return 'rolled_back'
    # Check a known new target before attempting to restore anything. There
    # is no deletion here even if a concurrent consumer has appeared.
    target = cache.get('target_published_inf')
    if target is not None:
        actual = backend.published_package_root(target)
        if actual is not None:
            _verify_package_scope(backend, actual, 'driverstore')
            _cache_no_consumers(backend, target)
            _cache_save(backend, machine, 'completed', restored_previous=False)
            return 'completed'
    event = backend.stage_package(backup)
    events.append(dict(operation='restore_unreferenced_old_cache', **event))
    if event.get('returncode') == 3010:
        _cache_save(backend, machine, 'rollback_required', rollback_reboot_required=True)
        raise DriverInstallError('cache_migration_reboot', '旧声卡缓存恢复需要重启，已保留恢复记录。')
    if event.get('returncode') not in (0, 259):
        raise DriverInstallError('cache_restore_failed', 'Windows 未完成旧声卡缓存恢复。',
                                 winerror=event.get('returncode'))
    published = _published_name(event.get('published_inf'))
    actual = backend.staged_package_root(backup)
    # A previous interrupted stage can have committed the current package
    # under the same INF. Keep that valid package; never replace it blindly.
    try:
        verify_package_bytes(actual, exact_file_set=False, descriptor=old)
    except DriverInstallError as error:
        if error.reason not in ('package_size', 'package_hash'):
            raise
        _verify_package_scope(backend, actual, 'driverstore')
        _cache_no_consumers(backend, published)
        _cache_save(backend, machine, 'completed', target_published_inf=published, restored_previous=False)
        return 'completed'
    _verify_package_scope(backend, actual, 'driverstore', descriptor=old)
    _cache_no_consumers(backend, published)
    _cache_save(backend, machine, 'rolled_back', restored_previous=True, restored_published_inf=published)
    return 'rolled_back'


def _stage_install_package(backend, protected, machine, events):
    """Stage current bytes; migrate one exact unused old cache if necessary."""
    event = backend.stage_package(protected)
    events.append(dict(operation='stage_fixed_package', **event))
    if event.get('returncode') not in (0, 259, 3010):
        raise DriverInstallError('stage_failed', 'Windows 拒绝暂存声域驱动。',
                                 winerror=event.get('returncode'))
    actual = backend.staged_package_root(protected)
    try:
        _verify_package_scope(backend, actual, 'driverstore')
        return event
    except DriverInstallError as original:
        if original.reason not in ('package_size', 'package_hash'):
            raise
        matched = []
        for old in _pinned_candidates()[1:]:
            try:
                verify_package_bytes(actual, exact_file_set=False, descriptor=old)
            except DriverInstallError as mismatch:
                if mismatch.reason not in ('package_size', 'package_hash'):
                    raise
            else:
                matched.append(old)
        if len(matched) != 1:
            raise original
    old = matched[0]
    published = _published_name(event.get('published_inf'))
    # The supported cache-only transition has no existing own devnode.
    # Bound migrations stay on the separate protected upgrade transaction.
    if machine.get('original_instances') != [] or backend.enumerate_devices():
        raise DriverInstallError('cache_package_in_use',
            '旧声卡驱动仍与设备关联，已保留当前驱动；不能按无引用缓存自动替换。')
    _cache_verify_old(backend, published, actual, old)
    backup = backend.protect_package_backup(machine['transaction_id'], published, old)
    _verify_package_scope(backend, backup, 'protected_backup', descriptor=old, exact_file_set=True)
    machine['cache_replacement'] = dict(
        schema='voxmod-cache-replacement-v1', transaction_id=machine['transaction_id'],
        phase='prepared', source_published_inf=published,
        source_driver_version=old.driver_version, source_package_sha256=old.package_sha256)
    _cache_save(backend, machine, 'prepared')
    try:
        # Recheck the actual OEM mapping, every byte, trust and all PnP
        # consumers after the durable protected backup and before deletion.
        if backend.enumerate_devices():
            raise DriverInstallError('cache_store_changed', '备份后出现声卡设备，未删除旧缓存。')
        _cache_verify_old(backend, published, actual, old)
        _verify_package_scope(backend, protected, 'protected_stage', exact_file_set=True)
        _cache_service_check(backend, actual)
        _cache_save(backend, machine, 'deleting')
        deleted = backend.delete_unreferenced_package(published)
        events.append(dict(operation='delete_exact_unreferenced_cache', published_inf=published, **deleted))
        if deleted.get('returncode') == 3010:
            _cache_save(backend, machine, 'delete_reboot_required')
            raise DriverInstallError('cache_migration_reboot', '旧声卡缓存替换需要重启，已保留恢复记录。')
        if deleted.get('returncode') != 0 or backend.published_package_root(published) is not None:
            raise DriverInstallError('cache_delete_readback', '旧声卡缓存删除未读回确认，未创建新设备。')
        _cache_save(backend, machine, 'deleted')
        if backend.enumerate_devices():
            raise DriverInstallError('cache_store_changed', '旧缓存移除后出现声卡设备，已停止后续安装。')
        _verify_package_scope(backend, protected, 'protected_stage', exact_file_set=True)
        _cache_save(backend, machine, 'restaging')
        event = backend.stage_package(protected)
        events.append(dict(operation='stage_current_after_cache_migration', **event))
        if event.get('returncode') == 3010:
            _cache_save(backend, machine, 'restaging',
                        target_published_inf=_published_name(event.get('published_inf')))
            raise DriverInstallError('cache_migration_reboot', '新版声卡缓存暂存需要重启，已保留恢复记录。')
        if event.get('returncode') not in (0, 259):
            raise DriverInstallError('cache_current_stage_failed', 'Windows 未完成新版声卡缓存暂存。',
                                     winerror=event.get('returncode'))
        target = _published_name(event.get('published_inf'))
        _cache_save(backend, machine, 'restaging', target_published_inf=target)
        installed = backend.staged_package_root(protected)
        _verify_package_scope(backend, installed, 'driverstore')
        if backend.enumerate_devices():
            raise DriverInstallError('cache_store_changed', '新版缓存暂存后出现声卡设备，已停止后续安装。')
        _cache_save(backend, machine, 'completed', target_published_inf=target,
                    restored_previous=False)
        return dict(event, migrated_previous_package_sha256=old.package_sha256)
    except Exception as error:
        if getattr(error, 'reason', '') in _CACHE_SERVICE_WAIT:
            _cache_wait_for_service(backend, machine, error)
            raise
        if getattr(error, 'reason', '') == 'cache_migration_reboot':
            raise
        try:
            _cache_restore_previous(backend, machine, events)
        except Exception as recovery:
            error.cache_replacement_error = str(recovery)
            try:
                _cache_save(backend, machine, 'rollback_required', recovery_error=str(recovery))
            except Exception:
                pass
        raise


def _recover_cache_without_device(backend, machine):
    """Close only cache-stage interruption; never infer a created device."""
    cache = machine.get('cache_replacement')
    _cache_previous(machine)
    if machine.get('instance_id') is not None or backend.enumerate_devices():
        raise DriverInstallError('cache_recovery_device_present',
            '缓存迁移已有设备实例，已保留现场；不会删除设备或回退已绑定新版。')
    if cache['phase'] == 'awaiting_service_stop':
        # Do not close the old transaction while the service is still active
        # or unknown. After a fresh safe readback, close the unmodified cache
        # transaction; the install entry then repeats the entire pinned stage,
        # backup, consumer and service checks before any new deletion.
        try:
            source = backend.published_package_root(cache['source_published_inf'])
            _cache_service_check(backend, source)
        except DriverInstallError as error:
            if error.reason in _CACHE_SERVICE_WAIT:
                _cache_wait_for_service(backend, machine, error)
            raise
    events = []
    _cache_restore_previous(backend, machine, events)
    current, result = _reconcile_installed_audio(_audio(), machine['before'], '')
    if backend.enumerate_devices():
        raise DriverInstallError('cache_recovery_device_present', '缓存恢复期间出现设备，已保留事务记录。')
    machine.update(phase='rolled_back', after=current, cache_recovery_operations=events, **result)
    _machine_save(backend, 'lifecycle-transaction.json', machine)
    local = _read_journal('install')
    if (local and local.get('package_sha256') == DESCRIPTOR.package_sha256
            and local.get('before') == machine['before'] and local.get('original_instances') == []
            and not local.get('created_instance_id')):
        local.update(phase='rolled_back', after=current, **result)
        _save_journal(local, 'install')
    return _result('recovered', '旧驱动库迁移记录已恢复，可以继续安装声域声卡。',
        recovered=True, rolled_back=True, cache_replacement=copy.deepcopy(cache), **result)


def _rejected_signature_source(row, descriptor):
    return (_same_version_replacement(descriptor) and row.get('present') is True
            and row.get('started') is False and type(row.get('problem_code')) is int
            and row['problem_code'] == 52)


def _owned_identity(backend, *, allow_rejected_signature=False):
    rows = backend.enumerate_devices()
    if len(rows) != 1:
        raise DriverInstallError('owned_instance_not_unique', '声域实例缺失或不唯一，未执行破坏性操作。')
    row, owner = rows[0], _machine_read(backend, 'ownership.json')
    if not owner or owner.get('owned') is not True or owner['instance_id'].casefold() != row['instance_id'].casefold():
        raise DriverInstallError('owned_instance_not_proven', '没有本安装器创建此实例的受保护机器凭据，已保留设备。')
    d = _pinned_descriptor(row, package_sha256=owner['package_sha256'])
    if owner['package_sha256'] != d.package_sha256 or owner['driver_version'] != d.driver_version:
        raise DriverInstallError('owned_package_changed', '设备版本与机器所有权凭据不符。')
    proof = _installed_identity(backend, row, descriptor=d)
    if allow_rejected_signature and _rejected_signature_source(row, d):
        # Code52 may prevent registration of any control interface. The exact
        # owned node, DriverStore triad, CAT and service binary were all checked
        # above; no control IOCTL, enable or generic identity fallback occurs.
        proof['signature_rejected_predecessor'] = True
    else:
        proof['interface_path'] = _interface(backend, row['instance_id'], allow_inactive=True)
    return row, owner, d, proof


def _uninstall_default_plan(audio, owner, own_ids):
    current, _ = _snapshot(audio)
    plan = {}
    for role, selected in current['defaults'].items():
        if selected not in own_ids:
            continue  # Preserve a later user selection of another device.
        flow = int(role.split(':')[0])
        original = owner['before']['defaults'][role]
        if original in own_ids or original is None or current['endpoints'].get(original) != dict(flow=flow, state=1):
            raise DriverInstallError('uninstall_default_requires_selection',
                '当前默认麦克风仍是声域，原麦克风不可用；请先选择一个可用物理麦克风后重试卸载。')
        plan[role] = dict(from_endpoint=selected, to_endpoint=original)
    return current, plan


def _apply_uninstall_defaults(audio, plan):
    for role, item in plan.items():
        current, _ = _snapshot(audio)
        actual = current['defaults'][role]
        if actual != item['from_endpoint']:
            continue  # A later user selection wins, including during retries.
        flow, index = map(int, role.split(':'))
        if current['endpoints'].get(item['to_endpoint']) != dict(flow=flow, state=1):
            raise DriverInstallError('uninstall_default_requires_selection', '原默认设备已断开，请先选择可用设备。')
        audio.set_default(item['to_endpoint'], index)
        if _snapshot(audio)[0]['defaults'][role] != item['to_endpoint']:
            raise DriverInstallError('uninstall_default_readback', '卸载前默认设备恢复未读回，未移除驱动。')


def _finish_uninstall(backend, audio, journal, owner, d):
    instance = journal['instance_id']
    if any(r['instance_id'].casefold() == instance.casefold() for r in backend.enumerate_devices()):
        raise DriverInstallError('uninstall_node_remaining', 'Windows 尚未移除声域实例，已保留恢复记录。')
    snapshot, rows = _snapshot(audio)
    if _own_endpoint_ids(rows, instance):
        raise DriverInstallError('uninstall_endpoint_remaining', '声域音频端点尚未消失，不能标记卸载完成。')
    if any(snapshot['defaults'][k] in set(journal.get('own_endpoint_ids', [])) for k in snapshot['defaults']):
        raise DriverInstallError('uninstall_defaults_remaining', '默认角色仍指向已移除的声域端点，请重新选择默认设备。')
    # Never force removal from DriverStore. Another binding racing our consumer
    # scan is refused by Windows SetupUninstallOEMInfW itself.
    retained, cleanup_error = True, None
    published = journal['published_inf']
    try:
        if not backend.published_inf_consumers(published):
            root = _ordinary(backend.driver_store_root(published))
            verify_package_bytes(root, exact_file_set=False, descriptor=d)
            _catalog(backend, root, descriptor=d)
            outcome = backend.delete_unreferenced_package(published)
            retained = outcome.get('package_deleted') is not True
    except Exception as e:
        cleanup_error = str(e)
    owner = dict(owner, owned=False)
    _machine_save(backend, 'ownership.json', owner)
    journal.update(phase='removed', driverstore_package_retained=retained, cleanup_error=cleanup_error)
    _machine_save(backend, 'lifecycle-transaction.json', journal)
    return _result('uninstalled', '声域独立声卡已移除，用户后续选择的音频设备已保留。',
        removed=True, driverstore_package_retained=retained, cleanup_error=cleanup_error)


def _uninstall_locked(backend, *, recovery=None):
    if recovery is None:
        _check_machine_recovery(backend)
        row, owner, d, proof = _owned_identity(backend)
        audio = _audio()
        _, rows = _snapshot(audio)
        own_ids = _own_endpoint_ids(rows, row['instance_id'])
        before, plan = _uninstall_default_plan(audio, owner, own_ids)
        journal = _machine_record('uninstall', before, instance_id=row['instance_id'],
            source_package_sha256=d.package_sha256, source_driver_version=d.driver_version,
            published_inf=row['driver_inf'], expected_row=row, own_endpoint_ids=sorted(own_ids), defaults_plan=plan)
        _machine_save(backend, 'lifecycle-transaction.json', journal)
    else:
        journal, audio = recovery, _audio()
        owner = _machine_read(backend, 'ownership.json')
        if not owner or owner['instance_id'].casefold() != journal['instance_id'].casefold():
            raise DriverInstallError('recovery_owner_changed', '卸载恢复凭据已变化。')
        d = _pinned_descriptor(dict(driver_version=journal['source_driver_version']),
                               package_sha256=journal['source_package_sha256'])
        if d.package_sha256 != journal['source_package_sha256']:
            raise DriverInstallError('recovery_package_changed', '卸载恢复包未在签名客户端中固定。')
        remaining = backend.enumerate_devices()
        if not remaining:
            return _finish_uninstall(backend, audio, journal, owner, d)
        row, checked_owner, checked_d, proof = _owned_identity(backend)
        if row != journal['expected_row'] or checked_owner != owner or checked_d != d:
            raise DriverInstallError('recovery_instance_changed', '卸载恢复时实例已变化，未继续删除。')
    if backend.enumerate_devices() != [row]:
        raise DriverInstallError('uninstall_precondition_changed', '卸载确认后实例发生变化。')
    _apply_uninstall_defaults(audio, journal['defaults_plan'])
    # Revalidate the exact same PnP control interface and package after any
    # audio-preference writes and immediately before the backend removes it.
    fresh_row, fresh_owner, fresh_d, fresh_proof = _owned_identity(backend)
    if fresh_row != row or fresh_owner != owner or fresh_d != d or fresh_proof != proof:
        raise DriverInstallError('uninstall_precondition_changed', '卸载前驱动身份发生变化。')
    journal['phase'] = 'mutating'
    _machine_save(backend, 'lifecycle-transaction.json', journal)
    try:
        event = backend.remove_owned_device(row['instance_id'], row)
    except Exception:
        # A native call can report failure after completing removal. Only an
        # actual absent-node/absent-endpoint readback may finish the journal.
        if not backend.enumerate_devices():
            return _finish_uninstall(backend, audio, journal, owner, d)
        raise
    if event.get('returncode') == 3010:
        journal['phase'] = 'reboot_required'
        _machine_save(backend, 'lifecycle-transaction.json', journal)
        return _result('reboot_required', 'Windows 要求重启后完成独立声卡卸载；尚未标记完成。', reason='uninstall_reboot')
    if event.get('returncode') != 0:
        raise DriverInstallError('uninstall_failed', 'Windows 未完成独立声卡移除。')
    return _finish_uninstall(backend, audio, journal, owner, d)


def uninstall_driver():
    """Explicit, locked removal of this installer's proven product instance."""
    try:
        _require_package()
        backend = _backend()
        if not backend.is_admin():
            raise DriverInstallError('administrator_required', '卸载独立声卡需要管理员批准。')
        with backend.installation_lock():
            if not backend.enumerate_devices():
                _check_machine_recovery(backend)
                return _result('uninstalled', '没有声域独立声卡实例，未修改其他设备。', removed=False, noop=True)
            return _uninstall_locked(backend)
    except Exception as e:
        return _error(e)


def _upgrade_audio_compensation(audio, before, own_ids, instance):
    """Undo only an automatic promotion to our own capture endpoint.

    A later third-device selection is retained. Endpoint IDs can change across
    driver versions, so removal/reappearance of our old endpoint is expected.
    """
    current, rows = _snapshot(audio)
    new_own = _own_endpoint_ids(rows, instance)
    changed = []
    for role, original in before['defaults'].items():
        actual = current['defaults'][role]
        if actual == original:
            continue
        if original in own_ids:
            # Keep Windows' new own endpoint or any later user selection.
            changed.append(role)
            continue
        flow, index = map(int, role.split(':'))
        if actual in new_own and original is not None and current['endpoints'].get(original) == dict(flow=flow, state=1):
            audio.set_default(original, index)
            if _snapshot(audio)[0]['defaults'][role] != original:
                raise DriverInstallError('upgrade_default_readback', '升级后的默认设备补偿未读回。')
        else:
            changed.append(role)  # Never overwrite a later user choice.
    return dict(audio_configuration_required=bool(changed), preserved_changed_roles=changed)


def _upgrade_final_readback(backend, audio, journal):
    rows = backend.enumerate_devices()
    if len(rows) != 1 or rows[0]['instance_id'].casefold() != journal['instance_id'].casefold():
        raise DriverInstallError('upgrade_instance_changed', '升级后设备实例不唯一或已改变。')
    proof = _installed_identity(backend, rows[0])
    if (rows[0].get('present') is not True or rows[0].get('started') is not True or rows[0].get('problem_code') != 0):
        if type(rows[0].get('problem_code')) is int and rows[0]['problem_code'] == 37:
            status = _inspect(backend)
            if status.get('reason') == 'device_not_started' and status.get('device_problem_code') == 37:
                raise _driver_status_error(status)
        raise DriverInstallError('upgrade_not_started', '新驱动尚未正常启动。')
    proof['interface_path'] = _interface(backend, journal['instance_id'])
    audio_result = _upgrade_audio_compensation(audio, journal['before'], set(journal['own_endpoint_ids']), journal['instance_id'])
    _write_ownership(backend, journal['instance_id'], journal['before'])
    journal.update(phase='completed', **audio_result)
    _machine_save(backend, 'lifecycle-transaction.json', journal)
    return _result('ready', '声域独立声卡升级完成；当前端点仍需客户端检测及实际收音验证。',
        verified=True, driver_ready=True, upgraded=True, identity=proof, **audio_result)


def _code37_rollback_interface(backend, journal, row, old):
    """An initialization failure may precede Feed registration; never infer ownership."""
    interfaces = backend.registered_interfaces(include_nonpresent=True)
    if not isinstance(interfaces, list) or any(not isinstance(value, dict) for value in interfaces):
        raise DriverInstallError('interface_identity', '无法完整读取声域控制接口，未恢复绑定。')
    if interfaces:
        if len(interfaces) != 1:
            raise DriverInstallError('interface_not_unique', '存在多个或陌生控制接口，未恢复绑定。')
        return _interface_rows(interfaces, row['instance_id'], allow_inactive=True)
    saved = _machine_read(backend, 'lifecycle-transaction.json')
    keys = ('transaction_id', 'action', 'instance_id', 'source_package_sha256',
            'source_driver_version', 'source_published_inf', 'target_package_sha256',
            'target_driver_version', 'expected_row')
    if (not saved or saved.get('action') != 'upgrade'
            or saved.get('phase') not in {'mutating', 'reboot_required', 'recovery_required'}
            or not re.fullmatch('[a-f0-9]{32}', str(saved.get('transaction_id') or ''))
            or any(saved.get(key) != journal.get(key) for key in keys)
            or saved.get('target_package_sha256') != DESCRIPTOR.package_sha256
            or saved.get('target_driver_version') != DESCRIPTOR.driver_version):
        raise DriverInstallError('upgrade_recovery_transaction_changed', '声卡恢复事务未通过核验，未恢复绑定。')
    owner = _machine_read(backend, 'ownership.json')
    expected = saved.get('expected_row')
    if (not owner or owner.get('owned') is not True
            or owner['instance_id'].casefold() != row['instance_id'].casefold()
            or owner.get('package_sha256') != old.package_sha256
            or owner.get('driver_version') != old.driver_version
            or not isinstance(expected, dict)
            or expected.get('instance_id', '').casefold() != row['instance_id'].casefold()
            or expected.get('driver_inf') != saved.get('source_published_inf')):
        raise DriverInstallError('upgrade_recovery_owner_changed', '旧声卡所有权凭据已变化，未恢复绑定。')
    _matching_row(expected, descriptor=old)
    # No device or package removal occurs. These extra checks are required only
    # for the exceptional zero-interface route, immediately before exact binding.
    consumers = backend.driver_service_consumers()
    own = row['instance_id'].casefold()
    if (not isinstance(consumers, list) or len(consumers) != 1
            or not isinstance(consumers[0], str) or consumers[0].casefold() != own):
        raise DriverInstallError('upgrade_recovery_service_consumers', '声域服务使用者不唯一，未恢复绑定。')
    for published in {row['driver_inf'], saved['source_published_inf']}:
        users = backend.published_inf_consumers(_published_name(published))
        if (not isinstance(users, list) or len(users) > 1
                or any(not isinstance(value, str) or value.casefold() != own for value in users)):
            raise DriverInstallError('upgrade_recovery_package_consumers', '驱动包存在其他设备使用者，未恢复绑定。')
    state = backend.driver_service_snapshot()
    if (not isinstance(state, dict) or state.get('service') != 'VoxModAudio'
            or state.get('exists') is not True
            or type(state.get('state')) is not int or state['state'] != 1
            or any(type(state.get(key)) is not int or state[key] != 1
                   for key in ('service_type', 'scm_service_type', 'registry_service_type'))):
        raise DriverInstallError('upgrade_recovery_service_state', '声域驱动服务尚未确认停止，已保留恢复事务。')
    target = _ordinary(backend.driver_store_root(row['driver_inf']) / 'VoxModAudio.sys')
    if any(os.path.normcase(str(_ordinary(state.get(key)))) != os.path.normcase(str(target))
           for key in ('scm_image_path', 'registry_image_path')):
        raise DriverInstallError('service_binary_identity', '服务路径与已核验目标驱动不同，未恢复绑定。')
    if backend.enumerate_devices() != [row] or backend.registered_interfaces(include_nonpresent=True) != []:
        raise DriverInstallError('upgrade_recovery_instance_changed', '恢复检查期间设备或控制接口已变化。')
    _installed_identity(backend, row)
    return None


def _rollback_upgrade(backend, audio, journal):
    old = _pinned_descriptor(dict(driver_version=journal['source_driver_version']),
                             package_sha256=journal['source_package_sha256'])
    if old.package_sha256 != journal['source_package_sha256'] or old == DESCRIPTOR:
        raise DriverInstallError('upgrade_recovery_package_invalid', '旧驱动恢复包未在当前客户端中固定。')
    old_root = _ordinary(backend.driver_store_root(journal['source_published_inf']))
    verify_package_bytes(old_root, exact_file_set=False, descriptor=old)
    _catalog(backend, old_root, descriptor=old)
    rows = backend.enumerate_devices()
    if len(rows) != 1 or rows[0]['instance_id'].casefold() != journal['instance_id'].casefold():
        raise DriverInstallError('upgrade_recovery_instance_changed', '恢复时设备实例已变化，未覆盖。')
    actual = _bound_pinned_descriptor(backend, rows[0])
    _installed_identity(backend, rows[0], descriptor=actual)
    rejected_target = (_same_version_replacement(old) and actual == DESCRIPTOR
                       and rows[0].get('present') is True and rows[0].get('started') is False
                       and rows[0].get('problem_code') == 52)
    initialization_failed = (actual == DESCRIPTOR and rows[0].get('present') is True
                             and rows[0].get('started') is False
                             and type(rows[0].get('problem_code')) is int
                             and rows[0]['problem_code'] == 37)
    if initialization_failed:
        _code37_rollback_interface(backend, journal, rows[0], old)
    elif not (_rejected_signature_source(rows[0], actual) or rejected_target):
        _interface(backend, journal['instance_id'], allow_inactive=True)
    if actual != old:
        event = backend.bind_package_to_instance(old_root, journal['instance_id'], rows[0], target_descriptor=old)
        if event.get('returncode') == 3010:
            journal.update(phase='reboot_required', rollback_waiting_for_reboot=True)
            _machine_save(backend, 'lifecycle-transaction.json', journal)
            return _result('reboot_required', '旧声卡驱动恢复需重启；已保留恢复记录。', reason='upgrade_rollback_reboot')
        if event.get('returncode') != 0:
            raise DriverInstallError('upgrade_rollback_failed', 'Windows 未完成旧声卡驱动恢复。')
    final = backend.enumerate_devices()
    if len(final) != 1 or final[0]['instance_id'].casefold() != journal['instance_id'].casefold():
        raise DriverInstallError('upgrade_rollback_readback', '恢复后声域实例读回不符。')
    _installed_identity(backend, final[0], descriptor=old)
    previous_rejected = _rejected_signature_source(final[0], old)
    if not previous_rejected:
        _interface(backend, journal['instance_id'], allow_inactive=True)
    info = _upgrade_audio_compensation(audio, journal['before'], set(journal['own_endpoint_ids']), journal['instance_id'])
    _write_ownership(backend, journal['instance_id'], journal['before'], descriptor=old)
    journal.update(phase='rolled_back', **info)
    _machine_save(backend, 'lifecycle-transaction.json', journal)
    message = ('已恢复升级前的驱动绑定；此前的设备代码 52 仍存在，声卡尚不可用。'
               if previous_rejected else '已恢复升级前的声域独立声卡，用户后续音频选择已保留。')
    return _result('recovered', message, recovered=True, rolled_back=True,
        previous_driver_ready=final[0].get('started') is True and final[0].get('problem_code') == 0,
        restored_previous_problem_code=final[0].get('problem_code'),
        driverstore_package_retained=True, **info)


def upgrade_driver():
    """Migrate only a compiled-in, trusted previous package on one own node."""
    journal = None
    try:
        _require_package()
        backend = _backend()
        if not backend.is_admin():
            raise DriverInstallError('administrator_required', '升级独立声卡需要管理员批准。')
        with backend.installation_lock():
            _check_install_recovery()
            _check_machine_recovery(backend)
            row, owner, old, proof = _owned_identity(backend, allow_rejected_signature=True)
            if old == DESCRIPTOR:
                return dict(_inspect(backend), reused=True, upgraded=False)
            if ((row.get('present') is not True or row.get('started') is not True or row.get('problem_code') != 0)
                    and not _rejected_signature_source(row, old)):
                raise DriverInstallError('upgrade_previous_not_ready', '请先恢复旧声卡正常运行后再升级。')
            try:
                capture_backup = _read_journal()
            except DriverInstallError as e:
                raise DriverInstallError('upgrade_capture_restore_required',
                    '旧版端点恢复记录尚未核验，请先在原已签名客户端恢复原端点设置后再升级。') from e
            if capture_backup and capture_backup['phase'] not in _FINISHED:
                raise DriverInstallError('upgrade_capture_restore_required',
                    '请先恢复上次独立声卡端点设置后再升级；不会丢弃旧恢复记录。')
            package = bundled_package_root()
            _verify_package_scope(backend, package, 'bundled_source', exact_file_set=True)
            audio = _audio()
            before, audio_rows = _snapshot(audio)
            own_ids = _own_endpoint_ids(audio_rows, row['instance_id'])
            journal = _machine_record('upgrade', before, instance_id=row['instance_id'], expected_row=row,
                source_package_sha256=old.package_sha256, source_driver_version=old.driver_version,
                source_published_inf=row['driver_inf'], own_endpoint_ids=sorted(own_ids))
            _machine_save(backend, 'lifecycle-transaction.json', journal)
            try:
                with backend.secure_package_stage(package) as protected:
                    _verify_package_scope(backend, protected, 'protected_stage', exact_file_set=True)
                    event = backend.stage_package(protected)
                    if event.get('returncode') not in (0, 259):
                        raise DriverInstallError('upgrade_stage_failed', 'Windows 未完成新驱动暂存。')
                    installed_package = backend.staged_package_root(protected)
                    try:
                        _verify_package_scope(backend, installed_package, 'driverstore')
                    except DriverInstallError as mismatch:
                        if mismatch.reason not in ('package_size', 'package_hash'):
                            raise
                        # This old package is still bound to the known source
                        # node. It cannot use the unreferenced-cache migration.
                        try:
                            verify_package_bytes(installed_package, exact_file_set=False, descriptor=old)
                        except DriverInstallError:
                            raise mismatch
                        error = DriverInstallError('cache_package_in_use',
                            'Windows 仍返回已绑定的旧声卡包，已保留原设备；不会强制删除或解绑来替换缓存。')
                        error.package_scope, error.cause_reason = 'driverstore', mismatch.reason
                        raise error from mismatch
                    fresh_row, fresh_owner, fresh_old, fresh_proof = _owned_identity(backend, allow_rejected_signature=True)
                    if (fresh_row != row or fresh_owner != owner or fresh_old != old or fresh_proof != proof
                            or _snapshot(audio)[0] != before):
                        raise DriverInstallError('upgrade_precondition_changed', '升级确认后设备或音频设置发生变化。')
                    journal['phase'] = 'mutating'
                    _machine_save(backend, 'lifecycle-transaction.json', journal)
                    event = backend.bind_package_to_instance(protected, row['instance_id'], row, target_descriptor=DESCRIPTOR)
                if event.get('returncode') == 3010:
                    journal['phase'] = 'reboot_required'
                    _machine_save(backend, 'lifecycle-transaction.json', journal)
                    return _result('reboot_required', 'Windows 要求重启后完成独立声卡升级；尚未标记可用。', reason='upgrade_reboot')
                if event.get('returncode') != 0:
                    raise DriverInstallError('upgrade_bind_failed', 'Windows 未完成新驱动绑定。')
                return _upgrade_final_readback(backend, audio, journal)
            except Exception as e:
                if journal['phase'] == 'prepared':
                    journal.update(phase='aborted_unmodified', error=str(e))
                    _machine_save(backend, 'lifecycle-transaction.json', journal)
                    return dict(_error(e), rolled_back=True, modified=False)
                # Preserve the exact failed binding before restoring the old
                # package. Diagnostics must never prevent that restoration.
                diagnostics = {}
                try:
                    diagnostics['pre_rollback_driver_status'] = copy.deepcopy(_inspect(backend))
                    journal.update(diagnostics)
                    _machine_save(backend, 'lifecycle-transaction.json', journal)
                except Exception:
                    pass
                try:
                    recovered = _rollback_upgrade(backend, audio, journal)
                    if recovered['status'] == 'reboot_required':
                        return dict(recovered, **diagnostics)
                    return dict(_error(e), **diagnostics, rolled_back=True, recovery=recovered)
                except Exception as recovery:
                    journal.update(phase='recovery_required', error=str(e), recovery_error=str(recovery))
                    _machine_save(backend, 'lifecycle-transaction.json', journal)
                    return dict(_error(e), **diagnostics, rolled_back=False, recovery_error=str(recovery))
    except Exception as e:
        return _error(e)


def recover_driver_operation(*, expected_install_transaction_id=None):
    """Resume an exact machine-recorded operation, never infer ownership."""
    try:
        _require_package()
        backend = _backend()
        if not backend.is_admin():
            raise DriverInstallError('administrator_required', '驱动恢复需要管理员批准。')
        with backend.installation_lock():
            journal = _machine_read(backend, 'lifecycle-transaction.json')
            if expected_install_transaction_id is not None:
                if journal and journal.get('requester_sid') is not None and _sid(journal['requester_sid']) != _sid(backend.current_user_sid()):
                    raise DriverInstallError('install_recovery_account_changed',
                        '上次安装账户与当前账户不同，未执行自动恢复。')
                if (not isinstance(expected_install_transaction_id, str)
                        or not re.fullmatch('[a-f0-9]{32}', expected_install_transaction_id)
                        or not journal or journal.get('action') != 'install'
                        or journal.get('transaction_id') != expected_install_transaction_id
                        or journal.get('target_package_sha256') != DESCRIPTOR.package_sha256
                        or journal.get('target_driver_version') != DESCRIPTOR.driver_version):
                    raise DriverInstallError('install_recovery_transaction_changed',
                        '待恢复的安装事务或驱动包已变化，未执行其他驱动操作。')
            if not journal or journal['phase'] in _MACHINE_FINISHED:
                return _result('recovered', '没有待恢复的独立声卡操作。', recovered=False, noop=True)
            if journal['action'] == 'uninstall':
                return _uninstall_locked(backend, recovery=journal)
            if journal['action'] == 'upgrade':
                if (journal.get('target_package_sha256') != DESCRIPTOR.package_sha256
                        or journal.get('target_driver_version') != DESCRIPTOR.driver_version):
                    raise DriverInstallError('recovery_release_changed', '请使用执行此升级的同一签名客户端完成恢复。')
                if not journal.get('rollback_waiting_for_reboot'):
                    try:
                        return _upgrade_final_readback(backend, _audio(), journal)
                    except Exception as failure:
                        diagnostics = {}
                        try:
                            snapshot = copy.deepcopy(_inspect(backend))
                            diagnostics['pre_rollback_driver_status'] = snapshot
                            journal.update(diagnostics)
                            _machine_save(backend, 'lifecycle-transaction.json', journal)
                        except Exception:
                            pass  # Diagnostic writes must never prevent rollback.
                        try:
                            restored = _rollback_upgrade(backend, _audio(), journal)
                        except Exception as recovery:
                            original = _error(failure)
                            return dict(original, **diagnostics, rolled_back=False,
                                        recovery_error=str(recovery))
                        if (getattr(failure, 'reason', '') == 'device_not_started'
                                and getattr(failure, 'device_problem_code', None) == 37
                                and restored.get('status') != 'reboot_required'):
                            return dict(_error(failure), **diagnostics, rolled_back=True, recovery=restored)
                        return dict(restored, **diagnostics)
                return _rollback_upgrade(backend, _audio(), journal)
            if journal['phase'] == 'reboot_required':
                status = _inspect(backend)
                if status.get('status') == 'reboot_required':
                    return status
                if (status.get('status') == 'ready' and status.get('instance_id', '').casefold()
                        == str(journal.get('instance_id') or '').casefold()):
                    current, audio_result = _reconcile_installed_audio(
                        _audio(), journal['before'], journal['instance_id'])
                    status = _inspect(backend)
                    if (status.get('status') != 'ready'
                            or str(status.get('instance_id') or '').casefold() != journal['instance_id'].casefold()):
                        raise DriverInstallError('install_recovery_driver_changed',
                            '音频确认期间声域设备状态已变化，已保留恢复记录，请重新检测。')
                    journal.update(phase='completed', after=current, **audio_result)
                    _machine_save(backend, 'lifecycle-transaction.json', journal)
                    old_user = _read_journal('install')
                    if old_user and old_user.get('created_instance_id', '').casefold() == journal['instance_id'].casefold():
                        old_user.update(phase='completed', after=current, **audio_result)
                        _save_journal(old_user, 'install')
                    return dict(status, recovered=True, reboot_completed=True, **audio_result)
            if journal.get('cache_replacement') is not None and journal.get('instance_id') is None:
                try:
                    return _recover_cache_without_device(backend, journal)
                except DriverInstallError as error:
                    if error.reason in _CACHE_SERVICE_WAIT:
                        return _cache_wait_result(error, journal, recovered=False, rolled_back=False)
                    if error.reason == 'cache_migration_reboot':
                        return _result('reboot_required', str(error), reason=error.reason,
                            cache_replacement=copy.deepcopy(journal['cache_replacement']))
                    raise
            # An interrupted fresh install may remove only the exact instance
            # whose ID was durably written immediately after registration.
            created = journal.get('instance_id')
            if not created or journal.get('original_instances'):
                raise DriverInstallError('install_recovery_requires_review',
                    '该安装中断记录不能证明新建实例，未猜测删除，请保留日志人工检查。')
            if journal.get('target_package_sha256') != DESCRIPTOR.package_sha256:
                raise DriverInstallError('recovery_release_changed', '请使用原签名客户端完成此安装恢复。')
            rows = backend.enumerate_devices()
            if any(r['instance_id'].casefold() != created.casefold() for r in rows):
                raise DriverInstallError('install_recovery_instance_changed', '发现不属于本次创建的实例，未修改。')
            audio = _audio()
            if rows:
                backend.remove_created_device(created)
            if backend.enumerate_devices():
                raise DriverInstallError('install_recovery_readback', '安装回滚后设备仍存在。')
            if _own_endpoint_ids(_snapshot(audio)[1], created):
                raise DriverInstallError('install_recovery_audio_readback', '本次声域音频端点尚未消失，请重新检测或重启后恢复。')
            # An old failed install can already have removed its exact node.
            # A subsequent user/Windows default change must not strand that
            # completed device rollback. With no own endpoint left this helper
            # performs no default writes, and records preserved choices.
            current, audio_result = _reconcile_installed_audio(audio, journal['before'], created)
            if backend.enumerate_devices() or _own_endpoint_ids(_snapshot(audio)[1], created):
                raise DriverInstallError('install_recovery_readback', '恢复读回期间声域实例或端点再次出现，已保留恢复记录。')
            owner = _machine_read(backend, 'ownership.json')
            if owner and owner['instance_id'].casefold() == created.casefold():
                _machine_save(backend, 'ownership.json', dict(owner, owned=False))
            journal.update(phase='rolled_back', after=current, **audio_result)
            _machine_save(backend, 'lifecycle-transaction.json', journal)
            old_user = _read_journal('install')
            if old_user and old_user.get('created_instance_id', '').casefold() == created.casefold():
                old_user.update(phase='rolled_back', after=current, **audio_result)
                _save_journal(old_user, 'install')
            return _result('recovered', '已确认本次新建声卡实例已移除，当前音频选择已保留。',
                           recovered=True, rolled_back=True, **audio_result)
    except Exception as e:
        return _error(e)


def _install_locked(backend, enable_instance_id):
    events, created, journal, machine, audio, enabled, creation_attempted = [], None, None, None, None, False, False
    pre_rollback_driver_status = None
    try:
        _check_install_recovery()
        _check_machine_recovery(backend)
        status = _inspect(backend)
        rows = status.get('devices', [])
        if len(rows) > 1:
            return status
        if enable_instance_id is not None and (len(rows) != 1 or rows[0]['instance_id'].casefold() != enable_instance_id.casefold()):
            raise DriverInstallError('instance_mismatch', '指定实例与当前声域实例不符。')
        if status['status'] in ('ready', 'reboot_required') or status['status'] == 'disabled' and enable_instance_id is None:
            return dict(status, reused=True, created=False, operations=[])
        if status.get('reason') == 'device_not_started' and status.get('device_problem_code') == 37:
            # Retain the verified initialization failure of an existing bound
            # instance. Do not relabel it as an unbound-device identity error.
            return dict(status, reused=True, created=False, operations=[])
        is_enable = status['status'] == 'disabled' and enable_instance_id is not None
        if rows and not is_enable:
            _matching_row(rows[0], bound=False)  # Only a genuinely unbound own instance may be bound.
            if rows[0].get('problem_code') == 22:
                raise DriverInstallError('disabled_identity_unverified', '禁用实例的签名包未验证，未启用或覆盖。')
        audio = _audio()
        before, _ = _snapshot(audio)
        previous = _read_journal('install')
        ownership = previous.get('ownership') if previous else None
        journal = dict(schema='voxmod-native-install-v1', descriptor_id=DESCRIPTOR.descriptor_id,
            package_sha256=DESCRIPTOR.package_sha256, before=before, phase='prepared', original_instances=rows,
            enable_instance_id=enable_instance_id, operations=events, ownership=ownership)
        _save_journal(journal, 'install')
        machine = _machine_record('install', before, original_instances=rows, enable_instance_id=enable_instance_id,
                                  requester_sid=_sid(backend.current_user_sid()))
        _machine_save(backend, 'lifecycle-transaction.json', machine)
        if backend.enumerate_devices() != rows or _snapshot(audio)[0] != before:
            raise DriverInstallError('install_precondition_changed', '确认后设备或默认音频发生变化。')
        if is_enable:
            checked = _inspect(backend)
            if checked['status'] != 'disabled' or checked.get('instance_id') != rows[0]['instance_id']:
                raise DriverInstallError('enable_not_verified', '指定实例已变化，未执行启用。')
            # An attempted operation can fail after side effects; cleanup uses
            # fresh identity and only re-disables this exact original instance.
            enabled = True
            event = backend.enable_instance(rows[0]['instance_id'])
            events.append(dict(operation='enable_exact_own_instance', **event))
        else:
            package = bundled_package_root()
            _verify_package_scope(backend, package, 'bundled_source', exact_file_set=True)
            with backend.secure_package_stage(package) as protected:
                _verify_package_scope(backend, protected, 'protected_stage', exact_file_set=True)
                event = _stage_install_package(backend, protected, machine, events)
                if backend.enumerate_devices() != rows:
                    raise DriverInstallError('instance_changed', '暂存后实例发生变化，未创建或覆盖。')
                if not rows:
                    journal['phase'] = 'creating_own_instance'
                    _save_journal(journal, 'install')
                    machine['phase'] = 'creating'
                    _machine_save(backend, 'lifecycle-transaction.json', machine)
                    creation_attempted = True
                    created = backend.create_root_device()
                    _instance(created)
                    journal['created_instance_id'] = created
                    journal['ownership'] = dict(instance_id=created, origin='created_by_this_installer',
                                               descriptor_id=DESCRIPTOR.descriptor_id, package_sha256=DESCRIPTOR.package_sha256)
                    _save_journal(journal, 'install')
                    machine.update(phase='mutating', instance_id=created)
                    _machine_save(backend, 'lifecycle-transaction.json', machine)
                    _write_ownership(backend, created, before)
                    events.append(dict(operation='create_own_root_instance', instance_id=created))
                binding_rows = backend.enumerate_devices()
                bind_instance = created or rows[0]['instance_id']
                if len(binding_rows) != 1 or binding_rows[0]['instance_id'].casefold() != bind_instance.casefold():
                    raise DriverInstallError('bind_instance_changed', '绑定前实例不唯一或已变化。')
                event = backend.bind_package_to_instance(protected, bind_instance, binding_rows[0])
                events.append(dict(operation='bind_fixed_package', **event))
        if event['returncode'] not in (0, 259, 3010):
            raise DriverInstallError('driver_operation_failed', 'Windows 未完成独立驱动操作。', winerror=event['returncode'])
        after = _inspect(backend)
        # Always retain the post-bind state: an audio validation failure must
        # not erase evidence that the driver had already started successfully.
        pre_rollback_driver_status = copy.deepcopy(after)
        instance = created or (rows[0]['instance_id'] if rows else '')
        # Confirmed signature/initialization failures must not turn into a
        # generic reboot prompt, even when an earlier API requested a reboot.
        if (after.get('reason') == 'kernel_signature_rejected'
                or after.get('device_problem_code') == 37):
            raise _driver_status_error(after)
        if any(e.get('returncode') == 3010 for e in events) or after['status'] == 'reboot_required':
            # Defaults can still be re-enumerating here. Reconcile only after
            # the reboot has produced an independently verified ready device.
            journal.update(phase='reboot_required', post_bind_driver_status=after)
            _save_journal(journal, 'install')
            machine.update(phase='reboot_required', instance_id=instance)
            _machine_save(backend, 'lifecycle-transaction.json', machine)
            return _result('reboot_required', 'Windows 要求重启以完成驱动；尚未标记音频可用。',
                reason='driver_reboot', created=bool(created), instance_id=instance, operations=events, devices=after.get('devices', []))
        # A real kernel/PnP failure takes priority over incidental audio changes.
        if after['status'] != 'ready':
            raise _driver_status_error(after)
        current, audio_result = _reconcile_installed_audio(audio, before, instance)
        # Audio enumeration/selection can take time. Do not publish stale
        # readiness if the device disappeared or failed during reconciliation.
        after = _inspect(backend)
        pre_rollback_driver_status = copy.deepcopy(after)
        if (after['status'] == 'reboot_required'
                and str(after.get('instance_id') or '').casefold() == instance.casefold()):
            journal.update(phase='reboot_required', after=current, post_bind_driver_status=after, **audio_result)
            _save_journal(journal, 'install')
            machine.update(phase='reboot_required', instance_id=instance, **audio_result)
            _machine_save(backend, 'lifecycle-transaction.json', machine)
            return dict(after, created=bool(created), operations=events, **audio_result)
        if after['status'] != 'ready':
            raise _driver_status_error(after)
        if str(after.get('instance_id') or '').casefold() != instance.casefold():
            raise DriverInstallError('install_instance_changed', '音频确认期间声域实例已变化，未将其他实例标记为安装成功。')
        journal.update(phase='completed', after=current, post_bind_driver_status=after, **audio_result)
        _save_journal(journal, 'install')
        machine.update(phase='completed', instance_id=instance, after=current, post_bind_driver_status=after, **audio_result)
        _machine_save(backend, 'lifecycle-transaction.json', machine)
        if audio_result['audio_configuration_required']:
            after = dict(after, message=after['message'] +
                         ' 默认音频已有变化，已保留当前选择；请在客户端重新确认输入和输出。')
        return dict(after, created=bool(created), reused=not bool(created), operations=events, **audio_result)
    except Exception as e:
        errors = []
        if (getattr(e, 'reason', '') in _CACHE_SERVICE_WAIT and machine is not None
                and machine.get('cache_replacement', {}).get('phase') == 'awaiting_service_stop'):
            try:
                machine.update(phase='recovery_required', error=str(e))
                _machine_save(backend, 'lifecycle-transaction.json', machine)
                journal.update(phase='reboot_required' if e.reason == 'cache_service_running' else 'prepared',
                               error=str(e), operations=events)
                _save_journal(journal, 'install')
                return _cache_wait_result(e, machine, created=False, operations=events, rolled_back=False)
            except Exception as record_error:
                errors.append('cache_service_wait_record:' + str(record_error))
        if (getattr(e, 'reason', '') == 'cache_migration_reboot' and machine is not None
                and machine.get('cache_replacement') is not None):
            try:
                machine.update(phase='recovery_required', error=str(e))
                _machine_save(backend, 'lifecycle-transaction.json', machine)
                journal.update(phase='reboot_required', error=str(e), operations=events)
                _save_journal(journal, 'install')
                return _result('reboot_required', str(e), reason='cache_migration_reboot',
                    created=False, operations=events, cache_replacement=copy.deepcopy(machine['cache_replacement']))
            except Exception as record_error:
                errors.append('cache_reboot_record:' + str(record_error))
        if (machine is not None and machine.get('cache_replacement') is not None
                and machine['cache_replacement']['phase'] not in ('completed', 'rolled_back')):
            errors.append('cache_replacement_recovery_pending')
        diagnostics = ({'pre_rollback_driver_status': pre_rollback_driver_status}
            if pre_rollback_driver_status is not None else {})
        if machine is not None and machine.get('cache_replacement') is not None:
            diagnostics['cache_replacement'] = copy.deepcopy(machine['cache_replacement'])
        # Diagnostic persistence must never prevent rollback. These snapshots
        # are support breadcrumbs, never identity/ownership/authorization input.
        for record, save in ((journal, lambda value: _save_journal(value, 'install')),
                             (machine, lambda value: _machine_save(backend, 'lifecycle-transaction.json', value))):
            if record is not None and diagnostics:
                record.update(diagnostics)
                try:
                    save(record)
                except Exception:
                    pass
        if journal is not None:
            try:
                instance = created or enable_instance_id or ''
                allowed_ids = _own_endpoint_ids(_snapshot(audio)[1], instance) if audio else set()
                if created:
                    backend.remove_created_device(created)
                elif enabled:
                    now = _inspect(backend)
                    if now.get('instance_id', '').casefold() != enable_instance_id.casefold() or now.get('verified') is not True:
                        raise DriverInstallError('rollback_instance_changed', '回滚时实例或签名身份已变化，未禁用。')
                    if now['status'] != 'disabled':
                        outcome = backend.disable_instance(enable_instance_id)
                        if outcome['returncode'] != 0 or _inspect(backend)['status'] != 'disabled':
                            raise DriverInstallError('disable_rollback_failed', '原禁用状态未恢复读回。')
                if creation_attempted and created is None:
                    # Registration can succeed before reading the instance ID
                    # throws. Do not delete an inferred device or claim rollback.
                    journal['creation_outcome'] = 'unknown'
                    journal['devices_after_failed_creation'] = backend.enumerate_devices()
                    raise DriverInstallError('creation_outcome_unknown', '设备注册结果不确定，未猜测删除实例，已保留恢复记录。')
                if backend.enumerate_devices() != journal['original_instances']:
                    raise DriverInstallError('install_device_rollback_readback', '驱动实例或绑定状态未恢复原样，已保留记录。')
                if audio:
                    _compensate_defaults(audio, journal['before'], allowed_ids)
                    if _snapshot(audio)[0] != journal['before']:
                        raise DriverInstallError('install_rollback_readback', '端点或默认角色尚未完全恢复。')
            except Exception as recovery:
                errors.append(str(recovery))
            journal.update(phase='rollback_failed' if errors else 'rolled_back', error=str(e), rollback_errors=errors, operations=events)
            try:
                _save_journal(journal, 'install')
            except Exception as recovery:
                errors.append('journal_write:' + str(recovery))
        if machine is not None:
            try:
                machine.update(phase='recovery_required' if errors else 'rolled_back', error=str(e))
                if created and not errors:
                    owner = _machine_read(backend, 'ownership.json')
                    if owner and owner['instance_id'].casefold() == created.casefold():
                        _machine_save(backend, 'ownership.json', dict(owner, owned=False))
                _machine_save(backend, 'lifecycle-transaction.json', machine)
            except Exception as recovery:
                errors.append('machine_journal_write:' + str(recovery))
        return dict(_error(e), **diagnostics, created=bool(created), operations=events, rollback_errors=errors,
                    rolled_back=journal is not None and not errors, driverstore_package_retained=True)


def install_driver(*, enable_instance_id=None, recover_pending=False):
    """Explicit administrator transaction; fixed package, no force/reboot.

    Failure cleanup is held under the same named mutex. Only this transaction's
    created devnode can be removed; existing instances/packages are retained.
    """
    try:
        _require_package()
        if enable_instance_id is not None:
            _instance(enable_instance_id)
        backend = _backend()
        if not backend.is_admin():
            raise DriverInstallError('administrator_required', '安装独立驱动需要管理员批准。')
        recovery = None
        if recover_pending:
            pending = _pending_install_transaction(backend)
            if pending is not None:
                if enable_instance_id is not None:
                    raise DriverInstallError('install_recovery_enable_conflict',
                        '请先完成上次声卡安装恢复，再单独启用设备。')
                # The recovery API rechecks this exact transaction/package under
                # the named machine lock. The following install reacquires the
                # lock and refuses any intervening unfinished machine operation.
                recovery = recover_driver_operation(
                    expected_install_transaction_id=pending['transaction_id'])
                finished = ((recovery.get('status') == 'recovered' and recovery.get('rolled_back') is True)
                            or (recovery.get('status') == 'ready' and recovery.get('reboot_completed') is True))
                if not finished:
                    return dict(recovery, install_attempted=False, prior_install_recovery=recovery)
        with backend.installation_lock():
            result = _install_locked(backend, enable_instance_id)
        if recovery is not None:
            result = dict(result, prior_install_recovery=recovery, install_attempted=True)
        return result
    except Exception as e:
        return _error(e)


def _is_packaged():
    return bool(getattr(sys, 'frozen', False) or '__compiled__' in globals())


def _check_release():
    from .release_integrity import check_current_release
    check_current_release()


def _sid(value):
    if (not isinstance(value, str) or len(value) > 184
            or not re.fullmatch(r'S-1-[0-9]+(?:-[0-9]+){1,15}', value)):
        raise DriverInstallError('requester_sid_invalid', '驱动助手缺少有效的请求用户 SID。')
    return value


def _pending_install_transaction(backend):
    """Select only this package's protected unfinished install for automatic repair.

    Legacy records have no SID. They must agree with the current account's
    existing install journal; that user-writable journal never supplies device
    IDs, paths, commands or rollback targets to the privileged operation.
    """
    previous = _machine_read(backend, 'lifecycle-transaction.json')
    if not previous or previous['phase'] in _MACHINE_FINISHED:
        return None
    if (previous.get('action') != 'install'
            or previous.get('target_package_sha256') != DESCRIPTOR.package_sha256
            or previous.get('target_driver_version') != DESCRIPTOR.driver_version):
        raise DriverInstallError('different_pending_driver_operation',
            '存在其他未完成的驱动事务，已保留现场；本次安装不会自动恢复升级或卸载操作。')
    transaction_id = previous.get('transaction_id')
    if not isinstance(transaction_id, str) or not re.fullmatch('[a-f0-9]{32}', transaction_id):
        raise DriverInstallError('invalid_pending_install_identity', '上次安装事务身份不完整，已保留记录。')
    requester = _sid(backend.current_user_sid())
    if previous.get('requester_sid') is not None:
        if _sid(previous['requester_sid']) != requester:
            raise DriverInstallError('install_recovery_account_changed',
                '请使用执行上次安装的同一个 Windows 账户完成声卡恢复。')
    else:
        local = _read_journal('install')
        if (not local or local.get('package_sha256') != DESCRIPTOR.package_sha256
                or local.get('before') != previous.get('before')
                or local.get('original_instances') != previous.get('original_instances')
                or not previous.get('instance_id')
                or str(local.get('created_instance_id') or '').casefold()
                    != str(previous['instance_id']).casefold()):
            raise DriverInstallError('install_recovery_account_unverified',
                '当前账户缺少与上次安装一致的恢复记录，已保留现场；请使用原安装账户重试。')
    return previous


def request_driver_install(*, enable_instance_id=None):
    try:
        _require_package()
        if enable_instance_id is not None:
            _instance(enable_instance_id)
        backend = _backend()
        lifecycle_requires_elevation = False
        try:
            pending = _pending_install_transaction(backend)
        except Exception as error:
            # On a pristine machine the protected lifecycle directory is not
            # created yet. Its fixed backend error requests elevation; only
            # the same-account signed helper may create/read it and decide
            # recovery. Other ACL, record, identity or I/O failures stay fatal.
            if (not backend.is_admin()
                    and getattr(error, 'operation', None) == 'lifecycle_administrator_required'
                    and getattr(error, 'winerror', None) == 5):
                pending, lifecycle_requires_elevation = None, True
            else:
                raise
        if pending is None:
            _check_install_recovery()
        elif enable_instance_id is not None:
            raise DriverInstallError('install_recovery_enable_conflict',
                '请先完成上次声卡安装恢复，再单独启用设备。')
        before = _inspect(backend)
        if pending is None and enable_instance_id is None and before.get('reason') in ('different_driver', 'package_size', 'package_hash'):
            # This rechecks protected machine ownership and the exact approved
            # previous triad before invoking the same-account upgrade helper.
            _, _, old, _ = _owned_identity(backend, allow_rejected_signature=True)
            if old != DESCRIPTOR:
                return request_driver_upgrade()
        rows = before.get('devices', [])
        if pending is None and len(rows) == 1 and rows[0].get('driver_version') not in (None, '', DESCRIPTOR.driver_version):
            _pinned_descriptor(rows[0])
            if enable_instance_id is not None:
                raise DriverInstallError('upgrade_enable_conflict', '升级时不能同时指定启用实例。')
            return request_driver_upgrade()
        if pending is None and not lifecycle_requires_elevation and (before['status'] in ('ready', 'reboot_required') or before['status'] == 'disabled' and enable_instance_id is None):
            return before
        if backend.is_admin():
            return install_driver(enable_instance_id=enable_instance_id, recover_pending=True)
        if not _is_packaged():
            raise DriverInstallError('packaged_helper_required', '请使用正式已签名客户端申请管理员安装。')
        _check_release()
        requester_sid = _sid(backend.current_user_sid())
        args = ['--driver-install-helper', '--requester-sid', requester_sid]
        if enable_instance_id is not None:
            args += ['--enable-instance', enable_instance_id]
        code = backend.elevate(Path(sys.executable), args)
        if code == 3010:
            return _result('reboot_required', 'Windows 要求重启后完成驱动配置。', reason='helper_reboot', helper_exit_code=code)
        after = driver_status()
        if code == 0 and after['status'] == 'ready':
            return dict(after, helper_exit_code=code)
        reason, message = _HELPER_FAILURES.get(code, ('helper_not_ready',
            '管理员安装未完成，请查看声卡安装记录；返回码为安装流程结果，不是设备管理器错误码。'))
        problem = dict(device_problem_code=37) if code == 27 else {}
        return _result('blocked', message, reason=reason, helper_exit_code=code, driver_status=after, **problem)
    except Exception as e:
        result = _error(e)
        if getattr(e, 'winerror', None) == 1223:
            result.update(reason='uac_cancelled', message='已取消管理员安装，未修改驱动。')
        if getattr(e, 'winerror', None) == 1460:
            result.update(reason='helper_pending', message='管理员助手仍可能运行，请等待后重新检测；并发安装事务会被拒绝。')
        return result


def _request_lifecycle_action(action):
    try:
        _require_package()
        if action not in ('uninstall', 'upgrade', 'recover'):
            raise DriverInstallError('invalid_lifecycle_action', '未知驱动操作。')
        backend = _backend()
        operation = {'uninstall': uninstall_driver, 'upgrade': upgrade_driver, 'recover': recover_driver_operation}[action]
        if backend.is_admin():
            return operation()
        if not _is_packaged():
            raise DriverInstallError('packaged_helper_required', '请使用已签名客户端批准管理员驱动操作。')
        _check_release()
        requester = _sid(backend.current_user_sid())
        code = backend.elevate(Path(sys.executable), ['--driver-install-helper', '--action', action, '--requester-sid', requester])
        if code == 3010:
            return _result('reboot_required', 'Windows 要求重启后继续声域驱动操作。', reason='helper_reboot', helper_exit_code=code)
        if code == 0:
            if action == 'uninstall' and not backend.enumerate_devices():
                return _result('uninstalled', '声域独立声卡实例已移除。', removed=True, helper_exit_code=code)
            if action == 'recover':
                record = _machine_read(backend, 'lifecycle-transaction.json')
                if not record or record['phase'] in _MACHINE_FINISHED:
                    return _result('recovered', '声域驱动恢复事务已完成。', recovered=True, helper_exit_code=code)
            after = capture_endpoint_status()
            if action == 'upgrade' and after['status'] == 'ready':
                return dict(after, upgraded=True, helper_exit_code=code)
        reason, message = _HELPER_FAILURES.get(code, ('helper_not_ready',
            '管理员驱动操作尚未通过读回验收，请查看恢复记录。'))
        problem = dict(device_problem_code=37) if code == 27 else {}
        return _result('blocked', message, reason=reason, helper_exit_code=code, **problem)
    except Exception as e:
        result = _error(e)
        if getattr(e, 'winerror', None) == 1223:
            result.update(reason='uac_cancelled', message='已取消管理员操作，未自动重试。')
        elif getattr(e, 'winerror', None) == 1460:
            result.update(reason='helper_pending', message='管理员助手仍可能运行，请等待后重新检测。')
        return result


def request_driver_uninstall():
    return _request_lifecycle_action('uninstall')


def request_driver_upgrade():
    return _request_lifecycle_action('upgrade')


def request_driver_recovery():
    return _request_lifecycle_action('recover')


HELPER_EXIT = {'ready': 0, 'uninstalled': 0, 'recovered': 0, 'reboot_required': 3010,
               'disabled': 12, 'capture_disabled': 12, 'missing': 13, 'audio_unavailable': 14, 'blocked': 10}

# Process exit codes describe this installer's result, not Device Manager
# problem codes. Detailed fixed-path JSON is support data only, never an
# installation authorization or arbitrary command.
_OPERATION_REASON_EXIT = {
    'capture_disabled': 12, 'driver_missing': 13, 'audio_unavailable': 14,
    'kernel_signature_rejected': 20, 'kernel_catalog_trust': 20,
    'package_size': 21, 'package_hash': 21, 'package_file_set': 21, 'driver_package_mismatch': 21,
    'different_pending_driver_operation': 22, 'install_recovery_pending': 22,
    'lifecycle_recovery_pending': 22, 'install_recovery_transaction_changed': 22,
    'invalid_pending_install_identity': 22, 'install_recovery_account_changed': 22,
    'install_recovery_account_unverified': 22, 'install_recovery_requires_review': 22,
    'uac_cancelled': 24, 'administrator_required': 24,
    'cross_account_elevation_unsupported': 24, 'administrator_confirmation_required': 24, 'helper_pending': 25,
    'cache_package_in_use': 26,
    'cache_service_consumers': 26,
    'cache_service_unknown': 28, 'cache_service_identity': 28,
    'cache_recovery_identity': 22, 'cache_recovery_device_present': 22,
    'cache_restore_failed': 22, 'cache_store_changed': 22, 'cache_delete_readback': 22,
}
_HELPER_FAILURES = {
    12: ('capture_disabled', '声域虚拟麦已安装但处于禁用状态，请在设备设置中启用后重试。'),
    13: ('driver_missing', '尚未检测到声域虚拟麦，请查看本次声卡安装记录。'),
    14: ('audio_unavailable', '声域设备已检测到，但 Windows 音频接口暂不可用，请查看声卡安装记录。'),
    20: ('kernel_signature_rejected', 'Windows 未接受声域驱动签名或目录信任检查，请保留声卡安装记录交给技术支持。'),
    21: ('driver_package_mismatch', '声卡文件核验不一致，安装记录中已区分安装源、保护暂存或 Windows 驱动库；请保留记录交给技术支持。'),
    22: ('install_recovery_pending', '上次声域驱动事务仍需恢复，请使用原安装账户重试并保留安装记录。'),
    24: ('administrator_confirmation_required', '声卡安装需要当前 Windows 账户的管理员确认，请重新确认安装。'),
    25: ('helper_pending', '声卡安装助手仍可能运行，请稍候重新检测，勿重复启动安装。'),
    26: ('cache_package_in_use', '旧声卡驱动仍被设备使用，已保留原驱动；不能按无引用缓存自动替换，请保留安装记录。'),
    27: ('device_not_started', 'Windows 无法初始化声域声卡驱动（设备代码 37）。请保留本次安装记录交给技术支持，不要反复重装。'),
    28: ('cache_service_unverified', '声域驱动服务的状态或路径尚未通过核验，已保留原驱动和安装事务；请保留本次安装记录交给技术支持。'),
}


def _operation_exit_code(result):
    if result.get('status') == 'blocked':
        if (result.get('reason') == 'device_not_started'
                and type(result.get('device_problem_code')) is int and result['device_problem_code'] == 37):
            return 27
        return _OPERATION_REASON_EXIT.get(result.get('reason'), 10)
    return HELPER_EXIT.get(result.get('status'), 10)


def _last_operation(result):
    """Non-sensitive support breadcrumb; never an authorization input."""
    import secrets
    import time
    backend = _backend()
    # The normal process must not overwrite the elevated helper's detailed
    # source/stage/store failure with its generic exit-code translation.
    inherited_failure = (result.get('status') == 'blocked'
        and type(result.get('helper_exit_code')) is int and result['helper_exit_code'] != 0)
    filename = 'audio-driver-last-request.json' if inherited_failure else 'audio-driver-last-operation.json'
    path = backend.user_data_directory() / filename
    _prepare_journal_directory(path)
    if path.exists():
        _ordinary(path)
        if path.stat().st_nlink != 1:
            raise DriverInstallError('operation_record_linked', '操作记录存在链接。')
    data = {key: result[key] for key in ('status', 'reason', 'message', 'verified', 'instance_id', 'driver_ready',
            'audio_ready', 'reboot_required', 'helper_exit_code', 'hresult', 'winerror', 'operation',
            'pre_rollback_driver_status', 'package_scope', 'cause_reason', 'cache_replacement',
            'cache_replacement_error', 'service_snapshot', 'device_problem_code', 'device_problem_status',
            'device_problem_status_hex', 'device_problem_status_query_error') if key in result}
    data.update(schema='voxmod-audio-driver-last-operation-v1', exit_code=_operation_exit_code(result),
                recorded_at_unix=time.time(), process_id=os.getpid())
    raw = json.dumps(data, ensure_ascii=False, sort_keys=True).encode('utf-8')
    pending = path.with_name(path.name + '.' + secrets.token_hex(8) + '.pending')
    try:
        with pending.open('xb') as stream:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(pending, path)
    finally:
        pending.unlink(missing_ok=True)


def _print_operation(result):
    try:
        # Draft must not resolve filesystem paths, DLLs or KnownFolders.
        if result.get('reason') != 'independent_driver_unreleased':
            _last_operation(result)
    except Exception:
        result = dict(result, diagnostic_record_saved=False)
    print(json.dumps(result, ensure_ascii=False), flush=True)
    return _operation_exit_code(result)


def helper_main(argv=None):
    parser = argparse.ArgumentParser(description='声域原生独立驱动安装助手')
    parser.add_argument('--action', choices=('install', 'uninstall', 'upgrade', 'recover'), default='install')
    parser.add_argument('--enable-instance')
    parser.add_argument('--requester-sid')
    args = parser.parse_args(argv)
    if args.enable_instance and args.action != 'install':
        parser.error('--enable-instance 仅适用于 install')
    try:
        _require_package()
        if not _is_packaged():
            raise DriverInstallError('packaged_helper_required', '驱动助手只能从已验证的发布客户端调用。')
        _check_release()
        requester_sid = _sid(args.requester_sid)
        if _sid(_backend().current_user_sid()) != requester_sid:
            raise DriverInstallError('cross_account_elevation_unsupported',
                '不支持切换管理员账号安装。请由同一 Windows 用户批准提权，避免改动另一账号的音频默认设置。')
        if args.action == 'install':
            result = install_driver(enable_instance_id=args.enable_instance, recover_pending=True)
        else:
            result = {'uninstall': uninstall_driver, 'upgrade': upgrade_driver, 'recover': recover_driver_operation}[args.action]()
    except Exception as e:
        result = _error(e)
    return _print_operation(result)


def install_main(argv=None):
    """User-facing CLI; all elevation goes through the same GUI request gate."""
    parser = argparse.ArgumentParser(description='安装声域原生独立驱动')
    parser.add_argument('--action', choices=('install', 'uninstall', 'upgrade', 'recover'), default='install')
    parser.add_argument('--enable-instance')
    args = parser.parse_args(argv)
    if args.enable_instance and args.action != 'install':
        parser.error('--enable-instance 仅适用于 install')
    try:
        _require_package()
        if args.action == 'install':
            result = request_driver_install(enable_instance_id=args.enable_instance)
            if result.get('status') == 'ready':
                result = capture_endpoint_status()
        else:
            result = {'uninstall': request_driver_uninstall, 'upgrade': request_driver_upgrade, 'recover': request_driver_recovery}[args.action]()
    except Exception as e:
        result = _error(e)
    return _print_operation(result)


def uninstall_main(argv=None):
    """Application uninstaller entry; no arbitrary paths/IDs/commands."""
    parser = argparse.ArgumentParser(description='卸载声域原生独立声卡')
    parser.parse_args(argv)
    try:
        _require_package()
        result = request_driver_uninstall()
    except Exception as e:
        result = _error(e)
    return _print_operation(result)
