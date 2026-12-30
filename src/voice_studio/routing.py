"""Audio-route planning is pure; Windows changes happen only on Apply, with rollback."""
from __future__ import annotations

import ctypes
import hashlib
import json
import math
import os
import re
import time
from dataclasses import asdict, dataclass
from pathlib import Path, PureWindowsPath

from .domain import atomic_json, user_root

MIXER_MODES = ('normal', 'Amix', 'Repeat', 'Composite', 'Bmix', 'TVMix',
               'UpMix21', 'UpMix41', 'UpMix61', 'CenterOnly', 'LFEOnly', 'RearOnly')
VOICEMEETER_DOWNLOAD_URL = 'https://vb-audio.com/Voicemeeter/'
VBCABLE_DOWNLOAD_URL = 'https://vb-audio.com/Cable/'
VBAUDIO_LICENSE_URL = 'https://vb-audio.com/Services/licensing.htm'
VOICEMEETER_EDITIONS = {1: 'Standard', 2: 'Banana', 3: 'Potato'}
# Official Remote API: physical strips, total strips, hardware buses.
# Standard's two physical output devices share one A bus.
VOICEMEETER_LAYOUTS = {1: (2, 3, 1), 2: (3, 5, 3), 3: (5, 8, 5)}


def _local_install_path(value):
    """Accept only an explicit drive-absolute Windows path, never cwd/UNC."""
    if not isinstance(value, str) or not value.strip():
        return None
    value = value.strip()
    if (not re.match(r'^[A-Za-z]:[\\/]', value)
            or any(ord(char) < 32 for char in value)
            or any(char in value for char in '<>"|?*%') or ':' in value[2:]):
        return None
    if any(part == '..' or part.endswith((' ', '.')) for part in re.split(r'[\\/]', value[3:]) if part):
        return None
    path = PureWindowsPath(value)
    return Path(str(path)) if path.is_absolute() else None


def _installed_executable_path(value, *, icon=False):
    """Parse registry command/icon data as text; never execute its arguments."""
    if not isinstance(value, str) or not value.strip() or any(ord(char) < 32 for char in value):
        return None
    text = value.strip()
    suffix = r'\.(?:exe|dll|ico)' if icon else r'\.exe'
    if text.startswith('"'):
        closing = text.find('"', 1)
        if closing < 0:
            return None
        executable, tail = text[1:closing], text[closing + 1:]
        if not re.search(suffix + r'$', executable, re.IGNORECASE):
            return None
        if icon:
            if not re.fullmatch(r'\s*(?:,\s*-?\d+)?\s*', tail):
                return None
        elif tail and not tail[0].isspace():
            return None
    elif icon:
        match = re.match(r'(.+?' + suffix + r')(?=$|\s|,)', text, re.IGNORECASE)
        if not match:
            return None
        executable = match[1]
        if not re.fullmatch(r'\s*(?:,\s*-?\d+)?\s*', text[match.end():]):
            return None
    else:
        match = re.match(r'(.+?\.exe)(?=$|\s)', text, re.IGNORECASE)
        if not match:
            return None
        executable = match[1]
    return _local_install_path(executable)


def _voicemeeter_dll_candidates(registry, environ):
    """Read the exact product key in each registry view, without shell parsing."""
    candidates, seen = [], set()
    def add(folder):
        if folder is None:
            return
        path = folder / 'VoicemeeterRemote64.dll'
        identity = str(path).casefold()
        if path.is_absolute() and identity not in seen:
            seen.add(identity)
            candidates.append(path)
    key_name = r'SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall\VB:Voicemeeter {17359A74-1236-5467}'
    for hive in (registry.HKEY_LOCAL_MACHINE, registry.HKEY_CURRENT_USER):
        for view in (registry.KEY_WOW64_32KEY, registry.KEY_WOW64_64KEY):
            try:
                with registry.OpenKey(hive, key_name, 0, registry.KEY_READ | view) as key:
                    for field in ('InstallLocation', 'UninstallString', 'DisplayIcon'):
                        try:
                            value, value_type = registry.QueryValueEx(key, field)
                            if not isinstance(value, str) or value_type not in (registry.REG_SZ, registry.REG_EXPAND_SZ):
                                continue
                            if value_type == registry.REG_EXPAND_SZ:
                                value = registry.ExpandEnvironmentStrings(value)
                            if field == 'InstallLocation':
                                # InstallLocation is a folder, not a command.
                                folder = _local_install_path(value)
                            else:
                                executable = _installed_executable_path(value, icon=field == 'DisplayIcon')
                                folder = executable.parent if executable is not None else None
                            add(folder)
                        except OSError:
                            continue
            except OSError:
                continue
    for variable, fallback in (('ProgramFiles(x86)', 'C:/Program Files (x86)'), ('ProgramFiles', 'C:/Program Files')):
        folder = _local_install_path(environ.get(variable)) or _local_install_path(fallback)
        if folder is not None:
            add(folder / 'VB' / 'Voicemeeter')
    return candidates


def read_voicemeeter_kind():
    """Read only; zero means stopped/unavailable. Never launches the mixer."""
    try:
        remote = VoicemeeterRemote(allow_stopped=True)
        try:
            return remote.kind
        finally:
            remote.close()
    except (OSError, ValueError, ImportError):
        return 0


def endpoint_kind(device):
    value = device.get('classification', 'unknown')
    return value if value in ('physical', 'virtual') else 'unknown'


def endpoint_group(device):
    if device.get('hardware_group'):
        return device['hardware_group']
    value = device.get('pnp_instance_id') or device.get('adapter_id')
    return 'sha256:' + hashlib.sha256(value.encode('utf-8')).hexdigest() if value else ''


def route_bus(device, direction='render'):
    """A supported driver-owned KS pin, never a user-editable endpoint name."""
    bus = device.get('route_bus')
    if (endpoint_kind(device) == 'virtual' and device.get('family') == 'voicemeeter'
            and device.get('route_kind') == 'voicemeeter'
            and device.get('route_status') == 'verified'
            and device.get('route_direction') == direction
            and type(bus) is int and bus in (1, 2, 3)):
        return bus
    return 0


def _vm_endpoint_pairs(endpoints, kind=0):
    maximum = kind if type(kind) is int and kind in (1, 2, 3) else 1
    rows = [e for e in endpoints if type(e.get('flow')) is int
            and type(e.get('state', e.get('endpoint_state'))) is int
            and e.get('state', e.get('endpoint_state')) == 1]
    pairs = []
    for bus in (2, 3, 1):
        if bus > maximum:
            continue
        groups = {endpoint_group(e) for e in rows if e.get('flow') == 0
                  and route_bus(e, 'render') == bus and endpoint_group(e)}
        for group in sorted(groups):
            renders = [e for e in rows if e.get('flow') == 0 and route_bus(e, 'render') == bus
                       and endpoint_group(e) == group]
            captures = [e for e in rows if e.get('flow') == 1 and route_bus(e, 'capture') == bus
                        and endpoint_group(e) == group]
            if len(renders) == len(captures) == 1:
                pairs.append((renders[0], captures[0], bus))
    return pairs


def voicemeeter_pairs(devices, endpoints, kind=0):
    """Verified WASAPI render/capture pairs; names are display-only."""
    pairs = []
    for render, capture, bus in _vm_endpoint_pairs(endpoints, kind):
        outputs = [d for d in devices if d.get('hostapi_name') == 'Windows WASAPI'
                   and d.get('max_output_channels', 0) > 0
                   and d.get('identity_status') == 'resolved'
                   and d.get('endpoint_flow') == 0 and d.get('endpoint_state') == 1
                   and d.get('endpoint_id') == render.get('id')
                   and route_bus(d, 'render') == bus
                   and endpoint_group(d) == endpoint_group(render)]
        if len(outputs) == 1:
            pairs.append((outputs[0], capture, bus))
    return pairs


