"""Read-only Windows endpoint identity, backed by topology and PnP metadata.

No audio clients/streams or settings are opened. Friendly names are display
strings, never classification or routing evidence. Missing evidence stays
unknown. This module intentionally uses only the Python standard library so
the same collector can run in the published worker runtime.
"""
from __future__ import annotations

import ctypes as ct
import os
import re
import uuid


_MEDIA = "{4d36e96c-e325-11ce-bfc1-08002be10318}"
_MIC_SUBTYPES = {f"{{dff21be{n}-f70f-11d0-b917-00a0c9223196}}" for n in range(1, 7)}
# Windows SDK ksmedia.h: KSNODETYPE_ANALOG_CONNECTOR and KSNODETYPE_LINE_CONNECTOR.
_LINE_INPUT_SUBTYPES = {"{dff21fe1-f70f-11d0-b917-00a0c9223196}", "{dff21fe3-f70f-11d0-b917-00a0c9223196}"}
_AUDIO_LOOPBACK = "{8f42c0b2-91ce-4bcf-9ccd-0e599037ab35}"
_BASE = "a45c254e-df1c-4efd-8020-67d146a850e0"
_DRIVER = "a8b865dd-2e3d-4094-ad97-e593a70c75d6"
# VB-Audio's 2024 VAIO layout: regular virtual strips/B buses use pins
# 6/7/8; 1..5 are optional hardware-strip/A-bus extensions, never substitutes.
# https://voicemeeter.com/voicemeeter-updates-february-2024/
_VOICEMEETER_REGULAR_PINS = {6: 1, 7: 2, 8: 3}
_KEYS = {
    "instance_id": ("78c34fc8-104a-4aca-9ea4-524d52996e57", 256),
    "container_id": ("8c7ed206-3f8a-4827-b3ab-ae9e1faefc6c", 2),
    "parent": ("4340a6c5-93fa-4706-972c-7b648008a5a7", 8),
    "device_description": (_BASE, 2), "hardware_ids": (_BASE, 3),
    "compatible_ids": (_BASE, 4), "service": (_BASE, 6), "class_guid": (_BASE, 10),
    "manufacturer": (_BASE, 13), "friendly_name": (_BASE, 14),
    "bus_type_guid": (_BASE, 21), "enumerator": (_BASE, 24), "location_paths": (_BASE, 37),
    "driver_version": (_DRIVER, 3), "driver_inf": (_DRIVER, 5), "driver_provider": (_DRIVER, 9),
    "problem_code": ("4340a6c5-93fa-4706-972c-7b648008a5a7", 3),
    "form_factor": ("1da5d803-d492-4edd-8c23-e0c0ffee7f0e", 0),
    "association": ("1da5d803-d492-4edd-8c23-e0c0ffee7f0e", 2),
    "directsound_guid": ("1da5d803-d492-4edd-8c23-e0c0ffee7f0e", 4),
}
_PNP_KEYS = ("container_id", "parent", "hardware_ids", "compatible_ids", "service", "class_guid",
             "device_description", "enumerator", "bus_type_guid", "location_paths", "driver_provider",
             "driver_inf", "driver_version", "problem_code")


def _text(value):
    return value.casefold().strip() if isinstance(value, str) else ""


