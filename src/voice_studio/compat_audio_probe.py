"""Read-only IAudioClient activation gated by the fixed compatibility identity.

Reuse the existing, tested COM preflight algorithm, not its native-driver
identity check or backend constructor. No Initialize/Start/GetService call,
stream, driver mutation, or audio setting change is performed.
"""
import ctypes as C
from . import _voxmod_driver_windows as api
from .compat_audio_descriptor import normalize_sink, verify_compat_identity, VerifiedCompatIdentity, DESCRIPTOR


class _CompatAudioProbe:
    def __init__(self, spec, *, ole=None, identity_validator=None):
        self.spec = normalize_sink(spec)
        self.identity_validator = identity_validator or verify_compat_identity
        self.ole = ole if ole is not None else C.WinDLL('ole32.dll', use_last_error=True, winmode=0x800)
        if ole is None:
            for name, (args, result) in {
                'CoInitializeEx': ([api.PTR, api.DWORD], C.c_int32),
                'CoCreateInstance': ([C.POINTER(api.GUID), api.PTR, api.DWORD, C.POINTER(api.GUID), C.POINTER(api.PTR)], C.c_int32),
                'CoTaskMemFree': ([api.PTR], None), 'CoUninitialize': ([], None),
            }.items():
                method = getattr(self.ole, name); method.argtypes = args; method.restype = result

    def _capture_probe_identity(self, endpoint_id):
        if endpoint_id != self.spec['capture_endpoint_id']:
            raise ValueError('只允许检查当前明确选择的兼容虚拟麦')
        proof = self.identity_validator(self.spec)
        if (not isinstance(proof, VerifiedCompatIdentity) or not proof.instance_id
                or proof.descriptor_id != DESCRIPTOR.descriptor_id or proof.package_hash != DESCRIPTOR.package_hash):
            raise ValueError('兼容虚拟麦尚无固定驱动包的身份凭据')
        return proof

    def run(self):
        return api.WindowsDriverBackend.probe_capture_audio_client(self, self.spec['capture_endpoint_id'])


def probe_compat_capture_audio_client(spec):
    return _CompatAudioProbe(spec).run()