def _cable_endpoint_pairs(endpoints):
    """Known driver sends paired to one capture; VB-CABLE exposes two inputs."""
    rows = [e for e in endpoints if isinstance(e, dict)]
    active = [e for e in rows if e.get('family') == 'vbcable'
              and endpoint_kind(e) == 'virtual' and e.get('id')
              and type(e.get('flow')) is int and e['flow'] in (0, 1)
              and type(e.get('state', e.get('endpoint_state'))) is int
              and e.get('state', e.get('endpoint_state')) == 1
              and not any(node.get('problem_code') not in (None, 0)
                          for node in [e, *(e.get('ancestry') or [])])]
    pairs = []
    for group in sorted({endpoint_group(e) for e in active if endpoint_group(e)}):
        renders = [e for e in active if endpoint_group(e) == group and e['flow'] == 0]
        captures = [e for e in active if endpoint_group(e) == group and e['flow'] == 1]
        factors = [e.get('endpoint_form_factor', e.get('form_factor')) for e in renders]
        unique_layout = len(renders) == 1 or (len(renders) == 2
            and all(type(value) is int for value in factors) and set(factors) == {1, 2})
        if unique_layout and renders and len(captures) == 1:
            # Standard Speaker and 16-channel Line inputs share one cable
            # capture. Each selected send still has exactly one recording peer.
            if all(sum(e.get('id') == selected['id'] for e in rows) == 1
                   for selected in (*renders, captures[0])):
                pairs.extend((render, captures[0]) for render in renders)
    return pairs


def cable_pairs(devices, endpoints):
    """Installed VB-CABLE endpoints only; no driver installation or renaming."""
    pairs = []
    for render, capture in _cable_endpoint_pairs(endpoints):
        outputs = [d for d in devices if d.get('hostapi_name') == 'Windows WASAPI'
                   and d.get('identity_status') == 'resolved'
                   and d.get('max_output_channels', 0) > 0
                   and d.get('endpoint_flow') == 0 and d.get('endpoint_state') == 1
                   and d.get('endpoint_id') == render['id'] and d.get('family') == 'vbcable'
                   and endpoint_kind(d) == 'virtual' and endpoint_group(d) == endpoint_group(render)]
        if len(outputs) == 1:
            pairs.append((outputs[0], capture))
    return sorted(pairs, key=lambda pair: (pair[0].get('endpoint_form_factor', pair[0].get('form_factor')) != 1,
                                           pair[0].get('endpoint_id', '')))


def standard_route_diagnosis(devices, mode, *, pair_count=0):
    """Explain missing pairs from metadata, without opening or installing audio."""
    if mode not in ('cable', 'voicemeeter'):
        raise ValueError('Unsupported standard route')
    family = 'vbcable' if mode == 'cable' else 'voicemeeter'
    title = 'VB-CABLE' if mode == 'cable' else 'Voicemeeter'
    rows = [row for row in devices if row.get('hostapi_name') == 'Windows WASAPI']
    known = [row for row in rows if row.get('family') == family and endpoint_kind(row) == 'virtual']
    renders = [row for row in known if row.get('endpoint_flow') == 0 and row.get('endpoint_state') == 1]
    captures = [row for row in known if row.get('endpoint_flow') == 1 and row.get('endpoint_state') == 1]
    unresolved = [row for row in rows if row.get('identity_status') != 'resolved'
                  or endpoint_kind(row) == 'unknown']
    if pair_count:
        code, message = 'paired', f'已确认 {pair_count} 组{title}线路。每一项同时显示发送端和 OBS 应选的录音端。'
        if mode == 'cable' and len(renders) > 1 and len(captures) == 1:
            message = f'已确认 VB-CABLE 的 {len(renders)} 个发送接口，共用一个录音端。每次只使用所选接口。'
    elif not rows:
        code, message = 'wasapi_missing', '尚未取得 Windows WASAPI 设备列表，请重新检测并选择 Windows WASAPI。'
    elif not known and unresolved:
        code, message = 'identity_pending', '部分端点身份尚未确认，暂不能安全配对。请先重新检测并查看音频诊断，无需重复安装声卡。'
    elif not known:
        code, message = 'not_detected', f'尚未检测到{title}的原厂设备。已安装时请先重启 Windows 并重新检测；首次使用再从原厂安装。'
    elif not renders:
        code, message = 'render_missing', f'已识别{title}，但发送端未启用或无法确认。请在 Windows 声音设置中检查播放端并重新检测。'
    elif not captures:
        code, message = 'capture_missing', f'已识别{title}发送端，但缺少应用可用的录音端。请检查 Windows 录音端是否启用，再重新检测。'
    elif mode == 'voicemeeter' and not any(row.get('route_status') == 'verified' for row in known):
        code, message = 'bus_unverified', 'Voicemeeter 已存在，但 B 总线的驱动拓扑尚未确认。请导出音频诊断；A 总线或硬件条扩展端口不会作为变声线路。'
    else:
        code, message = 'pair_conflict', f'{title}两端存在，但硬件分组、总线或端点身份不匹配。请重新检测并查看音频诊断，当前不会改选其他线路。'
    return dict(code=code, message=message, render_count=len(renders), capture_count=len(captures),
                unresolved_count=len(unresolved), pair_count=pair_count)


def read_voicemeeter_status(endpoints=None):
    """Inspect component/edition/endpoint availability without starting it."""
    result = dict(installed=False, running_kind=0, verified_buses=[], ready=False,
                  download_url=VOICEMEETER_DOWNLOAD_URL,
                  message='尚未检测到 Voicemeeter 控制组件，请安装官方版本并按提示重启。')
    remote = None
    try:
        remote = VoicemeeterRemote(allow_stopped=True)
        result.update(installed=True, running_kind=remote.kind)
        rows = WindowsAudio().endpoints() if endpoints is None else endpoints
        pairs = _vm_endpoint_pairs(rows, remote.kind)
        result['verified_buses'] = sorted({bus for _, _, bus in pairs})
        result['ready'] = bool(pairs)
        edition = VOICEMEETER_EDITIONS.get(remote.kind, 'Standard')
        if not pairs:
            result['message'] = f'已检测到 Voicemeeter {edition}，但尚未找到对应的完整 VAIO / B 总线。请检查官方驱动安装并按提示重启。'
        elif not remote.kind:
            result['message'] = 'Voicemeeter 已安装，应用配置时将启动 Standard 并使用 Input → Out B1。'
        else:
            result['message'] = f'Voicemeeter {edition} 已运行，支持的完整线路：' + '、'.join(f'B{bus}' for bus in result['verified_buses'])
        if remote.kind:
            result['engine'] = _voicemeeter_engine_status(remote)
            if not result['engine']['ready']:
                result['ready'] = False
                result['message'] = result['engine']['message']
        result['signal_verified'] = False
    except (OSError, ValueError) as exc:
        result['message'] = str(exc)
    finally:
        if remote is not None:
            remote.close()
    return result


def start_voicemeeter(kind=1):
    """Explicit user action; never switches a running mixer edition."""
    remote = VoicemeeterRemote(start=True, preferred_kind=kind)
    remote.close()
    return read_voicemeeter_status()


def _voicemeeter_engine_status(remote):
    """A clock prerequisite check is not proof that B1/B2/B3 carries audio."""
    return remote.engine_status()