def classify_endpoint(record):
    """Return conservative identity/routing evidence without inspecting names."""
    result = {"classification": "unknown", "family": None, "evidence": [],
              "route_kind": None, "route_bus": 0, "route_direction": {0: "render", 1: "capture"}.get(record.get("flow")),
              "route_status": "unknown_route"}
    nodes = [record, *(record.get("ancestry") or [])]
    from .voxmod_audio_descriptor import classify_metadata
    independent = classify_metadata(record)
    if independent is not None:
        return independent
    from .compat_audio_descriptor import classify_metadata as classify_compat
    compatible = classify_compat(record)
    if compatible is not None:
        return compatible
    family = None
    family_node = None
    for node in nodes:
        service = _text(node.get("service"))
        hardware = {_text(item) for item in (node.get("hardware_ids") or []) if isinstance(item, str)}
        # These are driver IDs/services, not user-controlled endpoint labels.
        if service == "vbvoicemeetervaiomme" and "vbvoicemeetervaio" in hardware:
            family = "voicemeeter"
        elif service == "vbaudiovacmme" and "vbaudiovacwdm" in hardware:
            family = "vbcable"
        elif service == "todeskaudio" and "root\\todeskaudio" in hardware:
            family = "other"
        if family:
            family_node = node
            result.update(classification="virtual", family=family)
            result["evidence"].append("known_virtual_driver_service_and_hardware_id")
            break
    if family == "voicemeeter":
        if (type(record.get('flow')) is not int or record['flow'] not in (0, 1)
                or family_node.get('problem_code') not in (None, 0)):
            result['evidence'].append('voicemeeter_flow_or_driver_problem_unresolved')
            return result
        # Documented here only for the locally verified 2023 VAIO reference
        # schema. Older/unknown schemas remain usable manually, never guessed.
        match = re.search(r"\\vbvoicemeetervaio2023_(out|in)([1-8])_topo_[0-9a-f]+$", str(record.get("adapter_id", "")), re.I)
        if match and record.get("flow") == (0 if match[1].casefold() == "out" else 1):
            pin = int(match[2])
            result["route_kind"] = "voicemeeter"
            result["route_bus"] = _VOICEMEETER_REGULAR_PINS.get(pin, 0)
            result["route_status"] = "verified" if pin in _VOICEMEETER_REGULAR_PINS else "unsupported_pin"
            result["evidence"].append("verified_voicemeeter_2023_ks_reference")
        return result
    if family:
        return result
    hardware_bus = None
    for node in nodes:
        instance = _text(node.get("instance_id") or node.get("pnp_instance_id"))
        bus = _text(node.get("enumerator")) or instance.partition("\\")[0]
        hardware = [_text(item) for item in (node.get("hardware_ids") or []) if isinstance(item, str)]
        if instance.startswith("root\\"):
            # Do not mistake an unrelated PCI/USB ancestor of a software
            # adapter for evidence of a physical audio device.
            break
        if bus in {"usb", "hdaudio", "bth", "bthenum", "bthhfenum", "bthleenum", "bthledevice", "intelaudio", "acpi", "pci"}:
            if any(item.startswith(bus + "\\") for item in hardware):
                if bus not in {"acpi", "pci"} or _text(node.get("class_guid")) == _MEDIA:
                    hardware_bus = bus
                    break
    # Software rack exports are not physical microphones. Only advertise
    # a manual choice with capture topology and a healthy root media driver.
    # Never infer this from the friendly name or an ASIO program/process.
    if not hardware_bus and record.get("flow") == 1:
        pins = {_text(record.get("association") or (record.get("endpoint_properties") or {}).get("association"))}
        for connector in record.get("connectors") or ():
            for key in ("part", "connected_part"):
                pins.add(_text((connector.get(key) or {}).get("subtype")))
        if (_AUDIO_LOOPBACK not in pins and pins & (_LINE_INPUT_SUBTYPES | _MIC_SUBTYPES)
                and any(_text(node.get("instance_id") or node.get("pnp_instance_id")).startswith("root\\")
                        and _text(node.get("class_guid")) == _MEDIA and _text(node.get("service"))
                        and node.get("hardware_ids") and node.get("problem_code") == 0 for node in nodes)):
            result["evidence"].append("software_media_capture_pin")
    if not hardware_bus:
        result["evidence"].append("no_confirmed_physical_audio_ancestry")
        return result
    result["evidence"].append("physical_audio_ancestry:" + hardware_bus)
    flow = record.get("flow")
    form = record.get("form_factor", record.get("endpoint_properties", {}).get("form_factor"))
    association = _text(record.get("association", record.get("endpoint_properties", {}).get("association")))
    subtypes = {association}
    for connector in (record.get("connectors") or []):
        for part_key in ("part", "connected_part"):
            subtypes.add(_text(connector.get(part_key, {}).get("subtype")))
    if flow == 0 and form != 0:  # RemoteNetworkDevice is not physical playback.
        result["classification"] = "physical"
    elif type(flow) is int and flow == 1:
        if _AUDIO_LOOPBACK in subtypes:
            result["evidence"].append("hardware_loopback_ks_subtype")
        elif form in (4, 5, 6) or subtypes.intersection(_MIC_SUBTYPES):
            result["classification"] = "physical"
            result["evidence"].append("microphone_form_factor_or_ks_subtype")
        elif subtypes.intersection(_LINE_INPUT_SUBTYPES):
            # LineLevel alone is also used by some mixer/loopback endpoints.
            result["classification"] = "physical"
            result["evidence"].append("line_or_analog_capture_ks_subtype")
        else:
            result["evidence"].append("capture_role_not_confirmed_as_microphone")
    else:
        result["evidence"].append("endpoint_role_not_confirmed")
    return result


