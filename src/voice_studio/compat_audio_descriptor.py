"""Fixed, original compatibility driver identity; display names are irrelevant.

These metadata checks do not establish package trust. A fresh DriverStore/CAT
and installed SYS check is required before opening the fixed raw PCM feed.
"""
from __future__ import annotations
from dataclasses import dataclass
import hashlib
import re

from .driver_descriptors import DUBBING_AI_AUDIO as DESCRIPTOR

SINK_KIND = DESCRIPTOR.sink_kind
DESCRIPTOR_ID = DESCRIPTOR.descriptor_id


@dataclass(frozen=True)
class VerifiedCompatIdentity:
    instance_id: str
    package_hash: str
    descriptor_id: str = DESCRIPTOR_ID


def verify_compat_identity(spec):
    """Fresh read-only package/endpoint gate; no audio sink or DSP import."""
    from .driver_install import verify_installed_driver_identity
    from .audio_hardware import windows_audio_endpoints
    spec = normalize_sink(spec)
    proof = verify_installed_driver_identity()
    if (not isinstance(proof, dict) or proof.get('verified') is not True
            or proof.get('package_verified') is not True or proof.get('descriptor_id') != DESCRIPTOR_ID
            or proof.get('package_hash') != DESCRIPTOR.package_hash or proof.get('version') != DESCRIPTOR.version
            or proof.get('sys_sha256') != next(item.sha256 for item in DESCRIPTOR.files if item.name.endswith('.sys'))
            or not isinstance(proof.get('catalog_trust'), dict) or proof['catalog_trust'].get('verified') is not True
            or {item.get('file') for item in proof['catalog_trust'].get('members', []) if item.get('verified') is True}
               != {'DubbingAIAudio.inf', 'DubbingAIAudio.sys'}):
        raise ValueError('兼容声卡的固定原始驱动包或目录签名未核验')
    row = validate_capture(spec, windows_audio_endpoints())
    node = driver_node(row)
    instance = str(node.get('instance_id') or node.get('pnp_instance_id') or '')
    if not instance or instance.casefold() != str(proof.get('instance_id', '')).casefold():
        raise ValueError('兼容虚拟麦端点与已核验驱动实例不一致')
    return VerifiedCompatIdentity(instance, DESCRIPTOR.package_hash)


def normalize_sink(spec):
    if (not isinstance(spec, dict) or set(spec) != {'kind', 'descriptor_id', 'capture_endpoint_id', 'hardware_group'}
            or spec.get('kind') != SINK_KIND or spec.get('descriptor_id') != DESCRIPTOR_ID
            or not isinstance(spec.get('capture_endpoint_id'), str) or not spec['capture_endpoint_id']
            or len(spec['capture_endpoint_id']) > 4096 or any(ord(c) < 32 for c in spec['capture_endpoint_id'])
            or not isinstance(spec.get('hardware_group'), str)
            or not re.fullmatch('sha256:[a-f0-9]{64}', spec['hardware_group'])):
        raise ValueError('兼容声卡线路参数无效，请重新检测；不会更换设备或传输协议')
    return dict(spec)


def driver_node(row):
    for node in [row, *(row.get('ancestry') or [])]:
        if not isinstance(node, dict):
            continue
        ids = node.get('hardware_ids')
        if (str(node.get('service', '')).casefold() == DESCRIPTOR.service.casefold()
                and isinstance(ids, (list, tuple))
                and DESCRIPTOR.hardware_id.casefold() in {x.casefold() for x in ids if isinstance(x, str)}):
            return node
    return None


def hardware_group(row):
    identity = row.get('pnp_instance_id') or row.get('adapter_id')
    if not isinstance(identity, str) or not identity:
        return None
    result = 'sha256:' + hashlib.sha256(identity.encode('utf-8')).hexdigest()
    return result if row.get('hardware_group', result) == result else None


def classify_metadata(row):
    node = driver_node(row)
    if node is None:
        return None
    flow = row.get('flow', row.get('endpoint_flow'))
    result = dict(classification='virtual', family='dubbingaiaudio', route_kind=None, route_bus=0,
                  route_direction={0: 'render', 1: 'capture'}.get(flow), route_status='unverified_driver_identity',
                  evidence=['compat_driver_service_and_hardware_id'], driver_descriptor_id=DESCRIPTOR_ID)
    problem = node.get('problem_code')
    instance = node.get('instance_id') or node.get('pnp_instance_id')
    if (node.get('driver_version') != DESCRIPTOR.version
            or str(node.get('class_guid', '')).casefold() != DESCRIPTOR.class_guid.casefold()
            or not isinstance(instance, str) or not re.fullmatch(r'ROOT\\[A-Za-z0-9_&.\-]+\\[A-Za-z0-9_&.\-]+', instance, re.I)
            or (problem is not None and (type(problem) is not int or problem != 0))):
        return result
    reference = str(row.get('adapter_id') or '').rsplit('\\', 1)[-1].casefold()
    references = DESCRIPTOR.capture_references if flow == 1 else DESCRIPTOR.render_references
    if type(flow) is not int or flow not in (0, 1) or reference not in {v.casefold() for v in references}:
        result['route_status'] = 'unsupported_compat_reference'
        return result
    result.update(route_kind=SINK_KIND, route_status='verified')
    result['evidence'].append('compat_ks_metadata_matched_not_package_trust')
    return result


def validate_capture(spec, rows):
    spec = normalize_sink(spec)
    if not isinstance(rows, (list, tuple)) or any(not isinstance(row, dict) for row in rows):
        raise ValueError('兼容声卡端点清单无效')
    selected = [row for row in rows if row.get('id', row.get('endpoint_id')) == spec['capture_endpoint_id']]
    if len(selected) != 1:
        raise ValueError('兼容虚拟麦端点缺失或不唯一；不会改用其他设备')
    row = selected[0]
    identifier = row.get('id', row.get('endpoint_id'))
    flow, state = row.get('flow', row.get('endpoint_flow')), row.get('state', row.get('endpoint_state'))
    metadata = classify_metadata(row)
    if (row.get('endpoint_id', identifier) != identifier or row.get('endpoint_flow', flow) != flow
            or row.get('endpoint_state', state) != state or type(flow) is not int or flow != 1
            or type(state) is not int or state != 1 or not metadata or metadata['route_status'] != 'verified'
            or hardware_group(row) != spec['hardware_group']):
        raise ValueError('兼容虚拟麦驱动身份、捕获角色或启用状态未核验')
    peers = [item for item in rows if hardware_group(item) == spec['hardware_group']
             and item.get('flow', item.get('endpoint_flow')) == 1 and driver_node(item) is not None]
    if len(peers) != 1:
        raise ValueError('兼容声卡实例的捕获端点不唯一')
    return dict(row)