def _legacy_mixer_backup(backup):
    """Recognize only the complete parameter footprint written by older clients.

    A bus number alone cannot identify its strip indexes across editions. The
    old snapshot includes every input strip's B send and every selected A send,
    which makes each of the three supported layouts unambiguous.
    """
    plan, snapshot = backup.get('plan') or {}, backup.get('vm') or {}
    bus = plan.get('bus')
    if plan.get('kind') != 'voicemeeter' or type(bus) is not int:
        return 0, None
    matches = []
    for kind, (hardware, strips, hardware_buses) in VOICEMEETER_LAYOUTS.items():
        if bus not in range(1, kind + 1):
            continue
        selected, output = hardware + bus - 1, hardware_buses + bus - 1
        expected = {f'Strip[{i}].B{bus}': float(i == selected) for i in range(strips)}
        expected.update({f'Strip[{selected}].A{i}': 0.0 for i in range(1, hardware_buses + 1)})
        expected.update({f'Strip[{selected}].B{i}': float(i == bus) for i in range(1, kind + 1)})
        expected.update({f'Strip[{selected}].Mute': 0.0, f'Strip[{selected}].Gain': 0.0,
                         f'Bus[{output}].Mute': 0.0, f'Bus[{output}].Gain': 0.0,
                         f'Bus[{output}].mode.normal': 1.0})
        modes = MIXER_MODES[:4] if kind == 1 else MIXER_MODES
        optional = {f'Bus[{output}].mode.{mode}' for mode in modes}
        if set(expected).issubset(snapshot) and set(snapshot).issubset(set(expected) | optional):
            expected.update({key: 0.0 for key in snapshot if key not in expected})
            matches.append((kind, expected))
    return matches[0] if len(matches) == 1 else (0, None)


def ensure_virtual_output_ready(output_device, *, route_mode='auto', capture_id='', voicemeeter_kind=0):
    """Explicit Start preflight. May launch VM, never rewrites a user's mixer."""
    if route_mode not in ('auto', 'independent', 'dubbing_compat', 'voicemeeter', 'cable'):
        return {'ready': False, 'kind': 'unknown', 'message': '未知音频方案，请重新选择。'}
    if route_mode in ('independent', 'dubbing_compat'):
        return {'ready': False, 'kind': route_mode, 'message': '声域虚拟麦必须通过已核验的 Feed 接口发送变声。'}
    if not isinstance(output_device, dict):
        return {'ready': False, 'kind': 'unknown', 'bus': 0,
                'message': '设备身份尚未确认，请重新检测音频设备后选择输出。'}
    if output_device.get('family') in ('voxmod_audio', 'dubbingaiaudio'):
        return {'ready': False, 'kind': 'independent', 'bus': 0,
                'message': '独立声卡必须使用已核验的 Feed 输出线路，不能将其播放端作为普通虚拟音频线。'}
    if route_mode == 'cable':
        try:
            pairs = cable_pairs([output_device], WindowsAudio().endpoints())
            matches = [(out, cap) for out, cap in pairs
                       if out.get('endpoint_id') == output_device.get('endpoint_id')
                       and capture_id and cap['id'] == capture_id]
            if len(matches) != 1:
                raise ValueError('VB-CABLE 播放端或录音端已变化，请重新检测并选择完整线路。')
            return dict(ready=True, kind='cable', bus=0, capture_id=matches[0][1]['id'],
                        capture_name=matches[0][1]['name'], signal_verified=False,
                        message='VB-CABLE 端点配对已确认；请在 OBS 中选择对应录音端并测试实际收音。')
        except (OSError, ValueError) as exc:
            return dict(ready=False, kind='cable', bus=0, message=str(exc))
    if output_device.get('family') != 'voicemeeter':
        if route_mode == 'voicemeeter':
            return {'ready': False, 'kind': 'voicemeeter', 'message': '当前为 Voicemeeter 方案，请选择已核验的 Voicemeeter 输出线路。'}
        return {'ready': True, 'kind': 'direct', 'bus': 0, 'message': ''}
    endpoint_id = output_device.get('endpoint_id')
    try:
        rows = WindowsAudio().endpoints()
        matches = [e for e in rows if e['id'] == endpoint_id and e['flow'] == 0]
        current = matches[0] if len(matches) == 1 else None
    except Exception:
        return {'ready': False, 'kind': 'voicemeeter', 'bus': 0,
                'message': '暂时无法核对虚拟声卡的硬件端点，请重新检测音频设备后重试；尚未更改电脑设置。'}
    bus = route_bus(current or {}, 'render')
    if not bus:
        return {'ready': False, 'kind': 'voicemeeter', 'bus': 0,
                'message': '此 Voicemeeter 扩展端口不能作为免费虚拟总线。请打开音频快速设置，选择 Input → Out B1。'}
    remote = None
    try:
        pairs = [(render, capture, number) for render, capture, number in _vm_endpoint_pairs(rows, 3)
                 if render.get('id') == current.get('id') and number == bus]
        if len(pairs) != 1 or (capture_id and pairs[0][1].get('id') != capture_id):
            return {'ready': False, 'kind': 'voicemeeter', 'bus': bus,
                    'message': 'Voicemeeter 播放端与录音总线不完整或已变化，请重新检测并一键配置。'}
        remote = VoicemeeterRemote(start=True, preferred_kind=voicemeeter_kind or bus)
        if voicemeeter_kind and remote.kind != voicemeeter_kind:
            return {'ready': False, 'kind': 'voicemeeter', 'bus': bus,
                    'message': 'Voicemeeter 运行版本与已保存配置不同，请重新一键配置。'}
        if bus > remote.kind:
            return {'ready': False, 'kind': 'voicemeeter', 'bus': bus,
                    'message': '当前运行的是普通版或较低版本，请打开音频快速设置重新匹配；普通版使用 Input → Out B1。'}
        engine = _voicemeeter_engine_status(remote)
        if not engine['ready']:
            return {'ready': False, 'kind': 'voicemeeter', 'bus': bus,
                    'engine': engine, 'signal_verified': False, 'message': engine['message']}
        changes = remote.changes(bus)
        # Also require A sends disabled to avoid speaker/loopback feedback.
        actual = {key: remote.get(key) for key in changes}
        mismatches = [key for key, value in changes.items()
                      if not math.isfinite(actual[key])
                      or (actual[key] <= -40 if key.endswith('.Gain') else abs(actual[key] - value) > .001)]
        if mismatches:
            return {'ready': False, 'kind': 'voicemeeter', 'bus': bus,
                    'message': f'Voicemeeter B{bus} 尚未连通，或正在混入原麦克风。请在音频快速设置点击“一键应用到电脑”，配置后即可开始。'}
        return {'ready': True, 'kind': 'voicemeeter', 'bus': bus, 'voicemeeter_kind': remote.kind,
                'capture_id': pairs[0][1]['id'], 'capture_name': pairs[0][1]['name'],
                'engine': engine, 'signal_verified': False,
                'message': f'Voicemeeter B{bus} 路由及音频时钟条件已确认；实际收音需在游戏 / OBS 中验证。'}
    except (OSError, ValueError) as exc:
        return {'ready': False, 'kind': 'voicemeeter', 'bus': bus, 'message': str(exc)}
    finally:
        if remote is not None:
            remote.close()


class DefaultAudioReadError(OSError):
    """A failed read must never look like a successfully observed empty role."""

    def __init__(self, operation, cause, *, flow=None, role=None):
        self.operation, self.flow, self.role = operation, flow, role
        value = getattr(cause, 'hresult', None)
        self.hresult = (value & 0xffffffff) if type(value) is int else None
        location = f'，方向 {flow} / 角色 {role}' if flow is not None else ''
        code = f'，HRESULT 0x{self.hresult:08X}' if self.hresult is not None else ''
        super().__init__(f'读取 Windows 默认音频设备失败（{operation}{location}{code}）：'
                         f'{cause}。请稍后重新检测；本次读取不能作为默认设备快照。')