class _GUID(ct.Structure):
    _fields_ = [("bytes", ct.c_ubyte * 16)]

    @classmethod
    def from_text(cls, value):
        return cls.from_buffer_copy(uuid.UUID(value).bytes_le)

    def text(self):
        return "{" + str(uuid.UUID(bytes_le=bytes(self.bytes))) + "}"


class _Key(ct.Structure):
    _fields_ = [("guid", _GUID), ("pid", ct.c_uint32)]


class _Value(ct.Union):
    _fields_ = [("pointer", ct.c_void_p), ("integer", ct.c_uint32), ("boolean", ct.c_int16), ("padding", ct.c_ubyte * 16)]


class _PropVariant(ct.Structure):
    _fields_ = [("vt", ct.c_uint16), ("reserved", ct.c_uint16 * 3), ("value", _Value)]


def _key(name):
    guid, pid = _KEYS[name]
    return _Key(_GUID.from_text(guid), pid)


class _ReadError(Exception):
    def __init__(self, api, code):
        self.api, self.code = api, int(code)
        super().__init__(f"{api}:0x{code & 0xffffffff:08x}")


def _call(pointer, slot, *arguments):
    types, values = zip(*arguments) if arguments else ((), ())
    table = ct.cast(pointer, ct.POINTER(ct.POINTER(ct.c_void_p))).contents
    function = ct.WINFUNCTYPE(ct.c_int32, ct.c_void_p, *types)(table[slot])
    code = function(pointer, *values)
    if code < 0:
        raise _ReadError("COM slot " + str(slot), code)
    return code


def _release(pointer):
    if pointer:
        _call(pointer, 2)


