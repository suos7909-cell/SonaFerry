"""Join current PortAudio endpoints to Windows hardware evidence, without names."""
from __future__ import annotations

import hashlib
import importlib
from collections import Counter
from numbers import Integral
from typing import Any


def _attach_endpoint_ids(devices: list[dict[str, Any]]) -> list[dict[str, Any]]:
    from .audio_device_ids import attach_endpoint_ids
    return attach_endpoint_ids(devices)


def _windows_audio_endpoints() -> list[dict[str, Any]]:
    from .audio_hardware import windows_audio_endpoints
    return windows_audio_endpoints()


def _device_key(device: dict[str, Any]) -> str:
    from .runtime import device_key
    return device_key(device)


def _unknown(device: dict[str, Any], reason: str) -> dict[str, Any]:
    return {
        **device,
        "classification": "unknown",
        "family": "unknown",
        "virtual": False,
        "route_kind": "unknown",
        "route_bus": None,
        "route_direction": None,
        "route_status": "unresolved",
        "hardware_group": None,
        "container_id": None,
        "classification_evidence": [reason],
    }


def _clear_identity(device: dict[str, Any]) -> dict[str, Any]:
    return {
        **device,
        "endpoint_id": None,
        "endpoint_flow": None,
        "endpoint_state": None,
        "endpoint_form_factor": None,
        "endpoint_loopback": None,
        "identity_status": "unresolved",
        "identity_source": "unresolved",
    }


def _integer(value: Any) -> bool:
    return isinstance(value, Integral) and not isinstance(value, bool)


def _direction_matches(device: dict[str, Any], flow: int) -> bool:
    inputs = device.get("max_input_channels")
    outputs = device.get("max_output_channels")
    if not _integer(inputs) or not _integer(outputs):
        return False
    return (inputs > 0 and outputs == 0) if flow == 1 else (outputs > 0 and inputs == 0)


def _native_endpoint_port(device):
    """A loopback capture is a view of a render endpoint, not a second port."""
    flow = device.get('endpoint_flow')
    return (_integer(flow) and flow in (0, 1) and device.get('endpoint_loopback') is not True
            and _direction_matches(device, flow))


def routing_endpoints(devices):
    """Project native PortAudio ports to Windows endpoint rows, keeping real duplicates.

    Render-loopback capture aliases must stay in diagnostic inventory, but do
    not represent another Windows endpoint for pair uniqueness checks.
    """
    return [dict(row, id=row['endpoint_id'], flow=row['endpoint_flow'], state=row.get('endpoint_state'))
            for row in devices if row.get('hostapi_name') == 'Windows WASAPI'
            and row.get('identity_status') == 'resolved' and row.get('endpoint_id')
            and _native_endpoint_port(row)]


def _form_factor(endpoint: dict[str, Any]) -> Any:
    value = endpoint.get("form_factor")
    if value is not None:
        return value
    properties = endpoint.get("endpoint_properties")
    return properties.get("form_factor") if isinstance(properties, dict) else None


def _join_reason(device: dict[str, Any], endpoint: dict[str, Any]) -> str | None:
    flow = device.get("endpoint_flow")
    windows_flow = endpoint.get("flow")
    if not _integer(flow) or flow not in (0, 1):
        return "portaudio_flow_unavailable"
    if not _integer(windows_flow) or windows_flow != flow:
        return "endpoint_flow_conflict"
    pa_state, windows_state = device.get("endpoint_state"), endpoint.get("state")
    if not _integer(pa_state) or pa_state != 1 or not _integer(windows_state) or windows_state != 1:
        return "endpoint_not_active"
    if not _direction_matches(device, flow):
        return "endpoint_channel_direction_conflict"
    if device.get("endpoint_loopback") is True:
        return "loopback_endpoint"
    pa_form = device.get("endpoint_form_factor")
    windows_form = _form_factor(endpoint)
    if pa_form is not None and windows_form is not None and pa_form != windows_form:
        return "endpoint_form_factor_conflict"
    direction = endpoint.get("route_direction")
    if direction is not None and direction != ("capture" if flow == 1 else "render"):
        return "endpoint_route_direction_conflict"
    return None


