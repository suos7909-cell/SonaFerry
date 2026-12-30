"""Fixed-purpose Windows primitives for VoxMod's own capture-only driver.

Importing this module performs no Windows calls. The descriptor is checked
before loading any DLL. No caller supplied INF, HWID, service or command is
accepted by the mutation methods.
"""
from __future__ import annotations
from contextlib import contextmanager
import ctypes as C
import os
from pathlib import Path
import re
import subprocess
import sys
import uuid

from .voxmod_audio_descriptor import DESCRIPTOR, require_wire_descriptor

DWORD, BOOL, PTR, PWSTR = C.c_uint32, C.c_int32, C.c_void_p, C.c_wchar_p
INVALID_HANDLE = C.c_void_p(-1).value
DRIVER_ACTION_VERIFY = '{F750E6C3-38EE-11D1-85E5-00C04FC295EE}'
WINTRUST_ACTION_GENERIC_VERIFY_V2 = '{00AAC56B-CD44-11D0-8CC2-00C04FC295EE}'
CONFIG_CI_ACTION_VERIFY = '{6078065B-8F22-4B13-BD9B-5B762776F386}'
SP_COPY_NOOVERWRITE = 0x00000008
ERROR_FILE_EXISTS = 80


class WindowsDriverError(OSError):
    def __init__(self, operation, code):
        self.operation = operation
        super().__init__(int(code), f'{operation} failed ({int(code)})')
        self.winerror = int(code)


class GUID(C.Structure):
    _fields_ = [('data', C.c_ubyte * 16)]

    @classmethod
    def parse(cls, text):
        result = cls()
        C.memmove(C.byref(result), uuid.UUID(text).bytes_le, 16)
        return result


class DeviceInfo(C.Structure):
    _fields_ = [('cbSize', DWORD), ('ClassGuid', GUID), ('DevInst', DWORD), ('Reserved', C.c_size_t)]


class DevicePropertyKey(C.Structure):
    _fields_ = [('fmtid', GUID), ('pid', DWORD)]


class InterfaceInfo(C.Structure):
    _fields_ = [('cbSize', DWORD), ('ClassGuid', GUID), ('Flags', DWORD), ('Reserved', C.c_size_t)]


class CatalogInfo(C.Structure):
    _fields_ = [('cbStruct', DWORD), ('version', DWORD), ('catalog', PWSTR), ('tag', PWSTR),
                ('member', PWSTR), ('handle', PTR), ('hash', PTR), ('hashSize', DWORD),
                ('context', PTR), ('admin', PTR)]


class TrustData(C.Structure):
    _fields_ = [('cbStruct', DWORD), ('callback', PTR), ('sip', PTR), ('ui', DWORD),
                ('revocation', DWORD), ('choice', DWORD), ('info', PTR), ('stateAction', DWORD),
                ('state', PTR), ('url', PWSTR), ('flags', DWORD), ('uiContext', DWORD),
                ('signatureSettings', PTR)]


class MajorMinor(C.Structure):
    _fields_ = [('major', DWORD), ('minor', DWORD)]


class DriverVerInfo(C.Structure):
    # SoftPub.h DRIVER_VER_INFO; do not substitute the generic Authenticode
    # policy or omit the two ULONG_PTR fields on 64-bit Windows.
    _fields_ = [('cbStruct', DWORD), ('reserved1', C.c_size_t), ('reserved2', C.c_size_t),
                ('platform', DWORD), ('version', DWORD), ('versionString', C.c_wchar * 260),
                ('signedBy', C.c_wchar * 260), ('signerCert', PTR), ('low', MajorMinor),
                ('high', MajorMinor), ('buildLow', DWORD), ('buildHigh', DWORD)]


class SecurityAttributes(C.Structure):
    _fields_ = [('size', DWORD), ('descriptor', PTR), ('inherit', BOOL)]


class ShellExecuteInfo(C.Structure):
    _fields_ = [('cbSize', DWORD), ('mask', DWORD), ('hwnd', PTR), ('verb', PWSTR),
                ('file', PWSTR), ('parameters', PWSTR), ('directory', PWSTR), ('show', C.c_int),
                ('instance', PTR), ('idlist', PTR), ('className', PWSTR), ('classKey', PTR),
                ('hotKey', DWORD), ('icon', PTR), ('process', PTR)]


class RemoveParams(C.Structure):
    _fields_ = [('headerSize', DWORD), ('function', DWORD), ('scope', DWORD), ('profile', DWORD)]


class DeviceInstallParams(C.Structure):
    _fields_ = [('cbSize', DWORD), ('Flags', DWORD), ('FlagsEx', DWORD), ('hwndParent', PTR),
                ('InstallMsgHandler', PTR), ('InstallMsgHandlerContext', PTR), ('FileQueue', PTR),
                ('ClassInstallReserved', C.c_size_t), ('Reserved', DWORD), ('DriverPath', C.c_wchar * 260)]


class DriverInfo(C.Structure):
    _fields_ = [('cbSize', DWORD), ('DriverType', DWORD), ('Reserved', C.c_size_t),
                ('Description', C.c_wchar * 256), ('MfgName', C.c_wchar * 256),
                ('ProviderName', C.c_wchar * 256), ('DriverDate', DWORD * 2), ('DriverVersion', C.c_uint64)]


class ServiceStatusProcess(C.Structure):
    _fields_ = [(name, DWORD) for name in ('service_type', 'current_state', 'controls_accepted',
        'win32_exit_code', 'service_specific_exit_code', 'checkpoint', 'wait_hint', 'process_id', 'service_flags')]


class ServiceConfig(C.Structure):
    # Pointer fields stay opaque until checked against the bounded API buffer.
    _fields_ = [('service_type', DWORD), ('start_type', DWORD), ('error_control', DWORD),
                ('binary_path', PTR), ('load_order_group', PTR), ('tag_id', DWORD),
                ('dependencies', PTR), ('start_name', PTR), ('display_name', PTR)]


class WaveFormatEx(C.Structure):
    _pack_ = 1  # mmreg.h: WAVEFORMATEX is 18 bytes, not native DWORD-rounded.
    _fields_ = [('format_tag', C.c_uint16), ('channels', C.c_uint16), ('sample_rate', DWORD),
                ('average_bytes_per_second', DWORD), ('block_align', C.c_uint16),
                ('bits_per_sample', C.c_uint16), ('extra_size', C.c_uint16)]


class WaveFormatExtensible(C.Structure):
    _pack_ = 1
    _fields_ = [('format', WaveFormatEx), ('valid_bits', C.c_uint16),
                ('channel_mask', DWORD), ('subformat', GUID)]


def _audio_com_call(pointer, slot, operation, *arguments):
    if not pointer:
        raise WindowsDriverError(operation, 0x80004003)
    types, values = zip(*arguments) if arguments else ((), ())
    table = C.cast(pointer, C.POINTER(C.POINTER(PTR))).contents
    function = C.WINFUNCTYPE(C.c_int32, PTR, *types)(table[slot])
    result = function(pointer, *values)
    if result < 0:
        raise WindowsDriverError(operation, result & 0xffffffff)
    return result


def _audio_com_release(pointer):
    if pointer:
        table = C.cast(pointer, C.POINTER(C.POINTER(PTR))).contents
        # IUnknown::Release returns ULONG, not HRESULT.
        C.WINFUNCTYPE(DWORD, PTR)(table[2])(pointer)


