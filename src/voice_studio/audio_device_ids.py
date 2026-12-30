"""Resolve PortAudio indices to opaque Windows endpoint identifiers.

Indices are used only to query the current PortAudio device snapshot. No audio
stream is opened, and device display names never participate in the mapping.
"""
from __future__ import annotations

import ctypes
import importlib
import sys
from numbers import Integral
from typing import Any


_WINDOWS = sys.platform == "win32"
_PA_WASAPI = 13
_WASAPI_HOST_NAME = "Windows WASAPI"


class _GUID(ctypes.Structure):
    _fields_ = [
        ("data1", ctypes.c_uint32),
        ("data2", ctypes.c_uint16),
        ("data3", ctypes.c_uint16),
        ("data4", ctypes.c_ubyte * 8),
    ]


_IID_IMMENDPOINT = _GUID(
    0x1BE09788, 0x6894, 0x4089,
    (ctypes.c_ubyte * 8)(0x85, 0x86, 0x9A, 0x2A, 0x6C, 0x26, 0x5A, 0xC5),
)


def _unresolved() -> dict[str, Any]:
    return {
        "endpoint_id": None,
        "endpoint_flow": None,
        "endpoint_state": None,
        "endpoint_form_factor": None,
        "endpoint_loopback": None,
        "identity_status": "unresolved",
        "identity_source": "unresolved",
    }


def _valid_index(index: Any) -> bool:
    return isinstance(index, Integral) and not isinstance(index, bool) and index >= 0


def _is_wasapi_index(sounddevice: Any, index: int) -> bool:
    """Check PortAudio's enum value, independently of a caller's API label."""
    info = sounddevice._lib.Pa_GetDeviceInfo(index)
    if not info:
        return False
    host = sounddevice._lib.Pa_GetHostApiInfo(info.hostApi)
    return bool(host) and int(host.type) == _PA_WASAPI