def _hardware_group(endpoint: dict[str, Any]) -> str | None:
    value = endpoint.get("pnp_instance_id") or endpoint.get("adapter_id")
    if not isinstance(value, str) or not value:
        return None
    return "sha256:" + hashlib.sha256(value.encode("utf-8")).hexdigest()


def _with_hardware(device: dict[str, Any], endpoint: dict[str, Any]) -> dict[str, Any]:
    classification = endpoint.get("classification")
    if not isinstance(classification, str) or classification not in {"physical", "virtual", "unknown"}:
        return _unknown(device, "hardware_classification_unavailable")
    evidence = endpoint.get("classification_evidence", endpoint.get("evidence"))
    if isinstance(evidence, str):
        evidence = [evidence]
    elif isinstance(evidence, (list, tuple)):
        evidence = [value for value in evidence if isinstance(value, str)]
    else:
        evidence = []
    # The hardware helper provides structured reasons. Do not copy its raw PnP
    # properties: a USB instance path can contain the peripheral's serial number.
    return {
        **device,
        "classification": classification,
        "family": endpoint.get("family") or "unknown",
        "virtual": classification == "virtual",
        "route_kind": endpoint.get("route_kind") or "unknown",
        "route_bus": endpoint.get("route_bus"),
        "route_direction": endpoint.get("route_direction"),
        "route_status": endpoint.get("route_status") or "unresolved",
        "driver_descriptor_id": endpoint.get("driver_descriptor_id"),
        "hardware_group": _hardware_group(endpoint),
        "container_id": endpoint.get("container_id"),
        "classification_evidence": ["exact_endpoint_id", "active_endpoint", "matching_endpoint_flow", *evidence],
        "endpoint_form_factor": device.get("endpoint_form_factor") if device.get("endpoint_form_factor") is not None else _form_factor(endpoint),
    }


def enrich_audio_devices(devices: list[dict[str, Any]], *, hardware: bool = True) -> list[dict[str, Any]]:
    """Preserve every supplied device and attach only proven classifications.

    ID strings are opaque and compared in full, exactly as returned. Helper
    failures, duplicate identities, and conflicting snapshots leave rows visible
    with an unknown classification, rather than reporting an empty inventory.
    """
    original = [dict(device) for device in devices]
    identity_error = False
    try:
        identified = _attach_endpoint_ids(original)
        if not isinstance(identified, list) or len(identified) != len(original):
            raise ValueError("endpoint identity helper changed inventory size")
        identified = [dict(device) for device in identified]
    except Exception:
        identified = [_clear_identity(device) for device in original]
        identity_error = True
    hardware_error = False
    endpoint_rows: dict[str, list[dict[str, Any]]] = {}
    if hardware and not identity_error:
        try:
            endpoints = _windows_audio_endpoints()
            if not isinstance(endpoints, (list, tuple)):
                raise ValueError("Windows endpoint inventory is unavailable")
            for endpoint in endpoints:
                if not isinstance(endpoint, dict):
                    raise ValueError("invalid Windows endpoint metadata")
                endpoint_id = endpoint.get("endpoint_id")
                if isinstance(endpoint_id, str) and endpoint_id:
                    endpoint_rows.setdefault(endpoint_id, []).append(endpoint)
        except Exception:
            hardware_error = True
            endpoint_rows = {}
    counts = Counter(
        device["endpoint_id"] for device in identified
        if device.get("identity_status") == "resolved" and isinstance(device.get("endpoint_id"), str) and device["endpoint_id"]
        and _native_endpoint_port(device)
    )
    result = []
    for device in identified:
        if identity_error:
            row = _unknown(device, "endpoint_identity_helper_failed")
        elif not hardware:
            row = _unknown(device, "hardware_enrichment_disabled")
        elif hardware_error:
            row = _unknown(device, "hardware_metadata_unavailable")
        else:
            endpoint_id = device.get("endpoint_id")
            matches = endpoint_rows.get(endpoint_id, []) if isinstance(endpoint_id, str) else []
            if device.get("identity_status") != "resolved" or not endpoint_id:
                row = _unknown(device, "endpoint_identity_unresolved")
            elif len(matches) > 1:
                row = _unknown(device, "duplicate_windows_endpoint_id")
            elif not matches:
                row = _unknown(device, "windows_endpoint_not_found")
            else:
                try:
                    reason = _join_reason(device, matches[0])
                    if reason:
                        row = _unknown(device, reason)
                    elif counts[endpoint_id] != 1:
                        row = _unknown(device, 'duplicate_portaudio_endpoint_id')
                    else:
                        row = _with_hardware(device, matches[0])
                except Exception:
                    row = _unknown(device, "hardware_metadata_invalid")
        try:
            row["key"] = _device_key(row)
        except Exception:
            row = _unknown(row, "device_key_unavailable")
        result.append(row)
    return result