class WindowsAudio:
    def __init__(self):
        if os.name != "nt":
            raise OSError("系统音频配置仅支持 Windows")
        from pycaw.pycaw import AudioUtilities
        from pycaw.constants import ERole
        self.api, self.roles = AudioUtilities, [ERole.eConsole, ERole.eMultimedia, ERole.eCommunications]

    def endpoints(self, *, state_mask=1):
        from .audio_hardware import windows_audio_endpoints
        return windows_audio_endpoints(state_mask=state_mask)

    def defaults(self):
        from comtypes import COMError
        try:
            enumerator = self.api.GetDeviceEnumerator()
        except Exception as exc:
            raise DefaultAudioReadError('GetDeviceEnumerator', exc) from exc
        result = {}
        for flow in (0, 1):
            for role in self.roles:
                key = f"{flow}:{role.value}"
                try:
                    endpoint = enumerator.GetDefaultAudioEndpoint(flow, role.value)
                except Exception as exc:
                    # Only this API's E_NOTFOUND means no default is available.
                    # Service/RPC failures and GetId failures invalidate the read.
                    # https://learn.microsoft.com/windows/win32/api/mmdeviceapi/nf-mmdeviceapi-immdeviceenumerator-getdefaultaudioendpoint
                    hresult = getattr(exc, 'hresult', None)
                    if (isinstance(exc, COMError) and type(hresult) is int
                            and hresult & 0xffffffff == 0x80070490):
                        result[key] = None
                        continue
                    raise DefaultAudioReadError(
                        'GetDefaultAudioEndpoint', exc, flow=flow, role=role.value) from exc
                try:
                    endpoint_id = endpoint.GetId()
                    if (not isinstance(endpoint_id, str) or not endpoint_id
                            or len(endpoint_id) > 4096 or any(ord(c) < 32 for c in endpoint_id)):
                        raise ValueError('默认音频设备返回了无效的端点标识')
                except Exception as exc:
                    raise DefaultAudioReadError(
                        'IMMDevice.GetId', exc, flow=flow, role=role.value) from exc
                result[key] = endpoint_id
        return result

    def set_default(self, endpoint, role):
        self.api.SetDefaultDevice(endpoint, [self.roles[role]])

    def set_endpoint_visibility(self, endpoint, enabled):
        """Explicit caller-validated endpoint action; never edits the registry.

        The installed pycaw exposes this private Windows PolicyConfig contract.
        Its HRESULT and fresh endpoint/default readback must both be checked by
        the guarded driver setup transaction; this is not an official stable API.
        """
        if (not isinstance(endpoint, str) or not endpoint or len(endpoint) > 4096
                or any(ord(char) < 32 for char in endpoint) or type(enabled) is not bool):
            raise ValueError('无效的音频端点启用参数')
        import comtypes
        from pycaw.api.policyconfig import IPolicyConfig
        from pycaw.constants import CLSID_CPolicyConfigClient
        ole = ctypes.WinDLL('ole32')
        ole.CoInitializeEx.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
        ole.CoInitializeEx.restype = ctypes.c_long
        ole.CoUninitialize.argtypes = []
        result = ole.CoInitializeEx(None, 0)
        if result < 0 and result != -2147417850:
            raise OSError('无法初始化音频端点配置接口')
        policy = None
        try:
            policy = comtypes.CoCreateInstance(CLSID_CPolicyConfigClient, IPolicyConfig, comtypes.CLSCTX_ALL)
            policy.SetEndpointVisibility(endpoint, enabled)
        finally:
            policy = None
            if result >= 0:
                ole.CoUninitialize()


@dataclass
class RoutePlan:
    input_key: str
    output_key: str
    input_name: str
    output_name: str
    capture_id: str
    capture_name: str
    playback_id: str
    playback_name: str
    kind: str
    bus: int = 0
    hostapi: str = "Windows WASAPI"
    input_endpoint_id: str = ''
    output_endpoint_id: str = ''
    audio_sink: dict | None = None
    voicemeeter_kind: int = 0


def make_plan(devices, endpoints, defaults, current_input="", *, voicemeeter_kind=None,
              prefer_independent=True, require_independent=False, route_mode='auto', current_output=''):
    if route_mode not in ('auto', 'independent', 'dubbing_compat', 'voicemeeter', 'cable'):
        raise ValueError('未知音频方案，请明确选择声域虚拟麦、兼容声卡或 Voicemeeter。')
    if route_mode != 'auto':
        prefer_independent = require_independent = route_mode in ('independent', 'dubbing_compat')
    from .runtime import legacy_device_key, parse_endpoint_key
    inputs = [d for d in devices if d['max_input_channels']]
    exact = [d for d in inputs if d['key'] == current_input] if current_input else []
    if len(exact) > 1:
        raise ValueError('所选麦克风的端点身份不唯一，请重新检测；不会按同名设备猜测')
    selected = exact[0] if exact else None
    if selected is None and current_input and parse_endpoint_key(current_input):
        raise ValueError('先前选择的麦克风端点当前不可用，请重新检测或明确选择另一支麦克风；不会自动改用其他设备')
    if selected is None and current_input:
        matches = [d for d in inputs if legacy_device_key(d) == current_input]
        if len(matches) == 1:
            selected = matches[0]
        elif len(matches) > 1:
            raise ValueError('旧配置对应多个同名输入，请按设备硬件身份重新选择麦克风')
        else:
            raise ValueError('先前选择的输入当前不可用，请明确重新选择麦克风；不会自动切换到其他设备')
    physical = [d for d in inputs if endpoint_kind(d) == 'physical'
                and d.get('identity_status') == 'resolved' and d.get('endpoint_id')
                and d.get('endpoint_flow') == 1 and d.get('endpoint_state') == 1]
    if selected is not None and selected not in physical:
        if endpoint_kind(selected) == 'virtual':
            raise ValueError('当前选择的是已识别的虚拟录音/回录端口，请选择你使用的麦克风；不会自动改用其他设备')
        raise ValueError('已找到所选输入，但当前接口没有提供可核对的硬件端点身份。请切换 Windows WASAPI 并重新选择，或保留手动配置；这不表示麦克风不存在')
    if selected is None:
        for role in ('1:2', '1:1', '1:0'):
            matches = [d for d in physical if d['endpoint_id'] == defaults.get(role)]
            if len(matches) == 1:
                selected = matches[0]
                break
        if selected is None and len(physical) == 1:
            selected = physical[0]
        if selected is None:
            if physical:
                raise ValueError('检测到多支实体麦克风，请先选择正在使用的一支；不会擅自切换到内置麦克风')
            if inputs:
                raise ValueError('已检测到录音输入，但尚未确认实体麦克风的硬件关联。请重新检测或在 Windows WASAPI 下选择输入；虚拟和身份待确认的端口仍保留在列表中')
            raise ValueError('当前音频接口未列出录音输入，请检查设备连接或启用状态后重新检测')
    api = selected['hostapi_name']
    render = [e for e in endpoints if e['flow'] == 0 and e.get('state', e.get('endpoint_state')) == 1
              and endpoint_kind(e) == 'physical']
    playback = next((e for e in render if e['id'] == defaults.get('0:1')), None)
    if playback is None and endpoint_group(selected):
        paired = [e for e in render if endpoint_group(e) == endpoint_group(selected)]
        if len(paired) == 1:
            playback = paired[0]
    if playback is None:
        playback = next((e for e in render if e['id'] == defaults.get('0:2')), None)
    if playback is None and len(render) == 1:
        playback = render[0]
    if playback is None:
        raise ValueError('无法唯一确认要使用的实体耳机/扬声器，请先将 Windows 默认播放设备设为目标耳机后重试')
    from .route_adapters import feed_candidates, compat_feed_candidates
    candidate_fn = compat_feed_candidates if route_mode == 'dubbing_compat' else feed_candidates
    feeds = candidate_fn(endpoints) if prefer_independent or require_independent else []
    if (prefer_independent or require_independent) and len(feeds) > 1 and api == 'Windows WASAPI':
        raise ValueError('检测到多个声域独立声卡，请先明确选择目标虚拟麦克风，不会自动替换设备')
    if (prefer_independent or require_independent) and feeds and api == 'Windows WASAPI':
        sink, capture = feeds[0]
        return RoutePlan(selected['key'], '', selected['name'], '声域虚拟麦 · 兼容输出' if route_mode == 'dubbing_compat' else '独立声卡 · Feed 输出',
                         capture['id'], capture['name'], playback['id'], playback['name'],
                         'dubbing_compat' if route_mode == 'dubbing_compat' else 'independent', 0, api, selected['endpoint_id'], '', sink)
    if require_independent:
        if api != 'Windows WASAPI':
            raise ValueError('声域独立虚拟麦使用 Windows WASAPI，请切换音频接口后重新检测；不会改用第三方声卡')
        raise ValueError('已识别实体麦克风，但声域虚拟麦尚未就绪。请点击“安装 / 修复声域声卡”，完成后重新检测；不会改用第三方声卡')
    if route_mode in ('voicemeeter', 'cable') and api != 'Windows WASAPI':
        raise ValueError('第三方声卡自动配置需要 Windows WASAPI 的硬件端点身份，请切换音频引擎后重试。')
    outputs = [d for d in devices if d['hostapi_name'] == api and d['max_output_channels']
               and d.get('identity_status') == 'resolved' and d.get('endpoint_flow') == 0
               and d.get('endpoint_state') == 1 and endpoint_kind(d) == 'virtual']
    pairs = []
    if route_mode in ('auto', 'cable'):
        pairs.extend(('cable', out, capture, 0) for out, capture in cable_pairs(outputs, endpoints))
    vm_kind = 0
    # Auto mode already prefers a cable. Do not load an unrelated mixer's DLL
    # merely to append candidates that cannot be selected on this path.
    if route_mode != 'cable' and (not pairs or current_output and not any(out['key'] == current_output for _, out, _, _ in pairs)):
        vm_kind = read_voicemeeter_kind() if voicemeeter_kind is None else voicemeeter_kind
        vm_kind = vm_kind if type(vm_kind) is int and vm_kind in (1, 2, 3) else 1
        pairs.extend(('voicemeeter', out, capture, bus)
                     for out, capture, bus in voicemeeter_pairs(outputs, endpoints, vm_kind))
    if current_output:
        pairs = [pair for pair in pairs if pair[1]['key'] == current_output]
        if not pairs:
            raise ValueError('所选变声线路已变化或缺少对应录音端，请重新检测并明确选择；不会自动切换到其他总线。')
    elif pairs and all(pair[0] == 'cable' for pair in pairs):
        # Prefer the documented Speaker pin over the alternate Line/16ch pin
        # only within one proven cable. Never choose between separate cables.
        destinations = {(capture['id'], endpoint_group(out)) for _, out, capture, _ in pairs}
        standard = [pair for pair in pairs if pair[1].get('endpoint_form_factor', pair[1].get('form_factor')) == 1]
        if len(destinations) == 1 and len(standard) == 1:
            pairs = standard
    if not pairs:
        if route_mode == 'cable':
            raise ValueError(standard_route_diagnosis(devices, 'cable')['message'])
        raise ValueError('麦克风已按硬件身份识别，但没有确认同接口下完整且受支持的虚拟声卡线路。请重新检测驱动和运行版本；未知线路不会按名称猜测')
    kind, out, capture, bus = pairs[0]
    if sum(candidate[0] == kind and candidate[3] == bus for candidate in pairs) != 1:
        raise ValueError('检测到多个同类虚拟声卡线路，不能唯一确认目标，请保留所需声卡后重新检测。')
    return RoutePlan(selected['key'], out['key'], selected['name'], out['name'], capture['id'],
                     capture['name'], playback['id'], playback['name'], kind, bus, api,
                     selected['endpoint_id'], out['endpoint_id'], voicemeeter_kind=vm_kind if kind == 'voicemeeter' else 0)


