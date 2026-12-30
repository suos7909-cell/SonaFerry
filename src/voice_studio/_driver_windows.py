"""Fixed-purpose Windows primitives for the independent audio driver.

No API is called at import time. Mutation is reachable only from the explicit
administrator installation transaction in driver_install, never enumeration.
"""
from contextlib import contextmanager
import ctypes as C
from pathlib import Path
import re
import stat
import subprocess
import sys
import uuid

from .driver_descriptors import DUBBING_AI_AUDIO as DESCRIPTOR

DWORD = C.c_uint32
BOOL = C.c_int32
PTR = C.c_void_p
PWSTR = C.c_wchar_p
INVALID_HANDLE = C.c_void_p(-1).value


class WindowsDriverError(OSError):
    def __init__(self, operation, code, message=None):
        self.operation = operation
        super().__init__(int(code), message or f'{operation} failed ({int(code)})')
        # OSError.__init__ resets winerror on Windows; retain the actual native
        # code afterwards so UAC cancellation (1223) is classified correctly.
        self.winerror = int(code)


class GUID(C.Structure):
    _fields_ = [('data', C.c_ubyte * 16)]

    @classmethod
    def from_text(cls, text):
        value = cls()
        C.memmove(C.byref(value), uuid.UUID(text).bytes_le, 16)
        return value


class DeviceInfo(C.Structure):
    _fields_ = [('cbSize', DWORD), ('ClassGuid', GUID), ('DevInst', DWORD), ('Reserved', C.c_size_t)]


class CatalogInfo(C.Structure):
    _fields_ = [('cbStruct', DWORD), ('dwCatalogVersion', DWORD), ('catalog', PWSTR),
                ('tag', PWSTR), ('member', PWSTR), ('handle', PTR), ('hash', PTR),
                ('hashSize', DWORD), ('context', PTR), ('admin', PTR)]


class TrustData(C.Structure):
    _fields_ = [('cbStruct', DWORD), ('callback', PTR), ('sip', PTR), ('ui', DWORD),
                ('revocation', DWORD), ('choice', DWORD), ('info', PTR),
                ('stateAction', DWORD), ('state', PTR), ('url', PWSTR), ('flags', DWORD),
                ('uiContext', DWORD), ('signatureSettings', PTR)]


class SecurityAttributes(C.Structure):
    _fields_ = [('size', DWORD), ('descriptor', PTR), ('inherit', BOOL)]


class ShellExecuteInfo(C.Structure):
    _fields_ = [('cbSize', DWORD), ('mask', DWORD), ('hwnd', PTR), ('verb', PWSTR),
                ('file', PWSTR), ('parameters', PWSTR), ('directory', PWSTR), ('show', C.c_int),
                ('instance', PTR), ('idlist', PTR), ('className', PWSTR), ('classKey', PTR),
                ('hotKey', DWORD), ('icon', PTR), ('process', PTR)]


def _bind(dll, name, args, result):
    function = getattr(dll, name)
    function.argtypes = args
    function.restype = result
    return function


def _check(value, operation):
    if not value:
        raise WindowsDriverError(operation, C.get_last_error())
    return value


def _registry_driver_values(key):
    """Own/close the raw HKEY returned by SetupDiOpenDevRegKey exactly once."""
    import winreg
    values = {}
    try:
        for field, name in [('driver_version', 'DriverVersion'), ('driver_inf', 'InfPath')]:
            try:
                values[field] = winreg.QueryValueEx(key, name)[0]
            except FileNotFoundError:
                values[field] = None
        return values
    finally:
        winreg.CloseKey(key)