def query_audio_devices(*, refresh: bool = False) -> list[dict[str, Any]]:
    """Enumerate metadata only; refresh is reserved for an idle probe caller.

    A caller requesting refresh must ensure that no capture/playback stream is
    running. This function neither opens streams nor changes device defaults.
    """
    sounddevice = importlib.import_module("sounddevice")
    if refresh:
        sounddevice._terminate()
        sounddevice._initialize()
    hostapis = sounddevice.query_hostapis()
    devices = []
    for index, raw in enumerate(sounddevice.query_devices()):
        device = dict(raw)
        host = device.get("hostapi")
        host_name = "Unknown"
        if _integer(host) and 0 <= host < len(hostapis):
            host_name = hostapis[host].get("name") or "Unknown"
        device.update(index=index, hostapi_name=host_name)
        devices.append(device)
    return enrich_audio_devices(devices)


def is_physical_microphone(device):
    """Require an active, resolved capture endpoint even if loopback API is absent."""
    return (isinstance(device, dict) and type(device.get('index')) is int and device['index'] >= 0
            and device.get('hostapi_name') == 'Windows WASAPI'
            and device.get('classification') == 'physical'
            and device.get('identity_status') == 'resolved'
            and type(device.get('endpoint_flow')) is int and device['endpoint_flow'] == 1
            and type(device.get('endpoint_state')) is int and device['endpoint_state'] == 1
            and device.get('endpoint_loopback') is not True
            and isinstance(device.get('endpoint_id'), str) and bool(device['endpoint_id']))


def manual_capture_kind(device):
    """Only active exact WASAPI capture ports. Never used for auto routing."""
    if not device or device.get("hostapi_name") != "Windows WASAPI":
        return None
    if (device.get("classification") != "unknown" or device.get("family") not in (None, "unknown")
            or device.get("identity_status") != "resolved" or not device.get("endpoint_id")
            or device.get("endpoint_loopback") or device.get("virtual")
            or not _direction_matches(device, 1)
            or not all(_integer(device.get(k)) and device[k] == 1 for k in ("endpoint_state", "endpoint_flow"))):
        return None
    evidence = set(device.get("classification_evidence") or ())
    if (not {"exact_endpoint_id", "active_endpoint", "matching_endpoint_flow"} <= evidence
            or "hardware_loopback_ks_subtype" in evidence):
        return None
    if ("physical_audio_ancestry:usb" in evidence and "capture_role_not_confirmed_as_microphone" in evidence
            and device.get("endpoint_form_factor") in (2, 10)):
        return "line"
    if "software_media_capture_pin" in evidence:
        return "rack"
    return None


def summarize_audio_devices(devices):
    """Diagnostic counts only; no names, endpoint IDs or hardware serials."""
    wasapi = [row for row in devices if row.get('hostapi_name') == 'Windows WASAPI']
    physical_inputs = [row for row in wasapi if row.get('classification') == 'physical'
                       and row.get('identity_status') == 'resolved' and row.get('endpoint_state') == 1
                       and row.get('endpoint_flow') == 1 and row.get('max_input_channels', 0) > 0]
    from .routing import cable_pairs, standard_route_diagnosis
    cable = standard_route_diagnosis(wasapi, 'cable', pair_count=len(cable_pairs(wasapi, routing_endpoints(wasapi))))
    return dict(schema='voxmod-audio-probe-summary-v1', device_count=len(devices),
        hostapis=dict(Counter(row.get('hostapi_name', 'Unknown') for row in devices)),
        wasapi_count=len(wasapi), physical_input_count=len(physical_inputs),
        identity_unresolved_count=sum(row.get('identity_status') != 'resolved' for row in wasapi),
        classification_unknown_count=sum(row.get('classification') == 'unknown' for row in wasapi),
        loopback_view_count=sum(row.get('endpoint_loopback') is True for row in wasapi),
        cable=cable,
        reasons=dict(Counter(reason for row in wasapi for reason in row.get('classification_evidence', []))),
        audio_opened=False)