class VoicemeeterRemote:
    def __init__(self, *, allow_stopped=False, start=False, preferred_kind=1):
        if type(preferred_kind) is not int or preferred_kind not in VOICEMEETER_EDITIONS:
            raise ValueError('Voicemeeter 版本选择无效。')
        import winreg
        candidates = _voicemeeter_dll_candidates(winreg, os.environ)
        path = next((p for p in candidates if p.is_absolute() and p.is_file()), None)
        if path is None:
            raise ValueError("Voicemeeter 控制组件缺失，请重新安装官方版本并重启")
        self.dll = ctypes.CDLL(str(path))
        self.dll.VBVMR_GetParameterFloat.argtypes = [ctypes.c_char_p, ctypes.POINTER(ctypes.c_float)]
        self.dll.VBVMR_SetParameterFloat.argtypes = [ctypes.c_char_p, ctypes.c_float]
        self.dll.VBVMR_GetVoicemeeterType.argtypes = [ctypes.POINTER(ctypes.c_long)]
        self.dll.VBVMR_RunVoicemeeter.argtypes = [ctypes.c_long]
        if self.dll.VBVMR_Login() < 0:
            raise ValueError("无法连接 Voicemeeter，请关闭其他配置工具后重试")
        self.closed = False
        self.dll.VBVMR_IsParametersDirty()
        kind = ctypes.c_long()
        result = self.dll.VBVMR_GetVoicemeeterType(ctypes.byref(kind))
        if (result < 0 or kind.value not in (1, 2, 3)) and start:
            # Official RunVoicemeeter IDs 1/2/3 select Standard/Banana/Potato.
            # Never shut down/reset an existing mixer to switch its edition.
            if self.dll.VBVMR_RunVoicemeeter(preferred_kind) >= 0:
                for _ in range(30):
                    time.sleep(.1)
                    self.dll.VBVMR_IsParametersDirty()
                    result = self.dll.VBVMR_GetVoicemeeterType(ctypes.byref(kind))
                    if result == 0 and kind.value in (1, 2, 3):
                        break
        if result < 0 or kind.value not in (1, 2, 3):
            if allow_stopped:
                self.kind = 0
                return
            self.close()
            raise ValueError(f"Voicemeeter {VOICEMEETER_EDITIONS[preferred_kind]} 尚未运行，请在官方程序中启动该版本后重新检测。")
        self.kind = kind.value
        if start and self.kind < preferred_kind:
            self.close()
            raise ValueError('当前运行的 Voicemeeter 版本不支持所选总线，请重新检测或手动切换版本；不会自动关闭现有混音器。')

    def get(self, key):
        value = ctypes.c_float()
        if self.dll.VBVMR_GetParameterFloat(key.encode("ascii"), ctypes.byref(value)) != 0:
            raise ValueError("无法读取 Voicemeeter 参数：" + key)
        if not math.isfinite(value.value):
            raise ValueError('Voicemeeter 返回了无效参数，请重新连接混音器：' + key)
        return value.value

    def get_string(self, key):
        function = self.dll.VBVMR_GetParameterStringW
        function.argtypes = [ctypes.c_char_p, ctypes.c_wchar_p]
        function.restype = ctypes.c_long
        value = ctypes.create_unicode_buffer(1024)
        if function(key.encode('ascii'), value) != 0:
            raise ValueError('无法读取 Voicemeeter 音频设备状态：' + key)
        return value.value

    def engine_status(self):
        result = dict(ready=False, connected=False, version=None, a1_name='',
                      a1_sample_rate=None, clock_source='unknown', signal_verified=False)
        try:
            if self.dll.VBVMR_IsParametersDirty() < 0:
                raise ValueError('Voicemeeter 控制连接已断开，请启动混音器后重新检测。')
            kind = ctypes.c_long()
            if self.dll.VBVMR_GetVoicemeeterType(ctypes.byref(kind)) != 0 or kind.value != self.kind:
                raise ValueError('Voicemeeter 运行版本已变化，请重新检测并配置。')
            result['connected'] = True
            version = None
            try:
                function = self.dll.VBVMR_GetVoicemeeterVersion
                function.argtypes = [ctypes.POINTER(ctypes.c_long)]
                function.restype = ctypes.c_long
                value = ctypes.c_long()
                if function(ctypes.byref(value)) == 0:
                    decoded = tuple((value.value >> shift) & 255 for shift in (24, 16, 8, 0))
                    if decoded[0] == self.kind:
                        version = decoded
                        result['version'] = '.'.join(map(str, version))
            except (AttributeError, OSError):
                pass  # Unknown versions require a functioning A1 clock.
            name = self.get_string('Bus[0].device.name').strip()
            rate = self.get('Bus[0].device.sr')
            result.update(a1_name=name, a1_sample_rate=rate)
            if name:
                if not 8000 <= rate <= 384000:
                    raise ValueError('Voicemeeter 的 A1 已选择设备，但未报告有效采样率，音频主时钟尚未就绪。请在 Voicemeeter 右上角 A1 重新选择可用的实际耳机 / 扬声器，再重新检测并一键应用。')
                result.update(ready=True, clock_source='a1_device',
                              message='Voicemeeter A1 已报告有效采样率；实际音频送达尚未回读验证。')
            elif version is not None and version[1:] >= (1, 1, 0):
                # Internal clock was introduced in 1/2/3.1.1.0 (Feb 2024).
                # Option.sr is only a preference, never evidence of audio flow.
                result.update(ready=True, clock_source='internal_capable',
                              message='此版 Voicemeeter 支持未选择 A1 时的内部时钟；实际音频送达尚未回读验证。')
            else:
                raise ValueError('当前 Voicemeeter 版本未确认支持内部时钟，且 A1 未选择输出设备。请在 Voicemeeter 右上角 A1 选择实际耳机 / 扬声器；或从官方入口升级到支持内部时钟的新版。完成后重新检测并一键应用。')
        except (AttributeError, OSError, ValueError) as exc:
            result['message'] = str(exc)
        return result

    def set(self, key, value):
        if self.dll.VBVMR_SetParameterFloat(key.encode("ascii"), value) != 0:
            raise ValueError("无法设置 Voicemeeter 参数：" + key)

    def changes(self, bus):
        if bus not in range(1, self.kind + 1):
            raise ValueError("当前运行的 Voicemeeter 不支持此总线，请重新检测；普通版请选择 Input → Out B1")
        hardware, strips, hardware_buses = VOICEMEETER_LAYOUTS[self.kind]
        selected = hardware + bus - 1
        bus_index = hardware_buses + bus - 1
        changes = {f"Strip[{i}].B{bus}": float(i == selected) for i in range(strips)}
        changes.update({f'Strip[{i}].Solo': 0.0 for i in range(strips)})
        if self.kind >= 2:
            changes[f'recorder.B{bus}'] = 0.0
        changes[f"Bus[{bus_index}].mode.normal"] = 1.0
        for a in range(1, hardware_buses + 1):
            changes[f"Strip[{selected}].A{a}"] = 0.0
        for b in range(1, 1 + (1 if self.kind == 1 else 2 if self.kind == 2 else 3)):
            changes[f"Strip[{selected}].B{b}"] = float(b == bus)
        changes.update({f"Strip[{selected}].Mute": 0.0, f"Strip[{selected}].Gain": 0.0,
                        f"Bus[{bus_index}].Mute": 0.0, f"Bus[{bus_index}].Gain": 0.0})
        return changes

    def snapshot_changes(self, changes, bus):
        snapshot = {key: self.get(key) for key in changes}
        hardware_buses = VOICEMEETER_LAYOUTS[self.kind][2]
        prefix = f'Bus[{hardware_buses + bus - 1}].mode.'
        if snapshot.get(prefix + 'normal') == 0:
            # Modes are mutually exclusive: restoring just normal=0 would lose
            # the original Amix/Composite/etc selection after normal was enabled.
            modes = MIXER_MODES[:4] if self.kind == 1 else MIXER_MODES
            snapshot.update({prefix + mode: self.get(prefix + mode) for mode in modes})
        return snapshot

    def close(self):
        if not self.closed:
            self.dll.VBVMR_Logout()
            self.closed = True