def _com_method(pointer: Any, slot: int, result: Any, *arguments: Any) -> Any:
    table = ctypes.cast(pointer, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
    return ctypes.WINFUNCTYPE(result, ctypes.c_void_p, *arguments)(table[slot])


class _WasapiApi:
    def __init__(self, sounddevice: Any) -> None:
        # Loading this exact module reuses sounddevice's initialized DLL. The
        # address check also rejects a mismatched library or private API change.
        self.lib = ctypes.CDLL(sounddevice._libname)
        cffi_address = int(sounddevice._ffi.cast("uintptr_t", sounddevice._lib.Pa_GetDeviceCount))
        native_address = ctypes.cast(self.lib.Pa_GetDeviceCount, ctypes.c_void_p).value
        if cffi_address != native_address:
            raise RuntimeError("PortAudio library does not match sounddevice")
        self.get_device = self.lib.PaWasapi_GetIMMDevice
        self.get_device.argtypes = [ctypes.c_int, ctypes.POINTER(ctypes.c_void_p)]
        self.get_device.restype = ctypes.c_int
        self.get_role = getattr(self.lib, "PaWasapi_GetDeviceRole", None)
        self.is_loopback = getattr(self.lib, "PaWasapi_IsLoopback", None)
        for function in (self.get_role, self.is_loopback):
            if function is not None:
                function.argtypes = [ctypes.c_int]
                function.restype = ctypes.c_int
        self.ole32 = ctypes.OleDLL("ole32")
        self.free = self.ole32.CoTaskMemFree
        self.free.argtypes = [ctypes.c_void_p]
        self.free.restype = None


def _endpoint_id(borrowed: Any, api: _WasapiApi) -> str | None:
    allocated = ctypes.c_void_p()
    try:
        get_id = _com_method(borrowed, 5, ctypes.c_int32, ctypes.POINTER(ctypes.c_void_p))
        if get_id(borrowed, ctypes.byref(allocated)) >= 0 and allocated:
            value = ctypes.wstring_at(allocated)
            return value or None
    finally:
        # GetId allocates this string. Its ownership is separate from the
        # IMMDevice interface borrowed from PortAudio.
        if allocated:
            api.free(allocated)
    return None


def _endpoint_state(borrowed: Any) -> int | None:
    value = ctypes.c_uint32()
    get_state = _com_method(borrowed, 6, ctypes.c_int32, ctypes.POINTER(ctypes.c_uint32))
    if get_state(borrowed, ctypes.byref(value)) >= 0:
        return value.value
    return None


def _endpoint_flow(borrowed: Any) -> int | None:
    endpoint = ctypes.c_void_p()
    query_interface = _com_method(
        borrowed, 0, ctypes.c_int32, ctypes.POINTER(_GUID), ctypes.POINTER(ctypes.c_void_p),
    )
    result = query_interface(borrowed, ctypes.byref(_IID_IMMENDPOINT), ctypes.byref(endpoint))
    if result < 0 or not endpoint:
        return None
    try:
        value = ctypes.c_int()
        get_flow = _com_method(endpoint, 3, ctypes.c_int32, ctypes.POINTER(ctypes.c_int))
        if get_flow(endpoint, ctypes.byref(value)) >= 0 and value.value in (0, 1):
            return value.value
        return None
    finally:
        # QueryInterface owns one additional reference, even if its pointer
        # address equals IMMDevice. Release ONLY that reference.
        _com_method(endpoint, 2, ctypes.c_uint32)(endpoint)


def _query_wasapi(index: int, api: _WasapiApi) -> dict[str, Any]:
    metadata = _unresolved()
    borrowed = ctypes.c_void_p()
    if api.get_device(index, ctypes.byref(borrowed)) < 0 or not borrowed:
        return metadata
    # PortAudio 19.7's PaWasapi_GetIMMDevice returns deviceInfo->device without
    # AddRef. PortAudio releases it during device-list teardown. Never Release
    # this borrowed interface or retain it after this synchronous query.
    for key, read in (
        ("endpoint_id", lambda: _endpoint_id(borrowed, api)),
        ("endpoint_state", lambda: _endpoint_state(borrowed)),
        ("endpoint_flow", lambda: _endpoint_flow(borrowed)),
    ):
        try:
            metadata[key] = read()
        except Exception:
            pass
    if api.get_role is not None:
        try:
            value = api.get_role(index)
            if value >= 0:
                metadata["endpoint_form_factor"] = value
        except Exception:
            pass
    if api.is_loopback is not None:
        try:
            value = api.is_loopback(index)
            if value in (0, 1):
                metadata["endpoint_loopback"] = bool(value)
        except Exception:
            pass
    if metadata["endpoint_id"]:
        metadata["identity_status"] = "resolved"
        metadata["identity_source"] = "portaudio_wasapi_immdevice"
    return metadata


def wasapi_endpoint_identity(index: Any) -> dict[str, Any]:
    """Read current WASAPI endpoint metadata; unavailable fields remain None.

    The current device must belong to PortAudio's WASAPI host API. Other host
    APIs and invalid indices remain unresolved. This does not identify whether
    hardware is physical; Windows PnP metadata must establish that separately.
    """
    if not _WINDOWS or not _valid_index(index):
        return _unresolved()
    try:
        sounddevice = importlib.import_module("sounddevice")
        current_index = int(index)
        if not _is_wasapi_index(sounddevice, current_index):
            return _unresolved()
        return _query_wasapi(current_index, _WasapiApi(sounddevice))
    except Exception:
        return _unresolved()


def attach_endpoint_ids(devices: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Return new device dictionaries with proven endpoint identities only.

    MME, DirectSound, ASIO, and WDM-KS stay available to manual callers, with an
    unresolved identity. Their enumeration order is not an endpoint-ID mapping.
    """
    result = []
    for device in devices:
        metadata = _unresolved()
        if device.get("hostapi_name") == _WASAPI_HOST_NAME and _valid_index(device.get("index")):
            metadata = wasapi_endpoint_identity(device["index"])
        result.append({**device, **metadata})
    return result