def require_virtual_output_pair(device: dict[str, Any], *, endpoints=None) -> dict[str, Any]:
    """Fresh standard-driver pair proof before a worker opens any streams.

    This verifies endpoint identity only. It does not install drivers, start a
    mixer, inspect publisher certificates, or claim that OBS received audio.
    """
    family = device.get('family')
    if (family not in ('vbcable', 'voicemeeter') or device.get('classification') != 'virtual'
            or device.get('hostapi_name') != 'Windows WASAPI'
            or device.get('identity_status') != 'resolved' or type(device.get('endpoint_flow')) is not int
            or device['endpoint_flow'] != 0 or type(device.get('endpoint_state')) is not int
            or device['endpoint_state'] != 1 or not device.get('endpoint_id')):
        raise ValueError('第三方变声发送端的身份尚未确认，请重新检测线路')
    rows = _windows_audio_endpoints() if endpoints is None else endpoints
    if not isinstance(rows, (list, tuple)) or any(not isinstance(row, dict) for row in rows):
        raise ValueError('Windows 线路信息不可用，尚未打开音频流')
    identifier = lambda row: row.get('id', row.get('endpoint_id'))
    group = lambda row: _hardware_group(row) or row.get('hardware_group')
    selected = [row for row in rows if identifier(row) == device['endpoint_id']]
    if len(selected) != 1:
        raise ValueError('所选变声发送端已断开或身份不唯一，请重新检测')
    render = selected[0]
    own_group = group(render)

    def active(row, flow):
        ancestry = row.get('ancestry') or []
        if not isinstance(ancestry, (list, tuple)) or any(not isinstance(node, dict) for node in ancestry):
            return False
        return (row.get('classification') == 'virtual' and row.get('family') == family
                and type(row.get('flow')) is int and row['flow'] == flow
                and type(row.get('state', row.get('endpoint_state'))) is int
                and row.get('state', row.get('endpoint_state')) == 1
                and not any(node.get('problem_code') not in (None, 0)
                            for node in (row, *ancestry)))

    if (not active(render, 0) or not own_group or own_group != device.get('hardware_group')):
        raise ValueError('变声发送端的驱动分组或状态已变化，请重新检测')
    bus = 0
    if family == 'voicemeeter':
        bus = render.get('route_bus')
        def same_bus(row, direction):
            return (row.get('route_kind') == 'voicemeeter' and row.get('route_status') == 'verified'
                    and row.get('route_direction') == direction and type(row.get('route_bus')) is int
                    and row['route_bus'] == bus)
        if (type(bus) is not int or bus not in (1, 2, 3) or not same_bus(render, 'render')
                or type(device.get('route_bus')) is not int or device['route_bus'] != bus):
            raise ValueError('Voicemeeter 变声总线已变化，请重新配置所选 B 总线')
        peers = [row for row in rows if group(row) == own_group and active(row, 1) and same_bus(row, 'capture')]
        sends = [row for row in rows if group(row) == own_group and active(row, 0) and same_bus(row, 'render')]
    else:
        peers = [row for row in rows if group(row) == own_group and active(row, 1)]
        sends = [row for row in rows if group(row) == own_group and active(row, 0)]
    send_unique = len(sends) == 1 if family == 'voicemeeter' else sum(
        identifier(row) == identifier(render) for row in sends) == 1
    if (len(peers) != 1 or not send_unique
            or sum(identifier(row) == identifier(peers[0]) for row in rows) != 1):
        raise ValueError('缺少唯一匹配的应用录音端，请重新检测；尚未打开麦克风或输出流')
    return dict(kind='cable' if family == 'vbcable' else 'voicemeeter', bus=bus,
                render_endpoint_id=identifier(render), capture_endpoint_id=identifier(peers[0]),
                render_name=render.get('name', '发送端'), capture_name=peers[0].get('name', '录音端'),
                scope='fresh_virtual_endpoint_pair', captured_audio_verified=False)