def restore_default_roles(audio, original, applied, *, recovery=None, save_recovery=None,
                          before_write=None):
    """Restore exact owned roles, accounting for Console/Multimedia coupling.

    Each write intent is durable before Windows can change either coupled role.
    Only readback of that exact endpoint is attributed to our write. An unrelated
    selection is never adopted as ownership, including after an interrupted run.
    """
    roles = tuple(f'{flow}:{role}' for flow in (0, 1) for role in range(3))

    def defaults(value):
        if (not isinstance(value, dict) or set(value) != set(roles)
                or any(item is not None and (not isinstance(item, str) or not item
                    or len(item) > 4096 or any(ord(char) < 32 for char in item))
                    for item in value.values())):
            raise ValueError('无法完整确认默认音频角色，恢复记录已保留。')
        return dict(value)

    def affected(key):
        flow, role = key.split(':')
        return (f'{flow}:0', f'{flow}:1') if role in ('0', '1') else (key,)

    previous, intent = None, None
    if recovery is not None:
        try:
            if not isinstance(recovery, dict):
                raise ValueError()
            previous = dict(expected=defaults(recovery['expected']), target=defaults(recovery['target']))
            intent = recovery.get('intent')
            if intent is not None and (not isinstance(intent, dict) or set(intent) != {'role', 'endpoint'}
                    or intent['role'] not in roles or not isinstance(intent['endpoint'], str)
                    or not intent['endpoint'] or len(intent['endpoint']) > 4096
                    or any(ord(char) < 32 for char in intent['endpoint'])
                    or intent['endpoint'] != previous['target'][intent['role']]):
                raise ValueError()
        except (KeyError, TypeError, ValueError):
            raise ValueError('默认角色恢复进度无效，原记录已保留。') from None

    expected = defaults(audio.defaults())
    target = dict(expected)
    for key in roles:
        if previous and ((expected[key] == previous['expected'][key]
                          and expected[key] != previous['target'][key])
                         or intent is not None and key in affected(intent['role'])
                         and expected[key] == intent['endpoint']):
            target[key] = previous['target'][key]
        elif key in original and key in applied and expected[key] == applied[key]:
            target[key] = original[key]

    def endpoint(key):
        flow = int(key[0])
        candidates = [row for row in audio.endpoints()
                      if row.get('id', row.get('endpoint_id')) == target[key]
                      and row.get('flow', row.get('endpoint_flow')) == flow
                      and row.get('state', row.get('endpoint_state')) == 1]
        if not target[key] or len(candidates) != 1:
            raise ValueError('原默认设备当前不可用，请在 Windows 选择可用设备后重试；恢复记录已保留。')

    for key in roles:
        if expected[key] != target[key]:
            endpoint(key)  # Preflight all restoration targets before any write.

    def persist(intent=None):
        state = dict(expected=dict(expected), target=dict(target), intent=intent)
        if save_recovery is not None:
            save_recovery(state)

    seen = set()
    for _ in range(3):
        if expected == target:
            return dict(defaults=expected,
                        preserved=[key for key in original if target[key] != original[key]])
        signature = tuple(expected[key] for key in roles)
        if signature in seen:
            break
        seen.add(signature)
        for key in roles:
            if expected[key] == target[key]:
                continue
            if before_write is not None:
                before_write()
            endpoint(key)
            if defaults(audio.defaults()) != expected:
                raise ValueError('恢复期间默认设备被其他程序修改，已保留该选择和恢复记录。')
            persist(dict(role=key, endpoint=target[key]))
            failure = None
            try:
                audio.set_default(target[key], int(key[-1]))
            except Exception as error:
                failure = error
            actual = defaults(audio.defaults())
            external = [role for role in roles if actual[role] != expected[role]
                        and not (role in affected(key) and actual[role] == target[key])]
            for role in roles:
                if role not in external:
                    expected[role] = actual[role]
            persist()  # Unknown third endpoints remain outside our ownership.
            if external:
                raise ValueError('恢复期间默认设备出现第三方选择，已保留该选择和恢复记录。')
            if failure is not None:
                raise failure
            if expected[key] != target[key]:
                raise ValueError('Windows 尚未读回原默认音频角色，恢复记录已保留。')
    raise ValueError('Windows 的 Console / 多媒体角色联动，未能精确恢复不同的原角色；恢复记录已保留。')