class WindowsDriverBackend:
    def __init__(self):
        if sys.platform != 'win32' or C.sizeof(PTR) != 8:
            raise OSError('A native 64-bit Windows process is required')
        # System32-only resolution: never load a DLL from the current directory.
        load = lambda name: C.WinDLL(name, use_last_error=True, winmode=0x800)
        self.kernel = load('kernel32.dll')
        self.setup = load('setupapi.dll')
        self.cfg = load('cfgmgr32.dll')
        self.shell = load('shell32.dll')
        self.trust = load('wintrust.dll')
        self.advapi = load('advapi32.dll')
        self.ole = load('ole32.dll')
        self.class_guid = GUID.from_text(DESCRIPTOR.class_guid)
        self._prototype()

    def _prototype(self):
        devptr = C.POINTER(DeviceInfo)
        _bind(self.setup, 'SetupDiGetClassDevsW', [PTR, PWSTR, PTR, DWORD], PTR)
        _bind(self.setup, 'SetupDiEnumDeviceInfo', [PTR, DWORD, devptr], BOOL)
        _bind(self.setup, 'SetupDiGetDeviceRegistryPropertyW', [PTR, devptr, DWORD, PTR, PTR, DWORD, PTR], BOOL)
        _bind(self.setup, 'SetupDiGetDeviceInstanceIdW', [PTR, devptr, PWSTR, DWORD, PTR], BOOL)
        _bind(self.setup, 'SetupDiOpenDevRegKey', [PTR, devptr, DWORD, DWORD, DWORD, DWORD], PTR)
        _bind(self.setup, 'SetupDiDestroyDeviceInfoList', [PTR], BOOL)
        _bind(self.setup, 'SetupDiCreateDeviceInfoList', [PTR, PTR], PTR)
        _bind(self.setup, 'SetupDiCreateDeviceInfoW', [PTR, PWSTR, PTR, PWSTR, PTR, DWORD, devptr], BOOL)
        _bind(self.setup, 'SetupDiSetDeviceRegistryPropertyW', [PTR, devptr, DWORD, PTR, DWORD], BOOL)
        _bind(self.setup, 'SetupDiCallClassInstaller', [DWORD, PTR, devptr], BOOL)
        _bind(self.setup, 'SetupGetInfDriverStoreLocationW', [PWSTR, PTR, PWSTR, PWSTR, DWORD, PTR], BOOL)
        _bind(self.setup, 'SetupCopyOEMInfW', [PWSTR, PWSTR, DWORD, DWORD, PWSTR, DWORD, PTR, PTR], BOOL)
        _bind(self.cfg, 'CM_Get_DevNode_Status', [PTR, PTR, DWORD, DWORD], DWORD)
        _bind(self.kernel, 'GetSystemDirectoryW', [PWSTR, DWORD], DWORD)
        _bind(self.kernel, 'GetSystemWindowsDirectoryW', [PWSTR, DWORD], DWORD)
        _bind(self.kernel, 'CloseHandle', [PTR], BOOL)
        _bind(self.kernel, 'CreateDirectoryW', [PWSTR, C.POINTER(SecurityAttributes)], BOOL)
        _bind(self.kernel, 'LocalFree', [PTR], PTR)
        _bind(self.kernel, 'CreateMutexW', [PTR, BOOL, PWSTR], PTR)
        _bind(self.kernel, 'WaitForSingleObject', [PTR, DWORD], DWORD)
        _bind(self.kernel, 'ReleaseMutex', [PTR], BOOL)
        _bind(self.kernel, 'GetExitCodeProcess', [PTR, PTR], BOOL)
        _bind(self.shell, 'IsUserAnAdmin', [], BOOL)
        _bind(self.shell, 'ShellExecuteExW', [C.POINTER(ShellExecuteInfo)], BOOL)
        _bind(self.ole, 'CoInitializeEx', [PTR, DWORD], C.c_int32)
        _bind(self.ole, 'CoUninitialize', [], None)
        _bind(self.advapi, 'ConvertStringSecurityDescriptorToSecurityDescriptorW', [PWSTR, DWORD, PTR, PTR], BOOL)
        _bind(self.trust, 'CryptCATAdminAcquireContext2', [PTR, PTR, PWSTR, PTR, DWORD], BOOL)
        _bind(self.trust, 'CryptCATAdminCalcHashFromFileHandle2', [PTR, PTR, PTR, PTR, DWORD], BOOL)
        _bind(self.trust, 'CryptCATAdminReleaseContext', [PTR, DWORD], BOOL)
        _bind(self.trust, 'WinVerifyTrust', [PTR, PTR, C.POINTER(TrustData)], C.c_int32)

    def is_admin(self):
        return bool(self.shell.IsUserAnAdmin())

    def _directory(self, name):
        buffer = C.create_unicode_buffer(32768)
        count = _check(getattr(self.kernel, name)(buffer, len(buffer)), name)
        if count >= len(buffer):
            raise WindowsDriverError(name, 122)
        return Path(buffer.value)

    def system_directory(self):
        return self._directory('GetSystemDirectoryW')

    def windows_directory(self):
        return self._directory('GetSystemWindowsDirectoryW')

    def _property(self, handle, info, prop, multi=False):
        buffer = C.create_string_buffer(16384)
        needed = DWORD()
        if not self.setup.SetupDiGetDeviceRegistryPropertyW(handle, C.byref(info), prop, None,
                                                           buffer, len(buffer), C.byref(needed)):
            code = C.get_last_error()
            if code in (2, 13):
                return [] if multi else None
            raise WindowsDriverError('SetupDiGetDeviceRegistryPropertyW', code)
        text = buffer.raw[:needed.value].decode('utf-16-le').rstrip('\0')
        return text.split('\0') if multi and text else ([] if multi else text)

    def _instance_id(self, handle, info):
        buffer = C.create_unicode_buffer(4096)
        _check(self.setup.SetupDiGetDeviceInstanceIdW(handle, C.byref(info), buffer, len(buffer), None),
               'SetupDiGetDeviceInstanceIdW')
        return buffer.value

    def _enumerate(self, present_only):
        handle = self.setup.SetupDiGetClassDevsW(C.byref(self.class_guid), None, None, 2 if present_only else 0)
        if handle == INVALID_HANDLE:
            raise WindowsDriverError('SetupDiGetClassDevsW', C.get_last_error())
        rows = []
        try:
            for index in range(4096):
                info = DeviceInfo(cbSize=C.sizeof(DeviceInfo))
                if not self.setup.SetupDiEnumDeviceInfo(handle, index, C.byref(info)):
                    if C.get_last_error() == 259:
                        return rows
                    raise WindowsDriverError('SetupDiEnumDeviceInfo', C.get_last_error())
                hardware = self._property(handle, info, 1, multi=True)
                if DESCRIPTOR.hardware_id.casefold() not in [value.casefold() for value in hardware]:
                    continue
                instance = self._instance_id(handle, info)
                # Original devcon installs may be ROOT\MEDIA\xxxx. Identity is
                # the complete HWID, never a guessed instance-name prefix.
                if not instance.upper().startswith('ROOT\\'):
                    continue
                row = dict(instance_id=instance, hardware_ids=hardware, class_guid=DESCRIPTOR.class_guid,
                           service=self._property(handle, info, 4), present=bool(present_only))
                status, problem = DWORD(), DWORD()
                cr = self.cfg.CM_Get_DevNode_Status(C.byref(status), C.byref(problem), info.DevInst, 0)
                row.update(devnode_status=status.value if cr == 0 else None,
                           problem_code=problem.value if cr == 0 else None,
                           started=bool(status.value & 8) if cr == 0 else False,
                           config_manager_result=cr)
                key = self.setup.SetupDiOpenDevRegKey(handle, C.byref(info), 1, 0, 2, 0x20019)
                if key and key != INVALID_HANDLE:
                    row.update(_registry_driver_values(key))
                rows.append(row)
            raise WindowsDriverError('device_enumeration_limit', 122)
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
            raise ValueError('Only a published OEM INF basename is accepted')
        source = self.windows_directory() / 'INF' / published_inf
        buffer = C.create_unicode_buffer(32768)
        _check(self.setup.SetupGetInfDriverStoreLocationW(str(source), None, None, buffer, len(buffer), None),
               'SetupGetInfDriverStoreLocationW')
        target = Path(buffer.value).resolve(strict=True)
        store = (self.system_directory() / 'DriverStore' / 'FileRepository').resolve(strict=True)
        if not target.is_relative_to(store) or target.name.casefold() != 'dubbingaiaudio.inf':
            raise ValueError('Published INF resolved outside the fixed driver package')
        return target.parent

    def staged_package_root(self, inf_path):
        """Resolve Windows' actual cached package after the fixed INF stage.

        NOOVERWRITE is an idempotent standard stage, not an overwrite/removal.
        ERROR_FILE_EXISTS returns the matched OEM INF; it is not proof of valid
        contents. The caller verifies that actual store triad and CAT before
        any device creation/bind. No localized PnPUtil output is parsed.
        """
        if not self.is_admin():
            raise WindowsDriverError('SetupCopyOEMInfW(fixed_no_overwrite)', 5)
        source = Path(inf_path).absolute()
        if (source.name.casefold() != 'dubbingaiaudio.inf' or '..' in source.parts
                or len(str(source)) >= 260):
            raise ValueError('Only the fixed staged INF is accepted')
        def ordinary(path):
            for item in (path, *path.parents):
                info = item.lstat()
                if stat.S_ISLNK(info.st_mode) or getattr(info, 'st_file_attributes', 0) & 0x400:
                    raise ValueError('Linked driver-store query path')
            if not stat.S_ISREG(path.stat().st_mode):
                raise ValueError('Ordinary driver INF required')
        ordinary(source)
        buffer = C.create_unicode_buffer(32768)
        needed = DWORD()
        copied = self.setup.SetupCopyOEMInfW(str(source), str(source.parent), 1, 8,
                                           buffer, len(buffer), C.byref(needed), None)
        if not copied:
            code = C.get_last_error()
            if code != 80:  # ERROR_FILE_EXISTS is defined to fill the output.
                raise WindowsDriverError('SetupCopyOEMInfW(fixed_no_overwrite)', code)
        published = Path(buffer.value)
        if (not buffer.value or needed.value > len(buffer) or not published.is_absolute()
                or '..' in published.parts or not re.fullmatch(r'oem[0-9]+\.inf', published.name, re.I)
                or published.parent != self.windows_directory() / 'INF'):
            raise ValueError('Windows did not return a fixed system OEM INF')
        ordinary(published)
        target = self.driver_store_root(published.name) / 'DubbingAIAudio.inf'
        ordinary(target)
        store = (self.system_directory() / 'DriverStore' / 'FileRepository').resolve(strict=True)
        target = target.resolve(strict=True)
        if not target.is_relative_to(store) or target.name.casefold() != 'dubbingaiaudio.inf':
            raise ValueError('Staged INF resolved outside the fixed driver package')
        return target.parent

    def catalog_members(self, package_root):
        import msvcrt
        admin = PTR()
        driver_action = GUID.from_text('{f750e6c3-38ee-11d1-85e5-00c04fc295ee}')
        action = GUID.from_text('{00aac56b-cd44-11d0-8cc2-00c04fc295ee}')
        algorithm = DESCRIPTOR.catalog_member_hash_algorithm
        _check(self.trust.CryptCATAdminAcquireContext2(C.byref(admin), C.byref(driver_action), algorithm, None, 0),
               'CryptCATAdminAcquireContext2')
        rows = []
        try:
            for name in ('DubbingAIAudio.inf', 'DubbingAIAudio.sys'):
                member = Path(package_root) / name
                with member.open('rb') as stream:
                    handle = PTR(msvcrt.get_osfhandle(stream.fileno()))
                    size = DWORD()
                    _check(self.trust.CryptCATAdminCalcHashFromFileHandle2(admin, handle, C.byref(size), None, 0),
                           'CryptCATAdminCalcHashFromFileHandle2(size)')
                    if not 1 <= size.value <= 128:
                        raise ValueError('Invalid catalog member digest size')
                    digest = (C.c_ubyte * size.value)()
                    _check(self.trust.CryptCATAdminCalcHashFromFileHandle2(admin, handle, C.byref(size), digest, 0),
                           'CryptCATAdminCalcHashFromFileHandle2')
                    tag = bytes(digest).hex().upper()
                    catalog = CatalogInfo(cbStruct=C.sizeof(CatalogInfo),
                                          catalog=str(Path(package_root) / 'dubbingaiaudio.cat'), tag=tag,
                                          member=str(member), handle=handle, hash=C.cast(digest, PTR),
                                          hashSize=size.value, admin=admin)
                    # Full Authenticode catalog/member policy, never HASH_ONLY.
                    # Cached retrieval keeps worker checks offline. This does
                    # not promise fresh online revocation or HVCI compatibility.
                    data = TrustData(cbStruct=C.sizeof(TrustData), ui=2, choice=2,
                                     info=C.cast(C.pointer(catalog), PTR), stateAction=1,
                                     flags=0x1000 | 0x2000, uiContext=1)
                    try:
                        result = self.trust.WinVerifyTrust(None, C.byref(action), C.byref(data))
                        if result != 0:
                            raise WindowsDriverError('WinVerifyTrust(catalog member)', result & 0xffffffff)
                    finally:
                        data.stateAction = 2
                        self.trust.WinVerifyTrust(None, C.byref(action), C.byref(data))
                    rows.append(dict(file=name, verified=True, member_digest_algorithm=algorithm))
            return dict(verified=True, policy='Windows Authenticode catalog-member trust',
                        cached_url_retrieval=True, online_revocation_checked=False, members=rows)
        finally:
            self.trust.CryptCATAdminReleaseContext(admin, 0)

    @contextmanager
    def installation_lock(self):
        handle = _check(self.kernel.CreateMutexW(None, False, 'Global\\VoxMod-DubbingAIAudio-v1'), 'CreateMutexW')
        acquired = False
        try:
            result = self.kernel.WaitForSingleObject(handle, 0)
            if result not in (0, 0x80):
                raise WindowsDriverError('driver_install_busy', 170)
            acquired = True
            yield
        finally:
            if acquired:
                self.kernel.ReleaseMutex(handle)
            self.kernel.CloseHandle(handle)

    @contextmanager
    def secure_package_stage(self, source):
        descriptor = PTR()
        _check(self.advapi.ConvertStringSecurityDescriptorToSecurityDescriptorW(
            'D:P(A;;FA;;;SY)(A;;FA;;;BA)', 1, C.byref(descriptor), None), 'ConvertStringSecurityDescriptor')
        attributes = SecurityAttributes(C.sizeof(SecurityAttributes), descriptor, False)
        stage = self.windows_directory() / 'Temp' / ('VoxMod-DriverStage-' + uuid.uuid4().hex)
        created = False
        try:
            _check(self.kernel.CreateDirectoryW(str(stage), C.byref(attributes)), 'CreateDirectoryW(driver stage)')
            created = True
            for item in DESCRIPTOR.files:
                # Bound both the amount read and the complete set copied.
                with (Path(source) / item.name).open('rb') as stream:
                    data = stream.read(item.size + 1)
                if len(data) != item.size:
                    raise ValueError('Driver source changed while preparing protected stage')
                with (stage / item.name).open('xb') as stream:
                    stream.write(data)
            yield stage
        finally:
            self.kernel.LocalFree(descriptor)
            if created:
                # Only fixed files in this newly created admin-only directory.
                for item in DESCRIPTOR.files:
                    (stage / item.name).unlink(missing_ok=True)
                stage.rmdir()

    def create_root_device(self):
        handle = self.setup.SetupDiCreateDeviceInfoList(C.byref(self.class_guid), None)
        if handle == INVALID_HANDLE:
            raise WindowsDriverError('SetupDiCreateDeviceInfoList', C.get_last_error())
        info = DeviceInfo(cbSize=C.sizeof(DeviceInfo))
        try:
            instance = r'ROOT\DUBBINGAIAUDIO\VOXMOD0001'
            _check(self.setup.SetupDiCreateDeviceInfoW(handle, instance, C.byref(self.class_guid), None,
                                                      None, 0, C.byref(info)), 'SetupDiCreateDeviceInfoW')
            hardware = (DESCRIPTOR.hardware_id + '\0\0').encode('utf-16-le')
            buffer = C.create_string_buffer(hardware)
            _check(self.setup.SetupDiSetDeviceRegistryPropertyW(handle, C.byref(info), 1, buffer, len(hardware)),
                   'SetupDiSetDeviceRegistryPropertyW(HARDWAREID)')
            _check(self.setup.SetupDiCallClassInstaller(0x19, handle, C.byref(info)), 'DIF_REGISTERDEVICE')
            return self._instance_id(handle, info)
        finally:
            self.setup.SetupDiDestroyDeviceInfoList(handle)

    def pnputil(self, arguments):
        command = [str(self.system_directory() / 'pnputil.exe'), *arguments]
        result = subprocess.run(command, shell=False, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, timeout=180, creationflags=0x08000000)
        return dict(returncode=result.returncode, output=result.stdout.decode('mbcs', errors='replace')[-4096:])

    def elevate(self, executable, arguments):
        initialized = self.ole.CoInitializeEx(None, 2)
        info = ShellExecuteInfo(cbSize=C.sizeof(ShellExecuteInfo), mask=0x40 | 0x400,
                                verb='runas', file=str(executable),
                                parameters=subprocess.list2cmdline(arguments),
                                directory=str(Path(executable).parent), show=0)
        try:
            _check(self.shell.ShellExecuteExW(C.byref(info)), 'ShellExecuteExW(runas)')
            if not info.process:
                raise WindowsDriverError('ShellExecuteExW(process handle)', 6)
            try:
                if self.kernel.WaitForSingleObject(info.process, 600000) != 0:
                    raise WindowsDriverError('elevated_helper_still_running', 1460)
                code = DWORD()
                _check(self.kernel.GetExitCodeProcess(info.process, C.byref(code)), 'GetExitCodeProcess')
                return code.value
            finally:
                self.kernel.CloseHandle(info.process)
        finally:
            if initialized in (0, 1):
                self.ole.CoUninitialize()