def _capture_mix_format(pointer):
    if not pointer:
        raise WindowsDriverError('IAudioClient.GetMixFormat(null_format)', 0x80004003)
    header = C.cast(pointer, C.POINTER(WaveFormatEx)).contents
    tag, bits, channels = header.format_tag, header.bits_per_sample, header.channels
    valid_bits, channel_mask = bits, None
    if tag == 0xfffe:
        if not 22 <= header.extra_size <= 64:
            raise ValueError('声域虚拟麦扩展音频格式长度无效。')
        extended = C.cast(pointer, C.POINTER(WaveFormatExtensible)).contents
        subformat = str(uuid.UUID(bytes_le=bytes(extended.subformat.data)))
        tag = {'00000001-0000-0010-8000-00aa00389b71': 1,
               '00000003-0000-0010-8000-00aa00389b71': 3}.get(subformat)
        valid_bits, channel_mask = extended.valid_bits, extended.channel_mask
    elif header.extra_size != 0:
        raise ValueError('声域虚拟麦基础音频格式长度无效。')
    encoding = {1: 'pcm_integer', 3: 'ieee_float'}.get(tag)
    if (encoding is None or channels != 2 or header.sample_rate != 48000
            or bits not in ((16, 24, 32) if tag == 1 else (32, 64))
            or not 1 <= valid_bits <= bits or tag == 3 and valid_bits != bits
            or channel_mask not in (None, 0, 3)
            or header.block_align != channels * (bits // 8)
            or header.average_bytes_per_second != header.sample_rate * header.block_align):
        raise ValueError('声域虚拟麦共享格式不符合 48kHz、双声道 PCM/浮点格式要求。')
    return dict(sample_rate=header.sample_rate, channels=channels, bits_per_sample=bits,
        valid_bits_per_sample=valid_bits, encoding=encoding, block_align=header.block_align,
        average_bytes_per_second=header.average_bytes_per_second, channel_mask=channel_mask)


def _bind(dll, name, args, result):
    fn = getattr(dll, name)
    fn.argtypes, fn.restype = args, result
    return fn


def _check(value, operation):
    if not value:
        raise WindowsDriverError(operation, C.get_last_error())
    return value


class WindowsDriverBackend:
    def __init__(self, descriptor=DESCRIPTOR):
        self.descriptor = require_wire_descriptor(descriptor)
        if sys.platform != 'win32' or C.sizeof(PTR) != 8:
            raise OSError('Native 64-bit Windows is required')
        load = lambda name: C.WinDLL(name, use_last_error=True, winmode=0x800)
        self.kernel, self.setup, self.cfg = load('kernel32.dll'), load('setupapi.dll'), load('cfgmgr32.dll')
        self.shell, self.ole = load('shell32.dll'), load('ole32.dll')
        self.trust, self.crypto, self.advapi = load('wintrust.dll'), load('crypt32.dll'), load('advapi32.dll')
        self.newdev = load('newdev.dll')
        self.class_guid, self.interface_guid = GUID.parse(descriptor.class_guid), GUID.parse(descriptor.interface_guid)
        self._prototype()

    def _prototype(self):
        dev = C.POINTER(DeviceInfo)
        for name, args, result in [
            ('SetupDiGetClassDevsW', [PTR, PWSTR, PTR, DWORD], PTR),
            ('SetupDiEnumDeviceInfo', [PTR, DWORD, dev], BOOL),
            ('SetupDiGetDeviceRegistryPropertyW', [PTR, dev, DWORD, PTR, PTR, DWORD, PTR], BOOL),
            ('SetupDiGetDevicePropertyW', [PTR, dev, C.POINTER(DevicePropertyKey), PTR, PTR, DWORD, PTR, DWORD], BOOL),
            ('SetupDiGetDeviceInstanceIdW', [PTR, dev, PWSTR, DWORD, PTR], BOOL),
            ('SetupDiOpenDevRegKey', [PTR, dev, DWORD, DWORD, DWORD, DWORD], PTR),
            ('SetupDiDestroyDeviceInfoList', [PTR], BOOL),
            ('SetupDiCreateDeviceInfoList', [PTR, PTR], PTR),
            ('SetupDiCreateDeviceInfoW', [PTR, PWSTR, PTR, PWSTR, PTR, DWORD, dev], BOOL),
            ('SetupDiSetDeviceRegistryPropertyW', [PTR, dev, DWORD, PTR, DWORD], BOOL),
            ('SetupDiCallClassInstaller', [DWORD, PTR, dev], BOOL),
            ('SetupDiSetClassInstallParamsW', [PTR, dev, PTR, DWORD], BOOL),
            ('SetupDiOpenDeviceInfoW', [PTR, PWSTR, PTR, DWORD, dev], BOOL),
            ('SetupGetInfDriverStoreLocationW', [PWSTR, PTR, PWSTR, PWSTR, DWORD, PTR], BOOL),
            ('SetupCopyOEMInfW', [PWSTR, PWSTR, DWORD, DWORD, PWSTR, DWORD, PTR, PTR], BOOL),
            ('SetupDiEnumDeviceInterfaces', [PTR, PTR, PTR, DWORD, C.POINTER(InterfaceInfo)], BOOL),
            ('SetupDiGetDeviceInterfaceDetailW', [PTR, C.POINTER(InterfaceInfo), PTR, DWORD, PTR, dev], BOOL),
            ('SetupDiGetDeviceInstallParamsW', [PTR, dev, C.POINTER(DeviceInstallParams)], BOOL),
            ('SetupDiSetDeviceInstallParamsW', [PTR, dev, C.POINTER(DeviceInstallParams)], BOOL),
            ('SetupDiBuildDriverInfoList', [PTR, dev, DWORD], BOOL),
            ('SetupDiEnumDriverInfoW', [PTR, dev, DWORD, DWORD, C.POINTER(DriverInfo)], BOOL),
            ('SetupDiDestroyDriverInfoList', [PTR, dev, DWORD], BOOL),
            ('SetupUninstallOEMInfW', [PWSTR, DWORD, PTR], BOOL),
        ]:
            _bind(self.setup, name, args, result)
        _bind(self.cfg, 'CM_Get_DevNode_Status', [PTR, PTR, DWORD, DWORD], DWORD)
        for name in ('GetSystemDirectoryW', 'GetSystemWindowsDirectoryW'):
            _bind(self.kernel, name, [PWSTR, DWORD], DWORD)
        _bind(self.kernel, 'CloseHandle', [PTR], BOOL)
        _bind(self.kernel, 'CreateDirectoryW', [PWSTR, C.POINTER(SecurityAttributes)], BOOL)
        _bind(self.kernel, 'LocalFree', [PTR], PTR)
        _bind(self.kernel, 'CreateMutexW', [PTR, BOOL, PWSTR], PTR)
        _bind(self.kernel, 'WaitForSingleObject', [PTR, DWORD], DWORD)
        _bind(self.kernel, 'ReleaseMutex', [PTR], BOOL)
        _bind(self.kernel, 'CreateFileW', [PWSTR, DWORD, DWORD, C.POINTER(SecurityAttributes), DWORD, DWORD, PTR], PTR)
        _bind(self.kernel, 'WriteFile', [PTR, PTR, DWORD, PTR, PTR], BOOL)
        _bind(self.kernel, 'FlushFileBuffers', [PTR], BOOL)
        _bind(self.kernel, 'MoveFileExW', [PWSTR, PWSTR, DWORD], BOOL)
        _bind(self.kernel, 'GetExitCodeProcess', [PTR, PTR], BOOL)
        _bind(self.kernel, 'GetCurrentProcess', [], PTR)
        _bind(self.shell, 'IsUserAnAdmin', [], BOOL)
        _bind(self.shell, 'ShellExecuteExW', [C.POINTER(ShellExecuteInfo)], BOOL)
        _bind(self.shell, 'SHGetKnownFolderPath', [PTR, DWORD, PTR, PTR], C.c_int32)
        _bind(self.ole, 'CoInitializeEx', [PTR, DWORD], C.c_int32)
        _bind(self.ole, 'CoCreateInstance', [C.POINTER(GUID), PTR, DWORD, C.POINTER(GUID), C.POINTER(PTR)], C.c_int32)
        _bind(self.ole, 'CoUninitialize', [], None)
        _bind(self.ole, 'CoTaskMemFree', [PTR], None)
        _bind(self.advapi, 'ConvertStringSecurityDescriptorToSecurityDescriptorW', [PWSTR, DWORD, PTR, PTR], BOOL)
        _bind(self.advapi, 'ConvertSecurityDescriptorToStringSecurityDescriptorW', [PTR, DWORD, DWORD, PTR, PTR], BOOL)
        _bind(self.advapi, 'GetNamedSecurityInfoW', [PWSTR, DWORD, DWORD, PTR, PTR, PTR, PTR, PTR], DWORD)
        _bind(self.advapi, 'OpenProcessToken', [PTR, DWORD, PTR], BOOL)
        _bind(self.advapi, 'GetTokenInformation', [PTR, C.c_int, PTR, DWORD, PTR], BOOL)
        _bind(self.advapi, 'ConvertSidToStringSidW', [PTR, PTR], BOOL)
        _bind(self.advapi, 'OpenSCManagerW', [PWSTR, PWSTR, DWORD], PTR)
        _bind(self.advapi, 'OpenServiceW', [PTR, PWSTR, DWORD], PTR)
        _bind(self.advapi, 'CloseServiceHandle', [PTR], BOOL)
        _bind(self.advapi, 'QueryServiceStatusEx', [PTR, DWORD, PTR, DWORD, PTR], BOOL)
        _bind(self.advapi, 'QueryServiceConfigW', [PTR, PTR, DWORD, PTR], BOOL)
        _bind(self.trust, 'CryptCATAdminAcquireContext2', [PTR, PTR, PWSTR, PTR, DWORD], BOOL)
        _bind(self.trust, 'CryptCATAdminCalcHashFromFileHandle2', [PTR, PTR, PTR, PTR, DWORD], BOOL)
        _bind(self.trust, 'CryptCATAdminReleaseContext', [PTR, DWORD], BOOL)
        _bind(self.trust, 'WinVerifyTrust', [PTR, PTR, C.POINTER(TrustData)], C.c_int32)
        _bind(self.crypto, 'CertFreeCertificateContext', [PTR], BOOL)
        _bind(self.newdev, 'DiInstallDevice', [PTR, PTR, dev, C.POINTER(DriverInfo), DWORD, C.POINTER(BOOL)], BOOL)

    def is_admin(self):
        return bool(self.shell.IsUserAnAdmin())

    def current_user_sid(self):
        token = PTR()
        _check(self.advapi.OpenProcessToken(self.kernel.GetCurrentProcess(), 8, C.byref(token)), 'OpenProcessToken')
        try:
            needed = DWORD()
            self.advapi.GetTokenInformation(token, 1, None, 0, C.byref(needed))
            if C.get_last_error() != 122 or not 16 <= needed.value <= 131072:
                raise WindowsDriverError('GetTokenInformation(size)', C.get_last_error())
            buffer = C.create_string_buffer(needed.value)
            _check(self.advapi.GetTokenInformation(token, 1, buffer, len(buffer), C.byref(needed)), 'GetTokenInformation(TokenUser)')
            sid = C.cast(buffer, C.POINTER(PTR))[0]
            text = PTR()
            _check(self.advapi.ConvertSidToStringSidW(sid, C.byref(text)), 'ConvertSidToStringSidW')
            try:
                return C.wstring_at(text)
            finally:
                self.kernel.LocalFree(text)
        finally:
            self.kernel.CloseHandle(token)

    def user_data_directory(self):
        # Resolve for the current token, not LOCALAPPDATA/USERPROFILE inherited
        # from a lower-trust process or a different administrator account.
        folder, path = GUID.parse('{F1B32785-6FBA-4FCF-9D55-7B8E7F157091}'), PTR()
        result = self.shell.SHGetKnownFolderPath(C.byref(folder), 0, None, C.byref(path))
        try:
            if result != 0 or not path:
                raise WindowsDriverError('SHGetKnownFolderPath(LocalAppData)', result & 0xffffffff)
            return Path(C.wstring_at(path)) / 'VoxModLocal'
        finally:
            if path:
                self.ole.CoTaskMemFree(path)

    def _directory(self, name):
        buf = C.create_unicode_buffer(32768)
        count = _check(getattr(self.kernel, name)(buf, len(buf)), name)
        if count >= len(buf):
            raise WindowsDriverError(name, 122)
        return Path(buf.value)

    def system_directory(self):
        return self._directory('GetSystemDirectoryW')

    def windows_directory(self):
        return self._directory('GetSystemWindowsDirectoryW')

    def _property(self, handle, info, prop, multi=False):
        buf, needed = C.create_string_buffer(16384), DWORD()
        if not self.setup.SetupDiGetDeviceRegistryPropertyW(handle, C.byref(info), prop, None, buf, len(buf), C.byref(needed)):
            if C.get_last_error() in (2, 13):
                return [] if multi else None
            raise WindowsDriverError('SetupDiGetDeviceRegistryPropertyW', C.get_last_error())
        if needed.value > len(buf) or needed.value % 2:
            raise WindowsDriverError('registry_property_length', 13)
        text = buf.raw[:needed.value].decode('utf-16-le').rstrip('\0')
        return text.split('\0') if multi and text else ([] if multi else text)

    def _instance(self, handle, info):
        buf = C.create_unicode_buffer(4096)
        _check(self.setup.SetupDiGetDeviceInstanceIdW(handle, C.byref(info), buf, len(buf), None), 'SetupDiGetDeviceInstanceIdW')
        return buf.value

    def _problem_status(self, handle, info):
        """Best-effort read-only NTSTATUS context, never a readiness decision."""
        key = DevicePropertyKey(GUID.parse('{4340a6c5-93fa-4706-972c-7b648008a5a7}'), 12)
        kind, value, needed = DWORD(), DWORD(), DWORD()
        ok = self.setup.SetupDiGetDevicePropertyW(
            handle, C.byref(info), C.byref(key), C.byref(kind), C.byref(value),
            C.sizeof(value), C.byref(needed), 0)
        if not ok:
            # A missing/denied diagnostic property must not hide the PnP code
            # or turn an otherwise valid device into an installation failure.
            return dict(problem_status=None, problem_status_hex=None,
                        problem_status_query_error=C.get_last_error() & 0xffffffff)
        if kind.value != 0x18 or needed.value != C.sizeof(value):
            return dict(problem_status=None, problem_status_hex=None,
                        problem_status_query_error=13)
        return dict(problem_status=value.value, problem_status_hex=f'0x{value.value:08X}',
                    problem_status_query_error=None)

    def device_problem_status(self, instance):
        """Diagnostic snapshot only; excluded from all ownership comparisons."""
        if not isinstance(instance, str) or not re.fullmatch(r'ROOT\\VOXMODAUDIO\\[0-9A-F]{4}', instance, re.I):
            raise ValueError('Expected a VoxMod instance ID')
        handle = self.setup.SetupDiCreateDeviceInfoList(None, None)
        if handle == INVALID_HANDLE:
            return dict(problem_status=None, problem_status_hex=None,
                        problem_status_query_error=C.get_last_error() & 0xffffffff)
        try:
            info = DeviceInfo(cbSize=C.sizeof(DeviceInfo))
            if not self.setup.SetupDiOpenDeviceInfoW(handle, instance, None, 0, C.byref(info)):
                return dict(problem_status=None, problem_status_hex=None,
                            problem_status_query_error=C.get_last_error() & 0xffffffff)
            if (self._instance(handle, info).casefold() != instance.casefold()
                    or self.descriptor.hardware_id.casefold() not in
                    {v.casefold() for v in self._property(handle, info, 1, True)}):
                return dict(problem_status=None, problem_status_hex=None,
                            problem_status_query_error=13)
            return self._problem_status(handle, info)
        finally:
            self.setup.SetupDiDestroyDeviceInfoList(handle)

    def _enumerate(self, present):
        # Enumerate all classes so an own HWID bound to a wrong class is caught,
        # not mistaken for a missing device and duplicated.
        handle = self.setup.SetupDiGetClassDevsW(None, None, None, 4 | (2 if present else 0))
        if handle == INVALID_HANDLE:
            raise WindowsDriverError('SetupDiGetClassDevsW', C.get_last_error())
        rows = []
        try:
            for index in range(16384):
                info = DeviceInfo(cbSize=C.sizeof(DeviceInfo))
                if not self.setup.SetupDiEnumDeviceInfo(handle, index, C.byref(info)):
                    if C.get_last_error() == 259:
                        return rows
                    raise WindowsDriverError('SetupDiEnumDeviceInfo', C.get_last_error())
                hardware = self._property(handle, info, 1, True)
                if self.descriptor.hardware_id.casefold() not in {v.casefold() for v in hardware}:
                    continue
                row = dict(instance_id=self._instance(handle, info), hardware_ids=hardware,
                           class_guid='{' + str(uuid.UUID(bytes_le=bytes(info.ClassGuid.data))) + '}',
                           service=self._property(handle, info, 4), present=present)
                status, problem = DWORD(), DWORD()
                cr = self.cfg.CM_Get_DevNode_Status(C.byref(status), C.byref(problem), info.DevInst, 0)
                row.update(started=bool(status.value & 8) if cr == 0 else False,
                           problem_code=problem.value if cr == 0 else None, config_manager_result=cr)
                key = self.setup.SetupDiOpenDevRegKey(handle, C.byref(info), 1, 0, 2, 0x20019)
                if key and key != INVALID_HANDLE:
                    import winreg
                    try:
                        for field, value in [('driver_inf', 'InfPath'), ('driver_version', 'DriverVersion')]:
                            try:
                                row[field] = winreg.QueryValueEx(key, value)[0]
                            except FileNotFoundError:
                                row[field] = None
                    finally:
                        winreg.CloseKey(key)
                rows.append(row)
            raise WindowsDriverError('enumeration_limit', 122)
        finally:
            self.setup.SetupDiDestroyDeviceInfoList(handle)

    def enumerate_devices(self):
        present = {r['instance_id'].casefold() for r in self._enumerate(True)}
        rows = self._enumerate(False)
        for row in rows:
            row['present'] = row['instance_id'].casefold() in present
        return rows

    def driver_store_root(self, published_inf):
        if not isinstance(published_inf, str) or not re.fullmatch(r'oem[0-9]+\.inf', published_inf, re.I):
            raise ValueError('Expected a published OEM INF basename')
        buf = C.create_unicode_buffer(32768)
        _check(self.setup.SetupGetInfDriverStoreLocationW(str(self.windows_directory() / 'INF' / published_inf),
               None, None, buf, len(buf), None), 'SetupGetInfDriverStoreLocationW')
        # Do not resolve away reparse points: high-level code rejects them.
        target, root = Path(buf.value).absolute(), (self.system_directory() / 'DriverStore' / 'FileRepository').absolute()
        if not target.is_relative_to(root) or target.name.casefold() != 'voxmodaudio.inf':
            raise ValueError('OEM INF does not resolve to the fixed VoxMod DriverStore package')
        return target.parent

    def published_package_root(self, published_inf):
        """An absent published INF is distinct from an unreadable/invalid store."""
        from .voxmod_driver_install import _ordinary
        if not isinstance(published_inf, str) or not re.fullmatch(r'oem[0-9]+\.inf', published_inf, re.I):
            raise ValueError('Expected a published OEM INF basename')
        published = self.windows_directory() / 'INF' / published_inf
        try:
            _ordinary(published)
        except FileNotFoundError:
            # Verify the fixed parent still exists; do not interpret a broken
            # Windows INF directory or an access failure as an absent package.
            _ordinary(published.parent)
            return None
        return self.driver_store_root(published_inf)

    def staged_package_root(self, root):
        """Resolve the package Windows actually retained after add-driver.

        Identical INF content may reuse an older signed SYS/CAT already in the
        store. Callers must hash this result before creating/binding a node.
        """
        key = os.path.normcase(str(Path(root).absolute()))
        published = getattr(self, '_staged_packages', {}).get(key)
        if not published:
            raise ValueError('No successful fixed package staging result for this source')
        # SetupGetInfDriverStoreLocation accepts an OEM published name, not a
        # source INF path/content search. Use SetupCopyOEMInf's native result.
        return self.driver_store_root(published)

    def _service_image_path(self, value):
        if (not isinstance(value, str) or not value or len(value) > 32768
                or any(ord(character) < 32 for character in value)):
            raise ValueError('Invalid kernel-driver ImagePath')
        if value.startswith('"') and value.endswith('"'):
            value = value[1:-1]
        if value.casefold().startswith('\\systemroot\\'):
            value = str(self.windows_directory() / value[len('\\SystemRoot\\'):])
        elif value.casefold().startswith('%systemroot%\\'):
            value = str(self.windows_directory() / value[len('%SystemRoot%\\'):])
        elif value.startswith('\\??\\'):
            value = value[4:]
        if '%' in value or not Path(value).is_absolute() or '"' in value or '..' in Path(value).parts:
            raise ValueError('Unrecognized service ImagePath; no guessed replacement')
        return Path(value)

    def _driver_service_registry(self):
        import winreg
        try:
            key = winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, 'SYSTEM\\CurrentControlSet\\Services\\' + self.descriptor.service,
                                0, winreg.KEY_READ | winreg.KEY_WOW64_64KEY)
        except FileNotFoundError as error:
            if error.winerror == 2:
                return None
            raise
        with key:
            value, kind = winreg.QueryValueEx(key, 'ImagePath')
            service_type, type_kind = winreg.QueryValueEx(key, 'Type')
        if kind not in (winreg.REG_SZ, winreg.REG_EXPAND_SZ) or type_kind != winreg.REG_DWORD or type(service_type) is not int:
            raise ValueError('Invalid kernel-driver service registry value types')
        return dict(service_type=service_type, image_path=str(self._service_image_path(value)))

    def service_binary(self):
        registry = self._driver_service_registry()
        if registry is None:
            # Keep the existing exact-absence contract for read-only cleanup
            # diagnostics; access errors above must not be treated as absence.
            raise FileNotFoundError(2, 'VoxModAudio service registry key is absent', None, 2)
        if registry['service_type'] != 1:
            raise ValueError('Expected a kernel-driver ImagePath')
        return Path(registry['image_path'])

    def driver_service_snapshot(self):
        """Read only the fixed driver service; never start/stop it or elevate rights."""
        if self.descriptor.service != 'VoxModAudio':
            raise ValueError('Expected the fixed VoxModAudio service')
        manager = _check(self.advapi.OpenSCManagerW(None, None, 1), 'OpenSCManagerW(query_driver)')
        service = None
        try:
            service = self.advapi.OpenServiceW(manager, 'VoxModAudio', 0x0001 | 0x0004)
            if not service:
                error = C.get_last_error()
                if error != 1060:
                    raise WindowsDriverError('OpenServiceW(query_driver)', error)
                if self._driver_service_registry() is not None:
                    raise WindowsDriverError('service_registry_scm_mismatch', 13)
                return dict(service='VoxModAudio', exists=False, registry_absent=True)
            needed = DWORD()
            status = ServiceStatusProcess()
            _check(self.advapi.QueryServiceStatusEx(service, 0, C.byref(status), C.sizeof(status),
                C.byref(needed)), 'QueryServiceStatusEx(driver)')
            before_state, before_type = status.current_state, status.service_type
            C.set_last_error(0)
            sized = self.advapi.QueryServiceConfigW(service, None, 0, C.byref(needed))
            error = C.get_last_error()
            if sized or error != 122 or not C.sizeof(ServiceConfig) <= needed.value <= 8192:
                raise WindowsDriverError('QueryServiceConfigW(driver_size)', error or 13)
            buffer = C.create_string_buffer(needed.value)
            _check(self.advapi.QueryServiceConfigW(service, buffer, len(buffer), C.byref(needed)),
                   'QueryServiceConfigW(driver)')
            config = C.cast(buffer, C.POINTER(ServiceConfig)).contents
            offset = int(config.binary_path or 0) - C.addressof(buffer)
            if offset < C.sizeof(ServiceConfig) or offset % 2 or offset + 2 > len(buffer):
                raise WindowsDriverError('QueryServiceConfigW(driver_path_bounds)', 13)
            raw, end = buffer.raw[offset:], None
            for index in range(0, len(raw) - 1, 2):
                if raw[index:index + 2] == b'\x00\x00':
                    end = index
                    break
            if end is None:
                raise WindowsDriverError('QueryServiceConfigW(driver_path_termination)', 13)
            image_path = str(self._service_image_path(raw[:end].decode('utf-16-le')))
            registry = self._driver_service_registry()
            if registry is None:
                raise WindowsDriverError('service_registry_scm_mismatch', 13)
            _check(self.advapi.QueryServiceStatusEx(service, 0, C.byref(status), C.sizeof(status),
                C.byref(needed)), 'QueryServiceStatusEx(driver_recheck)')
            if status.current_state != before_state or status.service_type != before_type:
                raise WindowsDriverError('service_state_changed_during_query', 1237)
            return dict(service='VoxModAudio', exists=True, state=int(status.current_state),
                service_type=int(status.service_type), scm_service_type=int(config.service_type),
                registry_service_type=registry['service_type'], scm_image_path=image_path,
                registry_image_path=registry['image_path'])
        finally:
            if service:
                self.advapi.CloseServiceHandle(service)
            self.advapi.CloseServiceHandle(manager)

    def driver_service_consumers(self):
        """All present/nonpresent PnP users of the fixed service, not just our HWID."""
        if self.descriptor.service != 'VoxModAudio':
            raise ValueError('Expected the fixed VoxModAudio service')
        handle = self.setup.SetupDiGetClassDevsW(None, None, None, 4)
        if handle == INVALID_HANDLE:
            raise WindowsDriverError('SetupDiGetClassDevsW(service_consumers)', C.get_last_error())
        consumers = []
        try:
            for index in range(16384):
                info = DeviceInfo(cbSize=C.sizeof(DeviceInfo))
                if not self.setup.SetupDiEnumDeviceInfo(handle, index, C.byref(info)):
                    if C.get_last_error() == 259:
                        return consumers
                    raise WindowsDriverError('SetupDiEnumDeviceInfo(service_consumers)', C.get_last_error())
                service = self._property(handle, info, 4)
                if isinstance(service, str) and service.casefold() == 'voxmodaudio':
                    consumers.append(self._instance(handle, info))
            raise WindowsDriverError('service_consumer_enumeration_limit', 122)
        finally:
            self.setup.SetupDiDestroyDeviceInfoList(handle)

    def registered_interfaces(self, *, include_nonpresent=False):
        handle = self.setup.SetupDiGetClassDevsW(C.byref(self.interface_guid), None, None, 0x10 | (0 if include_nonpresent else 2))
        if handle == INVALID_HANDLE:
            raise WindowsDriverError('SetupDiGetClassDevsW(interface)', C.get_last_error())
        rows = []
        try:
            for index in range(256):
                item = InterfaceInfo(cbSize=C.sizeof(InterfaceInfo))
                if not self.setup.SetupDiEnumDeviceInterfaces(handle, None, C.byref(self.interface_guid), index, C.byref(item)):
                    if C.get_last_error() == 259:
                        return rows
                    raise WindowsDriverError('SetupDiEnumDeviceInterfaces', C.get_last_error())
                needed = DWORD()
                self.setup.SetupDiGetDeviceInterfaceDetailW(handle, C.byref(item), None, 0, C.byref(needed), None)
                if C.get_last_error() != 122 or not 8 <= needed.value <= 32768:
                    raise WindowsDriverError('SetupDiGetDeviceInterfaceDetailW(size)', C.get_last_error())
                buf, dev = C.create_string_buffer(needed.value), DeviceInfo(cbSize=C.sizeof(DeviceInfo))
                C.cast(buf, C.POINTER(DWORD))[0] = 8  # cbSize on native x64; DevicePath offset is 4.
                _check(self.setup.SetupDiGetDeviceInterfaceDetailW(handle, C.byref(item), buf, len(buf), None, C.byref(dev)),
                       'SetupDiGetDeviceInterfaceDetailW')
                path = C.wstring_at(C.addressof(buf) + 4, (len(buf) - 4) // 2).split('\0', 1)[0]
                rows.append(dict(instance_id=self._instance(handle, dev), interface_path=path,
                                 interface_guid=self.descriptor.interface_guid, active=bool(item.Flags & 1)))
            raise WindowsDriverError('interface_enumeration_limit', 122)
        finally:
            self.setup.SetupDiDestroyDeviceInfoList(handle)

    def _capture_probe_identity(self, endpoint_id):
        # Metadata only: never Activate arbitrary Windows microphones.
        from .audio_hardware import windows_audio_endpoints
        from .voxmod_audio_descriptor import classify_metadata, driver_node
        from .voxmod_driver_install import _interface, _matching_row
        if (not isinstance(endpoint_id, str) or not 1 <= len(endpoint_id) <= 4096
                or any(ord(char) < 32 for char in endpoint_id)):
            raise ValueError('声域虚拟麦端点 ID 无效。')
        devices = self.enumerate_devices()
        if len(devices) != 1:
            raise ValueError('无法唯一确认声域独立声卡实例，未探测其他音频端点。')
        device = devices[0]
        _matching_row(device, descriptor=self.descriptor)
        if device.get('present') is not True or device.get('started') is not True or device.get('problem_code') != 0:
            raise ValueError('声域独立声卡尚未正常启动，未激活音频端点。')
        rows = windows_audio_endpoints(state_mask=1)
        matches = [row for row in rows if row.get('id', row.get('endpoint_id')) == endpoint_id]
        if len(matches) != 1:
            raise ValueError('声域虚拟麦端点不唯一或不再处于启用状态。')
        row = matches[0]
        metadata, node = classify_metadata(row, self.descriptor), driver_node(row, self.descriptor)
        if (not metadata or metadata.get('route_status') != 'verified' or not node
                or str(node.get('instance_id') or node.get('pnp_instance_id') or '').casefold()
                    != device['instance_id'].casefold()
                or row.get('flow', row.get('endpoint_flow')) != 1 or row.get('state', row.get('endpoint_state')) != 1):
            raise ValueError('端点不是已核对的声域捕获线路，未激活其他软件声卡。')
        return dict(endpoint_id=endpoint_id, device=device, interface_path=_interface(self, device['instance_id']))

    def probe_capture_audio_client(self, endpoint_id):
        """Read-only shared-engine preflight; never Initialize/Start/GetService.

        This is not proof that a stream or game records audio samples.
        """
        identity = self._capture_probe_identity(endpoint_id)
        initialized = self.ole.CoInitializeEx(None, 0)
        if initialized < 0 and (initialized & 0xffffffff) != 0x80010106:
            raise WindowsDriverError('CoInitializeEx(capture_probe)', initialized & 0xffffffff)
        enumerator, device, client, mix = PTR(), PTR(), PTR(), PTR()
        try:
            clsid = GUID.parse('{BCDE0395-E52F-467C-8E3D-C4579291692E}')
            iid = GUID.parse('{A95664D2-9614-4F35-A746-DE8DB63617E6}')
            result = self.ole.CoCreateInstance(C.byref(clsid), None, 1, C.byref(iid), C.byref(enumerator))
            if result < 0:
                raise WindowsDriverError('CoCreateInstance(MMDeviceEnumerator)', result & 0xffffffff)
            _audio_com_call(enumerator, 5, 'IMMDeviceEnumerator.GetDevice',
                (PWSTR, endpoint_id), (C.POINTER(PTR), C.byref(device)))
            state = DWORD()
            _audio_com_call(device, 6, 'IMMDevice.GetState', (C.POINTER(DWORD), C.byref(state)))
            if state.value != 1:
                raise WindowsDriverError('IMMDevice.GetState(not_active)', 0x88890004)
            audio_iid = GUID.parse('{1CB9AD4C-DBFA-4C32-B178-C2F568A703B2}')
            _audio_com_call(device, 3, 'IMMDevice.Activate(IAudioClient)',
                (C.POINTER(GUID), C.byref(audio_iid)), (DWORD, 1), (PTR, None),
                (C.POINTER(PTR), C.byref(client)))
            _audio_com_call(client, 8, 'IAudioClient.GetMixFormat', (C.POINTER(PTR), C.byref(mix)))
            format_info = _capture_mix_format(mix)
            default, minimum = C.c_int64(), C.c_int64()
            _audio_com_call(client, 9, 'IAudioClient.GetDevicePeriod',
                (C.POINTER(C.c_int64), C.byref(default)), (C.POINTER(C.c_int64), C.byref(minimum)))
            if not 0 < minimum.value <= default.value <= 10_000_000:
                raise ValueError('声域虚拟麦音频调度周期无效。')
            if self._capture_probe_identity(endpoint_id) != identity:
                raise ValueError('探测期间声域硬件或捕获端点发生变化，请重新检测。')
            return dict(verified=True, endpoint_id=endpoint_id, format=format_info,
                period=dict(default_hns=default.value, minimum_hns=minimum.value),
                scope='shared_audio_client_readonly_preflight', stream_initialized=False,
                captured_audio_verified=False)
        finally:
            try:
                if mix:
                    self.ole.CoTaskMemFree(mix)
            finally:
                try:
                    _audio_com_release(client)
                finally:
                    try:
                        _audio_com_release(device)
                    finally:
                        try:
                            _audio_com_release(enumerator)
                        finally:
                            if initialized >= 0:
                                self.ole.CoUninitialize()

    def _catalog_member(self, root, member, algorithm, policy_guid):
        import msvcrt
        if policy_guid not in (WINTRUST_ACTION_GENERIC_VERIFY_V2, CONFIG_CI_ACTION_VERIFY):
            raise ValueError('Expected a fixed catalog publisher/configuration policy')
        admin, action = PTR(), GUID.parse(policy_guid)
        # This subsystem selects the Windows driver catalog hash/database. It
        # is distinct from the policy used to verify the exact member below.
        subsystem = GUID.parse(DRIVER_ACTION_VERIFY)
        _check(self.trust.CryptCATAdminAcquireContext2(C.byref(admin), C.byref(subsystem), algorithm, None, 0),
               'CryptCATAdminAcquireContext2')
        try:
            with (Path(root) / member).open('rb') as stream:
                handle, size = PTR(msvcrt.get_osfhandle(stream.fileno())), DWORD()
                _check(self.trust.CryptCATAdminCalcHashFromFileHandle2(admin, handle, C.byref(size), None, 0), 'catalog_hash_size')
                if not 1 <= size.value <= 128:
                    raise ValueError('Unexpected catalog digest length')
                digest = (C.c_ubyte * size.value)()
                _check(self.trust.CryptCATAdminCalcHashFromFileHandle2(admin, handle, C.byref(size), digest, 0), 'catalog_hash')
                catalog = CatalogInfo(cbStruct=C.sizeof(CatalogInfo), catalog=str(Path(root) / 'VoxModAudio.cat'),
                    tag=bytes(digest).hex().upper(), member=str(Path(root) / member), handle=handle,
                    hash=C.cast(digest, PTR), hashSize=size.value, admin=admin)
                # DRIVER_VER_INFO belongs to the WHQL/driver add-on policy.
                # Passing it to either policy here would give it the wrong ABI.
                data = TrustData(cbStruct=C.sizeof(TrustData), callback=None,
                    ui=2, choice=2, info=C.cast(C.pointer(catalog), PTR), stateAction=1,
                    flags=0x1000 | 0x2000 | 0x400 | 0x80, uiContext=1)
                try:
                    result = self.trust.WinVerifyTrust(INVALID_HANDLE, C.byref(action), C.byref(data))
                    if result != 0:  # LONG, never SUCCEEDED/HRESULT semantics.
                        raise WindowsDriverError('WinVerifyTrust(' + policy_guid + ')', result & 0xffffffff)
                finally:
                    data.stateAction = 2
                    self.trust.WinVerifyTrust(INVALID_HANDLE, C.byref(action), C.byref(data))
                return dict(file=member, verified=True, member_digest_algorithm=algorithm,
                            policy=policy_guid, result=0)
        finally:
            self.trust.CryptCATAdminReleaseContext(admin, 0)

    def catalog_members(self, root):
        # Every exact INF/SYS catalog member must pass BOTH publisher trust
        # and the current configuration CI provider, using the same digest.
        # DRIVER_ACTION_VERIFY is a WHQL Authenticode add-on, not a universal
        # KMCS admission test: a valid cross-signed package can fail that policy.
        # These read-only checks do not prove actual kernel admission/startup.
        rows = []
        for member in ('VoxModAudio.inf', 'VoxModAudio.sys'):
            error = None
            for algorithm in ('SHA256', 'SHA1'):
                try:
                    publisher = self._catalog_member(root, member, algorithm, WINTRUST_ACTION_GENERIC_VERIFY_V2)
                    configuration = self._catalog_member(root, member, algorithm, CONFIG_CI_ACTION_VERIFY)
                    rows.append(dict(file=member, verified=True, member_digest_algorithm=algorithm,
                                     authenticode_result=publisher['result'], config_ci_result=configuration['result']))
                    break
                except (OSError, ValueError) as candidate:
                    error = candidate
            else:
                raise error
        return dict(schema='voxmod-catalog-trust-v2', verified=True, policy='AUTHENTICODE_AND_CONFIG_CI',
                    publisher_policy=WINTRUST_ACTION_GENERIC_VERIFY_V2, configuration_policy=CONFIG_CI_ACTION_VERIFY,
                    publisher_verified=True, configuration_policy_verified=True, kernel_policy_verified=False,
                    members=rows,
                    cached_url_retrieval=True, fresh_online_revocation=False,
                    configuration_policy_scope='current_process_default_configuration',
                    runtime_code_integrity_compatibility='requires_actual_start')

    @contextmanager
    def installation_lock(self):
        handle = _check(self.kernel.CreateMutexW(None, False, 'Global\\VoxMod-NativeAudio-Install-v1'), 'CreateMutexW')
        acquired = False
        try:
            if self.kernel.WaitForSingleObject(handle, 0) not in (0, 0x80):
                raise WindowsDriverError('native_driver_install_busy', 170)
            acquired = True
            yield
        finally:
            if acquired:
                self.kernel.ReleaseMutex(handle)
            self.kernel.CloseHandle(handle)

    @contextmanager
    def secure_package_stage(self, source):
        security = PTR()
        _check(self.advapi.ConvertStringSecurityDescriptorToSecurityDescriptorW('D:P(A;;FA;;;SY)(A;;FA;;;BA)',
               1, C.byref(security), None), 'stage_security_descriptor')
        stage = self.windows_directory() / 'Temp' / ('VoxMod-NativeAudio-' + uuid.uuid4().hex)
        created = False
        try:
            attrs = SecurityAttributes(C.sizeof(SecurityAttributes), security, False)
            _check(self.kernel.CreateDirectoryW(str(stage), C.byref(attrs)), 'CreateDirectoryW(stage)')
            created = True
            for item in self.descriptor.files:
                with (Path(source) / item.name).open('rb') as stream:
                    data = stream.read(item.size + 1)
                if len(data) != item.size:
                    raise ValueError('Package changed during staging')
                with (stage / item.name).open('xb') as stream:
                    stream.write(data)
                    stream.flush()
            yield stage
        finally:
            self.kernel.LocalFree(security)
            if created:
                for item in self.descriptor.files:
                    (stage / item.name).unlink(missing_ok=True)
                stage.rmdir()

    def create_root_device(self):
        handle = self.setup.SetupDiCreateDeviceInfoList(C.byref(self.class_guid), None)
        if handle == INVALID_HANDLE:
            raise WindowsDriverError('SetupDiCreateDeviceInfoList', C.get_last_error())
        try:
            info = DeviceInfo(cbSize=C.sizeof(DeviceInfo))
            _check(self.setup.SetupDiCreateDeviceInfoW(handle, r'ROOT\VOXMODAUDIO\0000', C.byref(self.class_guid),
                   None, None, 0, C.byref(info)), 'SetupDiCreateDeviceInfoW')
            data = (self.descriptor.hardware_id + '\0\0').encode('utf-16-le')
            buf = C.create_string_buffer(data)
            _check(self.setup.SetupDiSetDeviceRegistryPropertyW(handle, C.byref(info), 1, buf, len(data)), 'set_fixed_hardware_id')
            _check(self.setup.SetupDiCallClassInstaller(0x19, handle, C.byref(info)), 'DIF_REGISTERDEVICE')
            return self._instance(handle, info)
        finally:
            self.setup.SetupDiDestroyDeviceInfoList(handle)

    def remove_created_device(self, instance):
        # Revalidate inside the actual removal operation, not only in caller.
        current = self.enumerate_devices()
        rows = [r for r in current if r['instance_id'].casefold() == instance.casefold()]
        if (len(rows) != 1 or not instance.casefold().startswith('root\\voxmodaudio\\')
                or rows[0]['class_guid'].casefold() != self.descriptor.class_guid.casefold()
                or (rows[0].get('service') or '').casefold() not in ('', self.descriptor.service.casefold())
                or rows[0].get('driver_version') not in (None, '', self.descriptor.driver_version)):
            raise ValueError('Created devnode identity changed; no removal performed')
        handle = self.setup.SetupDiCreateDeviceInfoList(None, None)
        if handle == INVALID_HANDLE:
            raise WindowsDriverError('SetupDiCreateDeviceInfoList(remove)', C.get_last_error())
        try:
            info = DeviceInfo(cbSize=C.sizeof(DeviceInfo))
            _check(self.setup.SetupDiOpenDeviceInfoW(handle, instance, None, 0, C.byref(info)), 'SetupDiOpenDeviceInfoW(remove)')
            hardware = self._property(handle, info, 1, True)
            if (self.descriptor.hardware_id.casefold() not in {x.casefold() for x in hardware}
                    or self._instance(handle, info).casefold() != instance.casefold()
                    or bytes(info.ClassGuid.data) != bytes(self.class_guid.data)):
                raise ValueError('Removal hardware identity changed')
            params = RemoveParams(8, 5, 1, 0)
            _check(self.setup.SetupDiSetClassInstallParamsW(handle, C.byref(info), C.byref(params), C.sizeof(params)), 'DIF_REMOVE(params)')
            _check(self.setup.SetupDiCallClassInstaller(5, handle, C.byref(info)), 'DIF_REMOVE')
        finally:
            self.setup.SetupDiDestroyDeviceInfoList(handle)

    # Machine records authorize removal of a node created by this installer.
    # They are distinct from the user's reversible audio-preference journal.
    _LIFECYCLE_SDDL = 'O:BAG:BAD:P(A;OICI;FA;;;SY)(A;OICI;FA;;;BA)(A;OICI;FR;;;BU)'

    def _security_text(self, descriptor):
        text = PTR()
        _check(self.advapi.ConvertSecurityDescriptorToStringSecurityDescriptorW(
            descriptor, 1, 7, C.byref(text), None), 'lifecycle_security_string')
        try:
            return C.wstring_at(text)
        finally:
            self.kernel.LocalFree(text)

    def _assert_lifecycle_acl(self, path, *, directory):
        from .voxmod_driver_install import _ordinary
        path = _ordinary(path)
        info = path.stat()
        if (directory and not path.is_dir()) or (not directory and (not path.is_file() or info.st_nlink != 1)):
            raise ValueError('Lifecycle path is not an ordinary unlinked file/directory')
        actual, expected = PTR(), PTR()
        error = self.advapi.GetNamedSecurityInfoW(str(path), 1, 7, None, None, None, None, C.byref(actual))
        if error:
            raise WindowsDriverError('lifecycle_GetNamedSecurityInfoW', error)
        # File ACEs inherit the directory's read-only Users grant. Build a
        # canonical expected SD rather than depending on SDDL SID aliases.
        sddl = self._LIFECYCLE_SDDL if directory else self._LIFECYCLE_SDDL.replace(';OICI;', ';;')
        try:
            _check(self.advapi.ConvertStringSecurityDescriptorToSecurityDescriptorW(sddl, 1,
                C.byref(expected), None), 'lifecycle_expected_security')
            if self._security_text(actual) != self._security_text(expected):
                raise ValueError('Lifecycle owner/DACL differs from the protected product policy')
        finally:
            if actual:
                self.kernel.LocalFree(actual)
            if expected:
                self.kernel.LocalFree(expected)
        return path

    def lifecycle_data_directory(self):
        from .voxmod_driver_install import _ordinary
        folder, value, security = GUID.parse('{62AB5D82-FDC1-4DC3-A9DD-070D1D495D97}'), PTR(), PTR()
        result = self.shell.SHGetKnownFolderPath(C.byref(folder), 0, None, C.byref(value))
        try:
            if result != 0 or not value:
                raise WindowsDriverError('SHGetKnownFolderPath(ProgramData)', result & 0xffffffff)
            base = _ordinary(Path(C.wstring_at(value)))
            path = base / 'VoxModNativeAudio'
            if not path.exists():
                if not self.is_admin():
                    raise WindowsDriverError('lifecycle_administrator_required', 5)
                _check(self.advapi.ConvertStringSecurityDescriptorToSecurityDescriptorW(
                    self._LIFECYCLE_SDDL, 1, C.byref(security), None), 'lifecycle_security_descriptor')
                attrs = SecurityAttributes(C.sizeof(SecurityAttributes), security, False)
                if not self.kernel.CreateDirectoryW(str(path), C.byref(attrs)) and C.get_last_error() != 183:
                    raise WindowsDriverError('CreateDirectoryW(lifecycle)', C.get_last_error())
            return self._assert_lifecycle_acl(path, directory=True)
        finally:
            if value:
                self.ole.CoTaskMemFree(value)
            if security:
                self.kernel.LocalFree(security)

    def read_lifecycle_record(self, name):
        if name not in ('ownership.json', 'lifecycle-transaction.json'):
            raise ValueError('Unknown fixed lifecycle record')
        path = self.lifecycle_data_directory() / name
        if not path.exists():
            return None
        self._assert_lifecycle_acl(path, directory=False)
        if path.stat().st_size > 262144:
            raise ValueError('Lifecycle record too large')
        return path.read_bytes()

    def _package_backup_directory(self, transaction_id, descriptor, *, create):
        from .voxmod_driver_install import _pinned_candidates
        if (not isinstance(transaction_id, str) or not re.fullmatch('[a-f0-9]{32}', transaction_id)
                or descriptor not in _pinned_candidates()[1:]):
            raise ValueError('Exact transaction and publisher-pinned previous package required')
        if create and not self.is_admin():
            raise WindowsDriverError('lifecycle_administrator_required', 5)
        current = self.lifecycle_data_directory()
        for name in ('package-backups', transaction_id, descriptor.package_sha256):
            current = current / name
            if create:
                self._create_package_backup_directory(current)
            self._assert_lifecycle_acl(current, directory=True)
        return current

    def _create_package_backup_directory(self, path):
        """Create only below an already verified protected product directory."""
        self._assert_lifecycle_acl(Path(path).parent, directory=True)
        security = PTR()
        try:
            _check(self.advapi.ConvertStringSecurityDescriptorToSecurityDescriptorW(
                self._LIFECYCLE_SDDL, 1, C.byref(security), None), 'package_backup_security')
            attrs = SecurityAttributes(C.sizeof(SecurityAttributes), security, False)
            if not self.kernel.CreateDirectoryW(str(path), C.byref(attrs)) and C.get_last_error() != 183:
                raise WindowsDriverError('CreateDirectoryW(package_backup)', C.get_last_error())
        finally:
            if security:
                self.kernel.LocalFree(security)
        self._assert_lifecycle_acl(path, directory=True)

    def _write_package_backup_file(self, target, raw):
        """Write an immutable backup member with the existing protected ACL."""
        self._assert_lifecycle_acl(target.parent, directory=True)
        pending = target.parent / (target.name + '.' + uuid.uuid4().hex + '.pending')
        security, handle = PTR(), INVALID_HANDLE
        try:
            _check(self.advapi.ConvertStringSecurityDescriptorToSecurityDescriptorW(
                self._LIFECYCLE_SDDL.replace(';OICI;', ';;'), 1, C.byref(security), None),
                'package_backup_file_security')
            attrs = SecurityAttributes(C.sizeof(SecurityAttributes), security, False)
            handle = self.kernel.CreateFileW(str(pending), 0x40000000, 0, C.byref(attrs), 1, 0x80, None)
            if handle == INVALID_HANDLE:
                raise WindowsDriverError('CreateFileW(package_backup)', C.get_last_error())
            buffer, written = C.create_string_buffer(raw), DWORD()
            _check(self.kernel.WriteFile(handle, buffer, len(raw), C.byref(written), None), 'WriteFile(package_backup)')
            if written.value != len(raw):
                raise WindowsDriverError('WriteFile(package_backup_short)', 29)
            _check(self.kernel.FlushFileBuffers(handle), 'FlushFileBuffers(package_backup)')
            self.kernel.CloseHandle(handle)
            handle = INVALID_HANDLE
            self._assert_lifecycle_acl(pending, directory=False)
            # MOVEFILE_WRITE_THROUGH only; never replace an existing backup.
            _check(self.kernel.MoveFileExW(str(pending), str(target), 8), 'MoveFileExW(package_backup)')
            self._assert_lifecycle_acl(target, directory=False)
        finally:
            if handle != INVALID_HANDLE:
                self.kernel.CloseHandle(handle)
            if security:
                self.kernel.LocalFree(security)
            pending.unlink(missing_ok=True)

    def protected_package_backup(self, transaction_id, descriptor):
        """Resolve a fixed backup using protected state and pinned bytes only."""
        from .voxmod_driver_install import verify_package_bytes
        root = self._package_backup_directory(transaction_id, descriptor, create=False)
        for item in descriptor.files:
            self._assert_lifecycle_acl(root / item.name, directory=False)
        verify_package_bytes(root, descriptor=descriptor)
        return root

    def protect_package_backup(self, transaction_id, published_inf, descriptor):
        """Persist the exact unreferenced old triad before standard removal."""
        import hashlib
        from .voxmod_driver_install import verify_package_bytes
        if not self.is_admin():
            raise WindowsDriverError('lifecycle_administrator_required', 5)
        # Validate the allowlist before consulting any caller-selected OEM.
        if (not isinstance(transaction_id, str) or not re.fullmatch('[a-f0-9]{32}', transaction_id)):
            raise ValueError('Exact migration transaction required')
        from .voxmod_driver_install import _pinned_candidates
        if descriptor not in _pinned_candidates()[1:]:
            raise ValueError('Publisher-pinned previous package required')
        source = self.published_package_root(published_inf)
        if source is None:
            raise ValueError('Previous published package disappeared before backup')
        verify_package_bytes(source, exact_file_set=False, descriptor=descriptor)
        root = self._package_backup_directory(transaction_id, descriptor, create=True)
        for item in descriptor.files:
            with (source / item.name).open('rb') as stream:
                raw = stream.read(item.size + 1)
            if len(raw) != item.size or hashlib.sha256(raw).hexdigest() != item.sha256:
                raise ValueError('Previous driver package changed during backup')
            target = root / item.name
            if os.path.lexists(target):
                self._assert_lifecycle_acl(target, directory=False)
                if target.stat().st_size != item.size or target.read_bytes() != raw:
                    raise ValueError('Existing immutable package backup differs')
            else:
                self._write_package_backup_file(target, raw)
        if self.published_package_root(published_inf) != source:
            raise ValueError('Previous published package changed after backup')
        verify_package_bytes(source, exact_file_set=False, descriptor=descriptor)
        return self.protected_package_backup(transaction_id, descriptor)

    def write_lifecycle_record(self, name, raw):
        if name not in ('ownership.json', 'lifecycle-transaction.json') or not isinstance(raw, bytes) or len(raw) > 262144:
            raise ValueError('Invalid fixed lifecycle record')
        if not self.is_admin():
            raise WindowsDriverError('lifecycle_administrator_required', 5)
        directory = self.lifecycle_data_directory()
        target, pending = directory / name, directory / (name + '.' + uuid.uuid4().hex + '.pending')
        if target.exists():
            self._assert_lifecycle_acl(target, directory=False)
        security, handle = PTR(), INVALID_HANDLE
        try:
            _check(self.advapi.ConvertStringSecurityDescriptorToSecurityDescriptorW(
                self._LIFECYCLE_SDDL.replace(';OICI;', ';;'), 1, C.byref(security), None), 'lifecycle_file_security')
            attrs = SecurityAttributes(C.sizeof(SecurityAttributes), security, False)
            handle = self.kernel.CreateFileW(str(pending), 0x40000000, 0, C.byref(attrs), 1, 0x80, None)
            if handle == INVALID_HANDLE:
                raise WindowsDriverError('CreateFileW(lifecycle)', C.get_last_error())
            buffer, written = C.create_string_buffer(raw), DWORD()
            _check(self.kernel.WriteFile(handle, buffer, len(raw), C.byref(written), None), 'WriteFile(lifecycle)')
            if written.value != len(raw):
                raise WindowsDriverError('WriteFile(lifecycle_short)', 29)
            _check(self.kernel.FlushFileBuffers(handle), 'FlushFileBuffers(lifecycle)')
            self.kernel.CloseHandle(handle)
            handle = INVALID_HANDLE
            self._assert_lifecycle_acl(pending, directory=False)
            _check(self.kernel.MoveFileExW(str(pending), str(target), 1 | 8), 'MoveFileExW(lifecycle)')
            if self.read_lifecycle_record(name) != raw:
                raise ValueError('Lifecycle record readback differs')
        finally:
            if handle != INVALID_HANDLE:
                self.kernel.CloseHandle(handle)
            if security:
                self.kernel.LocalFree(security)
            pending.unlink(missing_ok=True)

    def _exact_bound_row(self, instance, expected_row, *, allow_unbound=False):
        rows = self.enumerate_devices()
        if len(rows) != 1 or rows[0] != expected_row or rows[0].get('instance_id', '').casefold() != instance.casefold():
            raise ValueError('Exact product instance changed before mutation')
        row = rows[0]
        service_matches = str(row.get('service') or '').casefold() == self.descriptor.service.casefold()
        unbound = (allow_unbound and row.get('service') in (None, '')
                   and row.get('driver_version') in (None, '') and row.get('driver_inf') in (None, ''))
        if (self.descriptor.hardware_id.casefold() not in {str(x).casefold() for x in row.get('hardware_ids', [])}
                or not (service_matches or unbound)
                or str(row.get('class_guid', '')).casefold() != self.descriptor.class_guid.casefold()):
            raise ValueError('Product instance hardware/class/service differs')
        return row

    def remove_owned_device(self, instance, expected_row):
        self._exact_bound_row(instance, expected_row)
        handle = self.setup.SetupDiCreateDeviceInfoList(None, None)
        if handle == INVALID_HANDLE:
            raise WindowsDriverError('SetupDiCreateDeviceInfoList(uninstall)', C.get_last_error())
        try:
            info = DeviceInfo(cbSize=C.sizeof(DeviceInfo))
            _check(self.setup.SetupDiOpenDeviceInfoW(handle, instance, None, 0, C.byref(info)), 'SetupDiOpenDeviceInfoW(uninstall)')
            if (self._instance(handle, info).casefold() != instance.casefold()
                    or bytes(info.ClassGuid.data) != bytes(self.class_guid.data)
                    or self.descriptor.hardware_id.casefold() not in
                        {v.casefold() for v in self._property(handle, info, 1, True)}
                    or str(self._property(handle, info, 4) or '').casefold() != self.descriptor.service.casefold()):
                raise ValueError('Opened removal handle has a different product identity')
            self._exact_bound_row(instance, expected_row)
            params = RemoveParams(8, 5, 1, 0)
            _check(self.setup.SetupDiSetClassInstallParamsW(handle, C.byref(info), C.byref(params), C.sizeof(params)), 'DIF_REMOVE(owned_params)')
            _check(self.setup.SetupDiCallClassInstaller(5, handle, C.byref(info)), 'DIF_REMOVE(owned)')
            install = DeviceInstallParams(cbSize=C.sizeof(DeviceInstallParams))
            _check(self.setup.SetupDiGetDeviceInstallParamsW(handle, C.byref(info), C.byref(install)), 'uninstall_reboot_flags')
            reboot = bool(install.Flags & (0x80 | 0x100))
            return dict(returncode=3010 if reboot else 0, reboot_required=reboot)
        finally:
            self.setup.SetupDiDestroyDeviceInfoList(handle)

    def bind_package_to_instance(self, root, instance, expected_row, *, target_descriptor=None):
        # SetupDi compatible list is scoped to this HDEVINFO element and one
        # already-verified INF. Never /install all devices sharing a HWID.
        target = require_wire_descriptor(target_descriptor or self.descriptor)
        if any(getattr(target, k) != getattr(self.descriptor, k) for k in
               ('hardware_id', 'service', 'class_guid', 'interface_guid', 'descriptor_id')):
            raise ValueError('Upgrade changes product identity')
        self._exact_bound_row(instance, expected_row, allow_unbound=True)
        inf = str(Path(root) / 'VoxModAudio.inf')
        if not Path(root).is_absolute() or len(inf) >= 260:
            raise ValueError('Verified single INF path exceeds Windows setup bounds')
        handle = self.setup.SetupDiCreateDeviceInfoList(None, None)
        if handle == INVALID_HANDLE:
            raise WindowsDriverError('SetupDiCreateDeviceInfoList(upgrade)', C.get_last_error())
        info, built = DeviceInfo(cbSize=C.sizeof(DeviceInfo)), False
        try:
            _check(self.setup.SetupDiOpenDeviceInfoW(handle, instance, None, 0, C.byref(info)), 'SetupDiOpenDeviceInfoW(upgrade)')
            install = DeviceInstallParams(cbSize=C.sizeof(DeviceInstallParams))
            _check(self.setup.SetupDiGetDeviceInstallParamsW(handle, C.byref(info), C.byref(install)), 'upgrade_install_params')
            install.Flags |= 0x10000  # DI_ENUMSINGLEINF; SDK SetupAPI.h.
            install.FlagsEx |= 0x800  # DI_FLAGSEX_ALLOWEXCLUDEDDRVS.
            install.DriverPath = inf
            _check(self.setup.SetupDiSetDeviceInstallParamsW(handle, C.byref(info), C.byref(install)), 'upgrade_set_single_inf')
            _check(self.setup.SetupDiBuildDriverInfoList(handle, C.byref(info), 2), 'upgrade_build_compatible_list')
            built, selected = True, []
            wanted = 0
            for component in target.driver_version.split('.'):
                wanted = (wanted << 16) | int(component)
            for index in range(256):
                item = DriverInfo(cbSize=C.sizeof(DriverInfo))
                if not self.setup.SetupDiEnumDriverInfoW(handle, C.byref(info), 2, index, C.byref(item)):
                    if C.get_last_error() == 259:
                        break
                    raise WindowsDriverError('upgrade_enum_driver', C.get_last_error())
                if item.DriverVersion == wanted:
                    selected.append(item)
            else:
                raise ValueError('Compatible single INF driver list exceeds limit')
            if len(selected) != 1:
                raise ValueError('Single INF does not uniquely match the pinned target version')
            self._exact_bound_row(instance, expected_row, allow_unbound=True)
            service = self._property(handle, info, 4)
            if (self._instance(handle, info).casefold() != instance.casefold()
                    or bytes(info.ClassGuid.data) != bytes(self.class_guid.data)
                    or self.descriptor.hardware_id.casefold() not in
                        {v.casefold() for v in self._property(handle, info, 1, True)}
                    or service not in (None, '') and str(service).casefold() != self.descriptor.service.casefold()):
                raise ValueError('Opened installation handle has a different product identity')
            reboot = BOOL()
            _check(self.newdev.DiInstallDevice(None, handle, C.byref(info), C.byref(selected[0]), 0, C.byref(reboot)),
                   'DiInstallDevice(exact_instance)')
            return dict(returncode=3010 if reboot.value else 0, reboot_required=bool(reboot.value))
        finally:
            if built:
                self.setup.SetupDiDestroyDriverInfoList(handle, C.byref(info), 2)
            self.setup.SetupDiDestroyDeviceInfoList(handle)

    def published_inf_consumers(self, published_inf):
        if not re.fullmatch(r'oem[0-9]+\.inf', str(published_inf), re.I):
            raise ValueError('Expected a published OEM INF basename')
        handle = self.setup.SetupDiGetClassDevsW(None, None, None, 4)
        if handle == INVALID_HANDLE:
            raise WindowsDriverError('SetupDiGetClassDevsW(consumers)', C.get_last_error())
        consumers = []
        try:
            for index in range(16384):
                info = DeviceInfo(cbSize=C.sizeof(DeviceInfo))
                if not self.setup.SetupDiEnumDeviceInfo(handle, index, C.byref(info)):
                    if C.get_last_error() == 259:
                        return consumers
                    raise WindowsDriverError('SetupDiEnumDeviceInfo(consumers)', C.get_last_error())
                key = self.setup.SetupDiOpenDevRegKey(handle, C.byref(info), 1, 0, 2, 0x20019)
                if not key or key == INVALID_HANDLE:
                    error = C.get_last_error() & 0xffffffff
                    # Devices without an installed driver have no software
                    # key. Access failures must never masquerade as no users.
                    if error in (2, 0xE0000204):  # FILE_NOT_FOUND / ERROR_KEY_DOES_NOT_EXIST
                        continue
                    raise WindowsDriverError('SetupDiOpenDevRegKey(consumers)', error)
                import winreg
                try:
                    try:
                        inf = winreg.QueryValueEx(key, 'InfPath')[0]
                    except FileNotFoundError:
                        continue
                    if isinstance(inf, str) and inf.casefold() == published_inf.casefold():
                        consumers.append(self._instance(handle, info))
                finally:
                    winreg.CloseKey(key)
            raise ValueError('Package consumer enumeration exceeds limit')
        finally:
            self.setup.SetupDiDestroyDeviceInfoList(handle)

    def delete_unreferenced_package(self, published_inf):
        if self.published_inf_consumers(published_inf):
            raise ValueError('Package remains referenced; no forced deletion')
        # A removed devnode does not prove its kernel service has stopped.
        # Repeat the high-level read-only guard immediately before the API;
        # a racing service transition must never be overridden with force.
        from .voxmod_driver_install import _cache_service_check
        _cache_service_check(self, self.driver_store_root(published_inf))
        # No SUOI_FORCEDELETE: a racing Windows binding must fail safely.
        _check(self.setup.SetupUninstallOEMInfW(published_inf, 0, None), 'SetupUninstallOEMInfW(no_force)')
        return dict(returncode=0, package_deleted=True)

    def stage_package(self, root, *, bind=False):
        if bind:
            raise ValueError('Use the exact-instance single-INF binder')
        from .voxmod_driver_install import _ordinary
        root = _ordinary(root)
        source = str(root / 'VoxModAudio.inf')
        if len(source) >= 260:
            raise ValueError('Fixed source INF path exceeds Windows setup bounds')
        key = os.path.normcase(str(root))
        staged = getattr(self, '_staged_packages', {})
        staged.pop(key, None)
        self._staged_packages = staged
        destination, required = C.create_unicode_buffer(32768), DWORD()
        # SP_COPY_NOOVERWRITE protects any existing published package. A native
        # ERROR_FILE_EXISTS still supplies the exact OEM INF; hash it upstream.
        result = self.setup.SetupCopyOEMInfW(source, str(root), 1, SP_COPY_NOOVERWRITE,
            destination, len(destination), C.byref(required), None)
        error = C.get_last_error() if not result else 0
        # SetupCopyOEMInf documents ERROR_FILE_EXISTS (80), not
        # ERROR_ALREADY_EXISTS (183), for this flag. It returns the existing
        # OEM INF even though BOOL is false. The caller must still verify the
        # actual retained DriverStore package before creating/binding a node.
        if not result and error != ERROR_FILE_EXISTS:
            raise WindowsDriverError('SetupCopyOEMInfW(fixed_no_overwrite)', error)
        target = Path(destination.value).absolute()
        expected_parent = (self.windows_directory() / 'INF').absolute()
        if (os.path.normcase(str(target.parent)) != os.path.normcase(str(expected_parent))
                or not re.fullmatch(r'oem[0-9]+\.inf', target.name, re.I)):
            raise ValueError('Windows staging did not return a fixed published OEM INF')
        staged[key] = target.name
        return dict(returncode=0, published_inf=target.name, already_staged=not bool(result))

    def enable_instance(self, instance):
        rows = self.enumerate_devices()
        if (len(rows) != 1 or rows[0]['instance_id'].casefold() != instance.casefold()
                or rows[0]['class_guid'].casefold() != self.descriptor.class_guid.casefold()
                or str(rows[0].get('service') or '').casefold() != self.descriptor.service.casefold()
                or rows[0].get('driver_version') != self.descriptor.driver_version
                or rows[0].get('present') is not True
                or rows[0].get('problem_code') != 22):
            raise ValueError('Enable identity or disabled state changed')
        return self._pnputil(['/enable-device', instance])

    def disable_instance(self, instance):
        rows = self.enumerate_devices()
        if (len(rows) != 1 or rows[0]['instance_id'].casefold() != instance.casefold()
                or rows[0]['class_guid'].casefold() != self.descriptor.class_guid.casefold()
                or str(rows[0].get('service') or '').casefold() != self.descriptor.service.casefold()
                or rows[0].get('driver_version') != self.descriptor.driver_version
                or rows[0].get('present') is not True):
            raise ValueError('Rollback disable identity changed')
        return self._pnputil(['/disable-device', instance])

    def _pnputil(self, arguments):
        result = subprocess.run([str(self.system_directory() / 'pnputil.exe'), *arguments], shell=False,
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            timeout=180, creationflags=0x08000000)
        return dict(returncode=result.returncode, output=result.stdout.decode('mbcs', errors='replace')[-4096:])

    def elevate(self, executable, arguments):
        initialized = self.ole.CoInitializeEx(None, 2)
        info = ShellExecuteInfo(cbSize=C.sizeof(ShellExecuteInfo), mask=0x40 | 0x400, verb='runas',
            file=str(executable), parameters=subprocess.list2cmdline(arguments), directory=str(Path(executable).parent), show=0)
        try:
            _check(self.shell.ShellExecuteExW(C.byref(info)), 'ShellExecuteExW(runas)')
            if not info.process:
                raise WindowsDriverError('elevated_process_handle', 6)
            try:
                if self.kernel.WaitForSingleObject(info.process, 600000) != 0:
                    raise WindowsDriverError('elevated_helper_pending', 1460)
                code = DWORD()
                _check(self.kernel.GetExitCodeProcess(info.process, C.byref(code)), 'GetExitCodeProcess')
                return code.value
            finally:
                self.kernel.CloseHandle(info.process)
        finally:
            if initialized in (0, 1):
                self.ole.CoUninitialize()