class _WindowsReader:
    def __init__(self):
        self.ole = ct.WinDLL("ole32")
        self.ole.CoInitializeEx.argtypes = [ct.c_void_p, ct.c_uint32]
        self.ole.CoInitializeEx.restype = ct.c_int32
        self.ole.CoCreateInstance.argtypes = [ct.POINTER(_GUID), ct.c_void_p, ct.c_uint32, ct.POINTER(_GUID), ct.POINTER(ct.c_void_p)]
        self.ole.CoCreateInstance.restype = ct.c_int32
        self.ole.CoTaskMemFree.argtypes = [ct.c_void_p]
        self.ole.CoTaskMemFree.restype = None
        self.ole.PropVariantClear.argtypes = [ct.POINTER(_PropVariant)]
        self.ole.PropVariantClear.restype = ct.c_int32
        self.ole.CoUninitialize.argtypes = []
        self.ole.CoUninitialize.restype = None
        self.cm = ct.WinDLL("CfgMgr32")
        u32, pointer = ct.c_uint32, ct.POINTER(ct.c_uint32)
        self.cm.CM_Locate_DevNodeW.argtypes = [pointer, ct.c_wchar_p, u32]
        self.cm.CM_Get_Parent.argtypes = [pointer, u32, u32]
        self.cm.CM_Get_Device_ID_Size.argtypes = [pointer, u32, u32]
        self.cm.CM_Get_Device_IDW.argtypes = [u32, ct.c_wchar_p, u32, u32]
        tail = [ct.POINTER(_Key), pointer, ct.c_void_p, pointer, u32]
        self.cm.CM_Get_DevNode_PropertyW.argtypes = [u32, *tail]
        self.cm.CM_Get_Device_Interface_PropertyW.argtypes = [ct.c_wchar_p, *tail]
        for name in ("CM_Locate_DevNodeW", "CM_Get_Parent", "CM_Get_Device_ID_Size", "CM_Get_Device_IDW", "CM_Get_DevNode_PropertyW", "CM_Get_Device_Interface_PropertyW"):
            getattr(self.cm, name).restype = u32

    def string(self, pointer, slot):
        address = ct.c_void_p()
        try:
            _call(pointer, slot, (ct.POINTER(ct.c_void_p), ct.byref(address)))
            return ct.wstring_at(address) if address.value else None
        finally:
            if address.value:
                self.ole.CoTaskMemFree(address)

    @staticmethod
    def number(pointer, slot):
        value = ct.c_uint32()
        _call(pointer, slot, (ct.POINTER(ct.c_uint32), ct.byref(value)))
        return value.value

    @staticmethod
    def query(pointer, iid):
        result, guid = ct.c_void_p(), _GUID.from_text(iid)
        _call(pointer, 0, (ct.POINTER(_GUID), ct.byref(guid)), (ct.POINTER(ct.c_void_p), ct.byref(result)))
        return result

    def properties(self, device):
        store, result = ct.c_void_p(), {}
        try:
            _call(device, 4, (ct.c_uint32, 0), (ct.POINTER(ct.c_void_p), ct.byref(store)))
            for name in ("instance_id", "container_id", "friendly_name", "device_description", "form_factor", "association", "directsound_guid"):
                prop, value = _key(name), _PropVariant()
                try:
                    _call(store, 5, (ct.POINTER(_Key), ct.byref(prop)), (ct.POINTER(_PropVariant), ct.byref(value)))
                    if value.vt == 31:
                        result[name] = ct.wstring_at(value.value.pointer) if value.value.pointer else None
                    elif value.vt == 72:
                        result[name] = ct.cast(value.value.pointer, ct.POINTER(_GUID)).contents.text() if value.value.pointer else None
                    elif value.vt == 19:
                        result[name] = value.value.integer
                    elif value.vt == 11:
                        result[name] = bool(value.value.boolean)
                    else:
                        result[name] = None
                except _ReadError:
                    result[name] = None
                finally:
                    self.ole.PropVariantClear(ct.byref(value))
        finally:
            _release(store)
        return result

    def pnp_property(self, target, name, *, interface=False):
        function = self.cm.CM_Get_Device_Interface_PropertyW if interface else self.cm.CM_Get_DevNode_PropertyW
        prop, kind, size = _key(name), ct.c_uint32(), ct.c_uint32()
        code = function(target, ct.byref(prop), ct.byref(kind), None, ct.byref(size), 0)
        if code not in (0, 26) or not size.value or size.value > 1024 * 1024:
            return None
        buffer = ct.create_string_buffer(size.value)
        if function(target, ct.byref(prop), ct.byref(kind), buffer, ct.byref(size), 0):
            return None
        raw = bytes(buffer.raw[:size.value])
        if kind.value == 18:
            return raw.decode("utf-16-le").rstrip("\0")
        if kind.value == 0x2012:
            return raw.decode("utf-16-le").rstrip("\0").split("\0")
        if kind.value == 13 and len(raw) == 16:
            return _GUID.from_buffer_copy(raw).text()
        if kind.value in (6, 7) and len(raw) == 4:
            return int.from_bytes(raw, "little", signed=kind.value == 6)
        return None

    def ancestry(self, instance):
        node = ct.c_uint32()
        if not isinstance(instance, str) or self.cm.CM_Locate_DevNodeW(ct.byref(node), instance, 0):
            return []
        result, visited = [], set()
        for _ in range(16):
            size = ct.c_uint32()
            if self.cm.CM_Get_Device_ID_Size(ct.byref(size), node.value, 0) or size.value > 32767:
                break
            text = ct.create_unicode_buffer(size.value + 1)
            if self.cm.CM_Get_Device_IDW(node.value, text, len(text), 0) or text.value in visited:
                break
            visited.add(text.value)
            result.append(dict(instance_id=text.value, **{name: self.pnp_property(node.value, name) for name in _PNP_KEYS}))
            parent = ct.c_uint32()
            if self.cm.CM_Get_Parent(ct.byref(parent), node.value, 0):
                break
            node = parent
        return result

    def part(self, connector):
        part = None
        try:
            part = self.query(connector, "ae2de0e4-5bca-4f2d-aa46-5d13f8fdb3a9")
            subtype = _GUID()
            _call(part, 7, (ct.POINTER(_GUID), ct.byref(subtype)))
            return {"name": self.string(part, 3), "local_id": self.number(part, 4),
                    "global_id": self.string(part, 5), "part_type": self.number(part, 6), "subtype": subtype.text()}
        except _ReadError:
            return {}
        finally:
            _release(part)

    def topology(self, endpoint):
        topology, connectors = ct.c_void_p(), []
        try:
            guid = _GUID.from_text("2a07407e-6497-4a18-9787-32f79bd0d98f")
            _call(endpoint, 3, (ct.POINTER(_GUID), ct.byref(guid)), (ct.c_uint32, 1),
                  (ct.c_void_p, None), (ct.POINTER(ct.c_void_p), ct.byref(topology)))
            for index in range(min(self.number(topology, 3), 32)):
                connector, connected = ct.c_void_p(), ct.c_void_p()
                row = {"index": index}
                try:
                    _call(topology, 4, (ct.c_uint32, index), (ct.POINTER(ct.c_void_p), ct.byref(connector)))
                    row.update(type=self.number(connector, 3), data_flow=self.number(connector, 4),
                               connected=bool(self.number(connector, 7)), part=self.part(connector))
                    row["adapter_id"] = self.string(connector, 10)
                    row["connected_connector_id"] = self.string(connector, 9)
                    _call(connector, 8, (ct.POINTER(ct.c_void_p), ct.byref(connected)))
                    row["connected_part"] = self.part(connected)
                except _ReadError as error:
                    row["error"] = str(error)
                finally:
                    _release(connected)
                    _release(connector)
                connectors.append(row)
        finally:
            _release(topology)
        return connectors

    def endpoint(self, endpoint, flow, enumerator):
        endpoint_id, state = self.string(endpoint, 5), self.number(endpoint, 6)
        props = self.properties(endpoint)
        row = {"endpoint_id": endpoint_id, "id": endpoint_id, "name": props.get("friendly_name") or "",
               "display": props.get("friendly_name") or "", "flow": flow, "state": state, "endpoint_state": state,
               "container_id": props.get("container_id"), "endpoint_properties": props, "adapter_properties": {},
               "adapter_id": None, "pnp_instance_id": None, "hardware_ids": [], "ancestry": [], "connectors": []}
        row.update({name: None for name in _PNP_KEYS if name not in row})
        row.update(form_factor=props.get("form_factor"), association=props.get("association"), driver_device_description=None)
        try:
            row["connectors"] = self.topology(endpoint)
            adapters = {item.get("adapter_id") for item in row["connectors"] if item.get("adapter_id")}
            if len(adapters) == 1:
                row["adapter_id"] = next(iter(adapters))
                adapter = ct.c_void_p()
                try:
                    _call(enumerator, 5, (ct.c_wchar_p, row["adapter_id"]), (ct.POINTER(ct.c_void_p), ct.byref(adapter)))
                    row["adapter_properties"] = self.properties(adapter)
                    row["pnp_instance_id"] = row["adapter_properties"].get("instance_id")
                    if not row["pnp_instance_id"]:
                        row["pnp_instance_id"] = self.pnp_property(row["adapter_id"], "instance_id", interface=True)
                finally:
                    _release(adapter)
            row["ancestry"] = self.ancestry(row["pnp_instance_id"])
            if row["ancestry"]:
                first = row["ancestry"][0]
                for name in _PNP_KEYS:
                    row[name] = first.get(name)
                row["driver_device_description"] = first.get("device_description")
        except (OSError, _ReadError, ValueError) as error:
            row["identity_error"] = str(error)
        row.update(classify_endpoint(row))
        row["classification_evidence"] = list(row["evidence"])
        return row

    def collect(self, state_mask):
        initialized = self.ole.CoInitializeEx(None, 0)  # MTA, or use caller's existing apartment.
        if initialized < 0 and initialized != -2147417850:  # RPC_E_CHANGED_MODE
            return []
        enumerator, result = ct.c_void_p(), []
        try:
            clsid = _GUID.from_text("bcde0395-e52f-467c-8e3d-c4579291692e")
            iid = _GUID.from_text("a95664d2-9614-4f35-a746-de8db63617e6")
            code = self.ole.CoCreateInstance(ct.byref(clsid), None, 1, ct.byref(iid), ct.byref(enumerator))
            if code < 0:
                return []
            for flow in (0, 1):
                collection = ct.c_void_p()
                try:
                    _call(enumerator, 3, (ct.c_int32, flow), (ct.c_uint32, state_mask), (ct.POINTER(ct.c_void_p), ct.byref(collection)))
                    for index in range(min(self.number(collection, 3), 4096)):
                        endpoint = ct.c_void_p()
                        try:
                            _call(collection, 4, (ct.c_uint32, index), (ct.POINTER(ct.c_void_p), ct.byref(endpoint)))
                            result.append(self.endpoint(endpoint, flow, enumerator))
                        except (OSError, _ReadError, ValueError):
                            continue
                        finally:
                            _release(endpoint)
                except (OSError, _ReadError, ValueError):
                    continue
                finally:
                    _release(collection)
            return result
        finally:
            _release(enumerator)
            if initialized >= 0:
                self.ole.CoUninitialize()


def windows_audio_endpoints(*, state_mask=1):
    """Return Core Audio identities; unavailable metadata degrades to unknown.

    state_mask defaults to active endpoints. Every COM reference belongs to this
    call; an existing caller COM apartment is neither replaced nor uninitialized.
    """
    if os.name != "nt":
        return []
    try:
        return _WindowsReader().collect(state_mask)
    except (OSError, _ReadError, ValueError):
        return []
