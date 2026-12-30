"""Independent VoxMod driver identities and a fail-closed draft descriptor.

No Windows calls, installation, signature assumptions or device-name guessing.
A reviewed, actually signed package must replace the draft before publication.
"""
from __future__ import annotations
from dataclasses import dataclass
import hashlib
import re

SINK_KIND = 'voxmod-audio-feed-v1'
DESCRIPTOR_ID = 'voxmod-audio-feed-v1'
DRAFT_SCHEMA = 'voxmod-audio-portable-draft-v1'
WIRE_SCHEMA = 'voxmod-audio-windows-wire-v1'
HARDWARE_ID = r'Root\VoxModAudio'
SERVICE = 'VoxModAudio'
MEDIA_CLASS_GUID = '{4d36e96c-e325-11ce-bfc1-08002be10318}'
FEED_INTERFACE_GUID = '{F2B42068-80AD-4F2A-A24C-8D28C791D630}'
FEED_SECURITY_GUID = '{5C3A90B8-90E7-4F53-AE3B-71C7DBA32D64}'
CAPTURE_PIN_NAME_GUID = '{7D99F5DA-D699-4512-8FD1-D41A844ADEA9}'


@dataclass(frozen=True)
class PackageFile:
    name: str
    size: int
    sha256: str


@dataclass(frozen=True)
class IndependentDescriptor:
    descriptor_id: str = DESCRIPTOR_ID
    sink_kind: str = SINK_KIND
    stage: str = 'draft'
    protocol_schema: str = DRAFT_SCHEMA
    hardware_id: str = HARDWARE_ID
    service: str = SERVICE
    class_guid: str = MEDIA_CLASS_GUID
    interface_guid: str = FEED_INTERFACE_GUID
    driver_version: str | None = None
    package_sha256: str | None = None
    files: tuple[PackageFile, ...] = ()
    capture_references: tuple[str, ...] = ('VoxModWaveCapture', 'VoxModTopologyCapture')


DESCRIPTOR = IndependentDescriptor(stage='wire-v1', protocol_schema=WIRE_SCHEMA, driver_version='2.0.0.0', package_sha256='5ec63c7d44df7d952d751279ecfc3a7249dd0494f57c3f7a3a0f21847aa09182', files=(PackageFile(name='VoxModAudio.cat', size=11919, sha256='1cc1466d55df1304ee3d320260c282e47a1d9c1f3ccdaa4b601778e4870b62cd'), PackageFile(name='VoxModAudio.inf', size=8942, sha256='524be0340c21593ab6ff8c9f34736862cfe4fdd04f3eb0ca45167e356472d85b'), PackageFile(name='VoxModAudio.sys', size=52928, sha256='cc820b261d775cc39eed351cae498ead7fc055c15618543772f4a4c43c8d35e0'),))
DRAFT_STATUS = 'draft'


def descriptor_status(descriptor=DESCRIPTOR):
    try:
        require_wire_descriptor(descriptor)
    except ValueError:
        return dict(status='draft', ready=False, verified=False, descriptor_id=DESCRIPTOR_ID,
                    protocol_schema=descriptor.protocol_schema, reason='signed_independent_package_unavailable',
                    message='声域独立驱动源码/协议仍在联调，尚无已核验签名包，不能安装或标记就绪。')
    return dict(status='package-defined', ready=False, verified=False, descriptor_id=DESCRIPTOR_ID,
                protocol_schema=WIRE_SCHEMA, reason='installed_identity_verification_required')


def audio_sink_capabilities(descriptor=DESCRIPTOR):
    try:
        require_wire_descriptor(descriptor)
    except ValueError:
        return ()
    return (SINK_KIND,)


def require_wire_descriptor(descriptor=DESCRIPTOR):
    if (not isinstance(descriptor, IndependentDescriptor) or descriptor.stage != 'wire-v1'
            or descriptor.protocol_schema != WIRE_SCHEMA or descriptor.descriptor_id != DESCRIPTOR_ID
            or descriptor.sink_kind != SINK_KIND or descriptor.hardware_id != HARDWARE_ID
            or descriptor.service != SERVICE or descriptor.interface_guid != FEED_INTERFACE_GUID
            or not isinstance(descriptor.class_guid, str) or descriptor.class_guid.casefold() != MEDIA_CLASS_GUID
            or not isinstance(descriptor.driver_version, str) or not descriptor.driver_version
            or not isinstance(descriptor.package_sha256, str)
            or not re.fullmatch('[a-f0-9]{64}', descriptor.package_sha256)
            or not isinstance(descriptor.files, tuple) or len(descriptor.files) != 3
            or any(not isinstance(p, PackageFile) for p in descriptor.files)
            or {p.name for p in descriptor.files} != {'VoxModAudio.inf', 'VoxModAudio.sys', 'VoxModAudio.cat'}
            or any(type(p.size) is not int or p.size <= 0 or not isinstance(p.sha256, str)
                   or not re.fullmatch('[a-f0-9]{64}', p.sha256)
                   for p in descriptor.files)):
        raise ValueError('声域独立驱动仍是协议草案或缺少已核验的签名包，不能标记就绪或打开设备')
    return descriptor


