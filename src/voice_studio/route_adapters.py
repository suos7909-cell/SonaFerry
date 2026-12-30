"""VoxMod-owned route identity. Draft drivers are never usable candidates."""
from __future__ import annotations
import re
from .voxmod_audio_descriptor import (DESCRIPTOR, DESCRIPTOR_ID, SINK_KIND,
    normalize_sink, require_wire_descriptor, validate_capture, driver_node, hardware_group as _raw_group)

def normalize_feed_sink(spec):
    # Route selection is used by the GUI; transport/PCM code belongs to the
    # authorized inference worker and must not enter the GUI dependency graph.
    from .compat_audio_descriptor import SINK_KIND as COMPAT_SINK_KIND, normalize_sink as normalize_compat_sink
    if isinstance(spec, dict) and spec.get('kind') == COMPAT_SINK_KIND:
        return normalize_compat_sink(spec)
    return normalize_sink(spec)


def hardware_group(row):
    actual = _raw_group(row)
    if actual:
        return actual
    if row.get('pnp_instance_id') or row.get('adapter_id'):
        return None
    cached = row.get('hardware_group')
    return cached if isinstance(cached, str) and re.fullmatch('sha256:[a-f0-9]{64}', cached) else None


def feed_candidates(rows, *, descriptor=DESCRIPTOR):
    try:
        require_wire_descriptor(descriptor)
    except ValueError:
        return []
    if not isinstance(rows, (list, tuple)) or any(not isinstance(r, dict) for r in rows):
        return []
    result = []
    for row in rows:
        identifier = row.get('id', row.get('endpoint_id'))
        flow = row.get('flow', row.get('endpoint_flow'))
        state = row.get('state', row.get('endpoint_state'))
        group = hardware_group(row)
        if (not identifier or row.get('endpoint_id', identifier) != identifier
                or type(flow) is not int or flow != 1 or row.get('endpoint_flow', flow) != flow
                or type(state) is not int or state != 1 or row.get('endpoint_state', state) != state
                or row.get('family') != 'voxmod_audio' or row.get('classification') != 'virtual'
                or row.get('route_kind') != SINK_KIND or row.get('route_direction') != 'capture'
                or row.get('route_status') != 'verified' or row.get('driver_descriptor_id') != DESCRIPTOR_ID
                or not group or sum(r.get('id', r.get('endpoint_id')) == identifier for r in rows) != 1):
            continue
        peers = [r for r in rows if hardware_group(r) == group and r.get('family') == 'voxmod_audio'
                 and r.get('flow', r.get('endpoint_flow')) == 1]
        if len(peers) != 1:
            continue
        spec = dict(kind=SINK_KIND, descriptor_id=DESCRIPTOR_ID,
                    capture_endpoint_id=identifier, hardware_group=group)
        try:
            result.append((normalize_sink(spec), row))
        except ValueError:
            continue
    return result


def validate_feed_sink(spec, rows, *, descriptor=DESCRIPTOR):
    from .compat_audio_descriptor import SINK_KIND as COMPAT_SINK_KIND
    if isinstance(spec, dict) and spec.get('kind') == COMPAT_SINK_KIND:
        return validate_compat_feed_sink(spec, rows)
    spec = normalize_sink(spec)
    require_wire_descriptor(descriptor)
    matches = [row for candidate, row in feed_candidates(rows, descriptor=descriptor) if candidate == spec]
    if len(matches) != 1:
        raise ValueError('声域独立声卡端点、驱动或启用状态已变化，不会改用其他线路')
    return dict(matches[0])


def native_feed_capture_inventory():
    """List active MMDevice captures for Feed, which has no PortAudio output."""
    from .audio_hardware import windows_audio_endpoints

    return [{
        'name': row.get('name') or '声域虚拟麦',
        'endpoint_id': spec['capture_endpoint_id'],
        'endpoint_flow': 1,
        'endpoint_state': 1,
        'classification': 'virtual',
        'family': 'voxmod_audio',
        'route_kind': SINK_KIND,
        'route_direction': 'capture',
        'route_status': 'verified',
        'driver_descriptor_id': DESCRIPTOR_ID,
        'hardware_group': spec['hardware_group'],
    } for spec, row in feed_candidates(windows_audio_endpoints())]