class RouteController:
    def __init__(self, audio=None, root=None, remote_factory=None, driver_verifier=None):
        self.audio = audio or WindowsAudio()
        self.path = (root or user_root()) / "audio-route-backup.json"
        self.remote_factory = remote_factory
        self.driver_verifier = driver_verifier

    def _remote(self, kind=1):
        remote = self.remote_factory() if self.remote_factory else VoicemeeterRemote(start=True, preferred_kind=kind)
        if remote.kind != kind:
            remote.close()
            raise ValueError('Voicemeeter 运行版本与音频配置备份不同，尚未修改混音参数。请启动原版本或重新检测配置。')
        return remote

    @staticmethod
    def confirm_mixer(remote, changes):
        # Remote writes are asynchronous. Logout before this acknowledgement can
        # discard the queued values, including a user's original restore route.
        for _ in range(20):
            remote.dll.VBVMR_IsParametersDirty()
            if all(abs(remote.get(key) - value) < .001 for key, value in changes.items()):
                return
            time.sleep(.05)
        raise ValueError("Voicemeeter 未确认路由设置，请保持它运行并重试；原配置备份已保留")

    def validate(self, plan):
        """Re-read hardware immediately before changing any system setting."""
        from .runtime import parse_endpoint_key
        if plan.kind in ('independent', 'dubbing_compat'):
            from .voxmod_audio_descriptor import SINK_KIND as NATIVE_SINK_KIND
            from .compat_audio_descriptor import SINK_KIND as COMPAT_SINK_KIND
            expected = NATIVE_SINK_KIND if plan.kind == 'independent' else COMPAT_SINK_KIND
            if not isinstance(plan.audio_sink, dict) or plan.audio_sink.get('kind') != expected:
                raise ValueError('音频方案与虚拟麦传输类型不一致，请重新配置；不会改用其他驱动')
        rows = self.audio.endpoints()
        def active(endpoint_id, flow, kind):
            matches = [e for e in rows if e.get('id') == endpoint_id]
            if len(matches) != 1:
                raise ValueError('音频设备已变化或身份不唯一，请重新检测；尚未更改电脑设置')
            row = matches[0]
            if (type(row.get('flow')) is not int or row['flow'] != flow
                    or row.get('state', row.get('endpoint_state')) != 1
                    or endpoint_kind(row) != kind):
                raise ValueError('音频端点的硬件身份、方向或启用状态已变化，请重新检测')
            return row
        mic = active(plan.input_endpoint_id, 1, 'physical')
        capture = active(plan.capture_id, 1, 'virtual')
        active(plan.playback_id, 0, 'physical')
        if plan.kind in ('independent', 'dubbing_compat'):
            from .route_adapters import validate_feed_sink
            validated = validate_feed_sink(plan.audio_sink, rows)
            if (plan.output_key or plan.output_endpoint_id or plan.hostapi != 'Windows WASAPI'
                    or validated['id'] != plan.capture_id
                    or parse_endpoint_key(plan.input_key) != (plan.hostapi, mic['id'], 1)):
                raise ValueError('独立声卡线路不能冒充播放端设备，请重新检测配置')
            if self.driver_verifier is None:
                if plan.kind == 'dubbing_compat':
                    from .driver_install import verify_installed_driver_identity
                else:
                    from .voxmod_driver_install import verify_installed_driver_identity
                verify_installed_driver_identity()
            else:
                self.driver_verifier()
            return
        if plan.audio_sink is not None:
            raise ValueError('普通声卡线路不能附带独立输出参数')
        output = active(plan.output_endpoint_id, 0, 'virtual')
        for key, endpoint_id, flow in ((plan.input_key, mic['id'], 1),
                                       (plan.output_key, output['id'], 0)):
            parsed = parse_endpoint_key(key)
            if parsed != (plan.hostapi, endpoint_id, flow):
                raise ValueError('应用内设备与 Windows 硬件端点不一致，请重新检测')
        group = endpoint_group(output)
        if not group or group != endpoint_group(capture):
            raise ValueError('虚拟声卡的播放端与录音端不属于同一驱动设备，请重新检测')
        if plan.kind == 'voicemeeter':
            if (route_bus(output, 'render') != plan.bus
                    or route_bus(capture, 'capture') != plan.bus or plan.bus not in (1, 2, 3)):
                raise ValueError('Voicemeeter 的实际总线与配置不一致，请重新检测')
            pairs = [(out, cap, bus) for out, cap, bus in _vm_endpoint_pairs(rows, 3)
                     if out.get('id') == output['id'] and cap.get('id') == capture['id'] and bus == plan.bus]
            if len(pairs) != 1:
                raise ValueError('Voicemeeter 的总线端点不唯一或不完整，请重新检测')
            running_kind = read_voicemeeter_kind()
            expected_kind = plan.voicemeeter_kind or max(1, running_kind)
            if ((running_kind and running_kind != expected_kind) or plan.bus > expected_kind):
                raise ValueError('Voicemeeter 当前运行版本已变化，无法使用所选总线，请重新检测')
        elif plan.kind == 'cable':
            if any(e.get('family') != 'vbcable' for e in (output, capture)):
                raise ValueError('VB-CABLE 驱动身份未确认，请重新检测')
            matched = [(out, cap) for out, cap in _cable_endpoint_pairs(rows)
                       if out['id'] == output['id'] and cap['id'] == capture['id']]
            if len(matched) != 1:
                raise ValueError('VB-CABLE 驱动或端点状态已变化，请重新检测')
        else:
            raise ValueError('尚未支持此虚拟声卡的自动线路配置')

    def apply(self, plan, app_settings=None, *, change_defaults=True):
        if type(change_defaults) is not bool:
            raise ValueError('默认设备选项格式无效')
        if self.path.exists():
            raise ValueError("已有音频配置备份。请先恢复原设置，再应用新的方案")
        self.validate(plan)
        remote = None
        defaults = self.audio.defaults()
        if change_defaults and (set(defaults) != {f'{flow}:{role}' for flow in (0, 1) for role in range(3)}
                or any(not isinstance(value, str) or not value for value in defaults.values())):
            raise ValueError('无法完整备份六个默认音频角色，尚未更改电脑设置；请先连接并启用原输入输出设备')
        backup = {"schema": 2, "defaults": defaults, "defaults_changed": change_defaults,
                  "vm": {}, "plan": asdict(plan)}
        backup["app_settings"] = app_settings or {}
        try:
            changes = {}
            if plan.kind == "voicemeeter":
                remote = self._remote(plan.voicemeeter_kind or max(1, read_voicemeeter_kind()))
                engine = _voicemeeter_engine_status(remote)
                if not engine['ready']:
                    raise ValueError(engine['message'])
                changes = remote.changes(plan.bus)
                backup['vm_kind'] = remote.kind
                backup["vm"] = (remote.snapshot_changes(changes, plan.bus) if hasattr(remote, 'snapshot_changes')
                                else {key: remote.get(key) for key in changes})
                backup['vm_applied'] = dict(changes)
                # Mutually exclusive modes implicitly clear the other modes.
                backup['vm_applied'].update({key: 0.0 for key in backup['vm']
                                             if '.mode.' in key and key not in changes})
            atomic_json(self.path, backup)
            for k, v in changes.items():
                remote.set(k, v)
            if change_defaults:
                for role in range(3):
                    self.audio.set_default(plan.capture_id, role)
                    self.audio.set_default(plan.playback_id, role)
                current = self.audio.defaults()
                if any(current[f"1:{r}"] != plan.capture_id or current[f"0:{r}"] != plan.playback_id for r in range(3)):
                    raise ValueError("Windows 没有接受默认设备设置")
            if remote:
                self.confirm_mixer(remote, changes)
        except Exception:
            if self.path.exists():
                self._restore(backup, remote)
            raise
        finally:
            if remote:
                remote.close()

    def _restore(self, backup, remote=None, *, finalize=True):
        errors = []
        owned = None
        # The saved defaults are restoration targets, not permission to replace
        # selections made after setup.  The plan records the only two endpoint
        # values this operation installed.  Older unreadable/partial ownership
        # information must stay available for support instead of guessing.
        plan = backup.get('plan')
        if (not isinstance(plan, dict) or any(not isinstance(plan.get(key), str)
                or not plan[key] or len(plan[key]) > 4096
                or any(ord(char) < 32 for char in plan[key])
                for key in ('capture_id', 'playback_id'))):
            raise ValueError('部分原设置未恢复，备份已保留：无法确认本次配置的端点，请联系技术支持')
        applied = {'1': plan['capture_id'], '0': plan['playback_id']}
        if backup.get("vm"):
            try:
                expected_kind = backup.get('vm_kind') or plan.get('voicemeeter_kind')
                legacy_applied = None
                if not expected_kind:
                    expected_kind, legacy_applied = _legacy_mixer_backup(backup)
                if type(expected_kind) is not int or expected_kind not in VOICEMEETER_EDITIONS:
                    raise ValueError('原 Voicemeeter 备份未记录混音器版本，已保留备份；请联系技术支持，不能按总线索引猜测恢复。')
                owned = self._remote(expected_kind) if remote is None else None
                active = remote or owned
                if active.kind != expected_kind:
                    raise ValueError('Voicemeeter 版本已变化，原混音备份已保留。')
                # Restore radio-mode zeroes before its original selected mode.
                items = sorted(backup['vm'].items(), key=lambda item: '.mode.' in item[0] and item[1] >= .5)
                applied_vm = backup.get('vm_applied', legacy_applied)
                restore_values = {}
                # Snapshot before restoring any mutually-exclusive mode.
                current_vm = {key: active.get(key) for key, _ in items}
                changed_modes = {key.partition('.mode.')[0] for key in current_vm
                                 if '.mode.' in key and isinstance(applied_vm, dict)
                                 and (key not in applied_vm or abs(current_vm[key] - applied_vm[key]) >= .001)}
                for k, v in items:
                    if '.mode.' in k and k.partition('.mode.')[0] in changed_modes:
                        continue
                    if isinstance(applied_vm, dict) and (k not in applied_vm or abs(current_vm[k] - applied_vm[k]) >= .001):
                        continue  # User changed this setting after setup.
                    active.set(k, v)
                    restore_values[k] = v
                self.confirm_mixer(active, restore_values)
            except Exception as exc:
                errors.append(str(exc))
            finally:
                if owned:
                    owned.close()
        if backup.get('defaults_changed', True):
            try:
                def save_recovery(value):
                    backup['default_restore_recovery'] = value
                    atomic_json(self.path, backup)
                restore_default_roles(self.audio, backup['defaults'],
                    {key: applied[key[0]] for key in backup['defaults']},
                    recovery=backup.get('default_restore_recovery'), save_recovery=save_recovery)
            except Exception as exc:
                errors.append(str(exc))
        if errors:
            raise ValueError("部分原设置未恢复，备份已保留：" + "; ".join(errors))
        if finalize:
            self.path.unlink(missing_ok=True)

    def read_backup(self):
        try:
            backup = json.loads(self.path.read_text(encoding='utf-8'))
            if (backup.get('schema') not in (1, 2) or not isinstance(backup.get('defaults'), dict)
                    or not isinstance(backup.get('vm'), dict)
                    or not isinstance(backup.get('app_settings', {}), dict)):
                raise ValueError('unknown backup schema')
            if 'defaults_changed' in backup and type(backup['defaults_changed']) is not bool:
                raise ValueError('unknown default ownership')
            if (backup['schema'] == 2 and backup.get('defaults_changed', True)
                    and set(backup['defaults']) != {f'{flow}:{role}' for flow in (0, 1) for role in range(3)}):
                raise ValueError('incomplete role backup')
            for key, endpoint in backup['defaults'].items():
                if not re.fullmatch(r'[01]:[012]', key) or (endpoint is not None and not isinstance(endpoint, str)):
                    raise ValueError('unknown default role')
            for key, value in backup['vm'].items():
                mode_names = '|'.join(MIXER_MODES)
                if (not re.fullmatch(r'(?:(Strip|Bus)\[[0-9]{1,2}\]\.(?:[AB][1-5]|Mute|Solo|Gain|mode\.(?:' + mode_names + r'))|recorder\.B[1-3])', key)
                        or isinstance(value, bool) or not isinstance(value, (int, float))
                        or not math.isfinite(value)):
                    raise ValueError('unknown mixer parameter')
            if 'vm_kind' in backup and (type(backup['vm_kind']) is not int or backup['vm_kind'] not in VOICEMEETER_EDITIONS):
                raise ValueError('unknown mixer edition')
            if 'vm_applied' in backup:
                applied = backup['vm_applied']
                if (not isinstance(applied, dict) or set(applied) != set(backup['vm'])
                        or any(isinstance(value, bool) or not isinstance(value, (int, float))
                               or not math.isfinite(value) for value in applied.values())):
                    raise ValueError('unknown applied mixer settings')
            return backup
        except (OSError, ValueError, TypeError, AttributeError) as exc:
            raise ValueError('无法确认现有音频备份格式，已保留且不会覆盖；请联系技术支持恢复原设置') from exc

    def reconfigure(self, plan, app_settings=None, *, change_defaults=True):
        """One user action, retaining the original settings across route changes."""
        if type(change_defaults) is not bool:
            raise ValueError('默认设备选项格式无效')
        self.validate(plan)
        original_settings = app_settings or {}
        if self.path.exists():
            backup = self.read_backup()
            original_settings = backup.get('app_settings', {})
            # Restore must acknowledge every mixer write before a new backup can
            # be made. Any failure retains the existing original snapshot.
            self._restore(backup)
        self.apply(plan, original_settings, change_defaults=change_defaults)

    def restore(self, *, finalize=True):
        """Restore owned system settings; a dialog can defer backup cleanup.

        App preferences and capture visibility are separate persistent phases.
        Retain the original snapshot until those phases also acknowledge success.
        """
        if type(finalize) is not bool:
            raise ValueError('恢复完成选项格式无效')
        if not self.path.exists():
            raise ValueError("没有需要恢复的音频备份")
        backup = self.read_backup()
        self._restore(backup, finalize=finalize)
        if not finalize:
            backup['route_restore_phase'] = 'route_restored'
            atomic_json(self.path, backup)
        return backup.get("app_settings", {})

    def complete_restore(self):
        """Remove an acknowledged route backup after the caller commits all phases."""
        backup = self.read_backup()
        if backup.get('route_restore_phase') != 'route_restored':
            raise ValueError('原音频线路尚未确认恢复，备份已保留')
        self.path.unlink()