def normalize_sink(spec):
    if spec is None:
        return None
    if (not isinstance(spec, dict) or set(spec) != {'kind', 'descriptor_id', 'capture_endpoint_id', 'hardware_group'}
            or spec.get('kind') != SINK_KIND or spec.get('descriptor_id') != DESCRIPTOR_ID
            or not isinstance(spec.get('capture_endpoint_id'), str) or not spec['capture_endpoint_id']
            or len(spec['capture_endpoint_id']) > 4096 or any(ord(c) < 32 for c in spec['capture_endpoint_id'])
            or not isinstance(spec.get('hardware_group'), str)
            or not re.fullmatch('sha256:[a-f0-9]{64}', spec['hardware_group'])):
        raise ValueError('仅支持声域原生独立声卡线路；共享驱动线路已取消，请重新检测配置')
    return dict(spec)


def driver_node(row, descriptor=DESCRIPTOR):
    for node in [row, *(row.get('ancestry') or [])]:
        if not isinstance(node, dict):
            continue
        ids = node.get('hardware_ids')
        if (str(node.get('service', '')).casefold() == descriptor.service.casefold()
                and isinstance(ids, (list, tuple))
                and descriptor.hardware_id.casefold() in {x.casefold() for x in ids if isinstance(x, str)}):
            return node
    return None


def classify_metadata(row, descriptor=DESCRIPTOR):
    node = driver_node(row, descriptor)
    if node is None:
        return None
    flow = row.get('flow', row.get('endpoint_flow'))
    result = dict(classification='virtual', family='voxmod_audio', route_kind=None, route_bus=0,
                  route_direction={0:'render', 1:'capture'}.get(flow), route_status='driver_draft',
                  evidence=['independent_driver_hardware_id_and_service'], driver_descriptor_id=DESCRIPTOR_ID)
    try:
        require_wire_descriptor(descriptor)
    except ValueError:
        return result
    problem = node.get('problem_code')
    if (node.get('driver_version') != descriptor.driver_version
            or str(node.get('class_guid', '')).casefold() != MEDIA_CLASS_GUID
            or (problem is not None and (type(problem) is not int or problem != 0))):
        result['route_status'] = 'unverified_driver_identity'
        return result
    reference = str(row.get('adapter_id') or '').rsplit('\\', 1)[-1].casefold()
    if type(flow) is not int or flow != 1 or reference not in {x.casefold() for x in descriptor.capture_references}:
        result['route_status'] = 'unsupported_capture_reference'
        return result
    # Metadata matching is not catalog/file verification. Runtime preflight
    # must obtain a fresh installed-package trust proof before any device open.
    result.update(route_kind=SINK_KIND, route_status='verified')
    result['evidence'].append('independent_capture_metadata_matched_not_package_trust')
    return result


def hardware_group(row):
    identity = row.get('pnp_instance_id') or row.get('adapter_id')
    if not isinstance(identity, str) or not identity:
        return None
    actual = 'sha256:' + hashlib.sha256(identity.encode('utf-8')).hexdigest()
    return actual if row.get('hardware_group', actual) == actual else None


def validate_capture(spec, rows, descriptor=DESCRIPTOR):
    spec = normalize_sink(spec)
    require_wire_descriptor(descriptor)
    if spec is None or not isinstance(rows, (list, tuple)) or any(not isinstance(row, dict) for row in rows):
        raise ValueError('声域独立声卡线路清单无效')
    selected = [r for r in rows if r.get('id', r.get('endpoint_id')) == spec['capture_endpoint_id']]
    if len(selected) != 1:
        raise ValueError('声域虚拟麦端点缺失或不唯一，不会选择其他设备')
    row = selected[0]
    identifier = row.get('id', row.get('endpoint_id'))
    flow, state = row.get('flow', row.get('endpoint_flow')), row.get('state', row.get('endpoint_state'))
    metadata = classify_metadata(row, descriptor)
    if (row.get('endpoint_id', identifier) != identifier or row.get('endpoint_flow', flow) != flow
            or row.get('endpoint_state', state) != state or type(flow) is not int or flow != 1
            or type(state) is not int or state != 1 or not metadata or metadata['route_status'] != 'verified'
            or hardware_group(row) != spec['hardware_group']):
        raise ValueError('声域独立声卡硬件身份、捕获角色或活动状态未核验')
    peers = [r for r in rows if hardware_group(r) == spec['hardware_group']
             and r.get('flow', r.get('endpoint_flow')) == 1 and driver_node(r, descriptor) is not None]
    if len(peers) != 1:
        raise ValueError('所选声域驱动实例的捕获角色不唯一')
    return dict(row)