def feed_preflight(spec, rows):
    from .compat_audio_descriptor import SINK_KIND as COMPAT_SINK_KIND
    if isinstance(spec, dict) and spec.get('kind') == COMPAT_SINK_KIND:
        return compat_feed_preflight(spec, rows)
    spec = normalize_sink(spec)
    row = validate_capture(spec, rows)
    from .voxmod_driver_install import verify_installed_driver_identity, capture_endpoint_status
    proof = verify_installed_driver_identity()
    node = driver_node(row, DESCRIPTOR)
    instance = str((node or {}).get('instance_id') or (node or {}).get('pnp_instance_id') or '')
    if (not isinstance(proof, dict) or proof.get('verified') is not True
            or proof.get('catalog_trusted') is not True
            or proof.get('descriptor_id') != DESCRIPTOR_ID
            or proof.get('package_sha256') != DESCRIPTOR.package_sha256
            or proof.get('driver_version') != DESCRIPTOR.driver_version
            or str(proof.get('hardware_id', '')).casefold() != DESCRIPTOR.hardware_id.casefold()
            or str(proof.get('service', '')).casefold() != DESCRIPTOR.service.casefold()
            or not instance or str(proof.get('instance_id', '')).casefold() != instance.casefold()):
        raise ValueError('声域独立驱动尚未完成已安装签名包核验')
    # An active MMDevice plus a started PnP node does not prove the Audio Engine
    # can use it (e.g. a KS device ACL denying LocalService).  This is a readonly
    # IAudioClient format/period probe; it never initializes a capture stream.
    status = capture_endpoint_status()
    if not isinstance(status, dict):
        raise ValueError('声域虚拟麦音频检查未返回有效状态，请重新检测或修复声卡')
    if status.get('status') != 'ready':
        return dict(status, ready=False, kind=SINK_KIND, bus=0,
                    message=status.get('message') or '声域虚拟麦音频接口尚不可用，请重新检测或修复声卡')
    preflight = status.get('audio_client_preflight')
    if (status.get('verified') is not True or status.get('driver_ready') is not True
            or status.get('audio_ready') is not True
            or str(status.get('instance_id', '')).casefold() != instance.casefold()
            or status.get('capture_endpoint_id') != spec['capture_endpoint_id']
            or status.get('hardware_group') != spec['hardware_group']
            or status.get('audio_sink') != spec
            or not isinstance(preflight, dict) or preflight.get('verified') is not True
            or preflight.get('endpoint_id') != spec['capture_endpoint_id']
            or preflight.get('scope') != 'shared_audio_client_readonly_preflight'
            or preflight.get('stream_initialized') is not False
            or preflight.get('captured_audio_verified') is not False):
        raise ValueError('声域虚拟麦音频检查的端点或驱动身份发生变化，请重新检测；未开始变声')
    return dict(status, ready=True, kind=SINK_KIND, bus=0,
                message='声域虚拟麦音频接口检查通过，不代表游戏已读取声音。请在游戏或直播软件中选择“声域虚拟麦”，并测试收音。')


def compat_feed_candidates(rows):
    from . import compat_audio_descriptor as compat
    if not isinstance(rows, (list, tuple)) or any(not isinstance(row, dict) for row in rows):
        return []
    result = []
    for row in rows:
        group = compat.hardware_group(row)
        # UI receives a privacy-preserving inventory proof, not raw PnP paths.
        # This only lists candidates. Apply/Start still require fresh full
        # endpoint metadata and package trust via validate/preflight below.
        if group is None and not row.get('pnp_instance_id') and not row.get('adapter_id'):
            cached = row.get('hardware_group')
            if isinstance(cached, str) and re.fullmatch('sha256:[a-f0-9]{64}', cached):
                group = cached
        spec = dict(kind=compat.SINK_KIND, descriptor_id=compat.DESCRIPTOR_ID,
                    capture_endpoint_id=row.get('id', row.get('endpoint_id')), hardware_group=group)
        try:
            spec = compat.normalize_sink(spec)
            if compat.driver_node(row) is not None:
                selected = compat.validate_capture(spec, rows)
            else:
                flow, state = row.get('flow', row.get('endpoint_flow')), row.get('state', row.get('endpoint_state'))
                if (row.get('identity_status') != 'resolved' or row.get('hostapi_name') != 'Windows WASAPI'
                        or row.get('family') != 'dubbingaiaudio' or row.get('classification') != 'virtual'
                        or row.get('route_kind') != compat.SINK_KIND or row.get('route_status') != 'verified'
                        or row.get('route_direction') != 'capture' or row.get('driver_descriptor_id') != compat.DESCRIPTOR_ID
                        or type(flow) is not int or flow != 1 or type(state) is not int or state != 1
                        or row.get('endpoint_flow', flow) != flow or row.get('endpoint_state', state) != state
                        or row.get('endpoint_id', spec['capture_endpoint_id']) != spec['capture_endpoint_id']
                        or any(row.get(key) for key in ('pnp_instance_id', 'adapter_id', 'ancestry'))):
                    continue
                peers = [item for item in rows if item.get('hostapi_name') == 'Windows WASAPI'
                         and item.get('family') == 'dubbingaiaudio' and item.get('hardware_group') == group
                         and item.get('flow', item.get('endpoint_flow')) == 1]
                if len(peers) != 1 or sum(item.get('id', item.get('endpoint_id')) == spec['capture_endpoint_id'] for item in rows) != 1:
                    continue
                selected = dict(row)
            result.append((compat.normalize_sink(spec), selected))
        except ValueError:
            continue
    return result


def validate_compat_feed_sink(spec, rows):
    from .compat_audio_descriptor import validate_capture
    return validate_capture(spec, rows)


def compat_feed_preflight(spec, rows):
    from .compat_audio_descriptor import normalize_sink, validate_capture, SINK_KIND, DESCRIPTOR_ID, verify_compat_identity
    spec = normalize_sink(spec)
    validate_capture(spec, rows)
    # Fresh package and endpoint proof is separate from the UI's inventory.
    proof = verify_compat_identity(spec)
    from .compat_audio_probe import probe_compat_capture_audio_client
    probe = probe_compat_capture_audio_client(spec)
    if (not isinstance(probe, dict) or probe.get('verified') is not True
            or probe.get('endpoint_id') != spec['capture_endpoint_id']
            or probe.get('scope') != 'shared_audio_client_readonly_preflight'
            or probe.get('stream_initialized') is not False or probe.get('captured_audio_verified') is not False):
        raise ValueError('兼容虚拟麦音频接口预检未通过；未开始变声')
    return dict(ready=True, verified=True, signal_verified=False, captured_audio_verified=False,
                kind=SINK_KIND, descriptor_id=DESCRIPTOR_ID, bus=0,
                instance_id=proof.instance_id, capture_endpoint_id=spec['capture_endpoint_id'],
                audio_sink=spec, driver_ready=True, audio_ready=True, audio_client_preflight=probe,
                message='兼容声卡签名包与虚拟麦音频接口检查通过，不代表游戏已读取声音；实际收音请在游戏或 OBS 中测试。')
