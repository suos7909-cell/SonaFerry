"""Immutable identities for the one supported, byte-for-byte signed driver package.

Names below are INF/service contracts, never audio endpoint display-name heuristics.
This module is standard-library only and performs no Windows calls or I/O.
"""
from dataclasses import dataclass
import hashlib
import json

FEED_DESCRIPTOR_ID = 'dubbingaiaudio-19.15.14.550-v1'
FEED_SINK_KIND = 'dubbingaiaudio-feed-v1'
FEED_DRIVER_VERSION = '19.15.14.550'
FEED_DRIVER_SERVICE = 'DubbingAIAudio'
FEED_DRIVER_HARDWARE_ID = r'Root\DubbingAIAudio'
FEED_DRIVER_CLASS_GUID = '{4d36e96c-e325-11ce-bfc1-08002be10318}'
FEED_DEVICE_PATH = r'\\.\DubbingAIAudioFeed'
FEED_PACKAGE_HASH = '3844464d2afde55e1c8840e08d64a6328cb443e755a2b4258bf926db4dfd4523'
FEED_CATALOG_MEMBER_HASH = 'SHA1'
FEED_CAPTURE_REFERENCE = 'topologycapture-0'
FEED_RENDER_REFERENCE = 'topologyrender-1'


@dataclass(frozen=True)
class DriverFile:
    name: str
    size: int
    sha256: str


@dataclass(frozen=True)
class DriverDescriptor:
    descriptor_id: str
    sink_kind: str
    hardware_id: str
    service: str
    version: str
    class_guid: str
    package_hash: str
    files: tuple[DriverFile, ...]
    # This frozen catalog has SHA1 member *tags*. Every complete package file
    # is independently pinned by SHA256; catalog trust is an additional gate.
    catalog_member_hash_algorithm: str = FEED_CATALOG_MEMBER_HASH
    device_path: str = FEED_DEVICE_PATH
    sample_rate: int = 48000
    channels: int = 2
    sample_bits: int = 16
    block_align: int = 4
    capture_pin: int = 1
    render_pin: int = 0
    capture_reference: str = FEED_CAPTURE_REFERENCE
    render_reference: str = FEED_RENDER_REFERENCE
    capture_references: tuple[str, ...] = (FEED_CAPTURE_REFERENCE, 'WaveCaptureTemplate', 'TopologyCaptureTemplate')
    render_references: tuple[str, ...] = (FEED_RENDER_REFERENCE, 'WaveRenderTemplate2', 'TopologyRenderTemplate2')
    capture_category_guid: str = '{A5B7C1D2-8E63-5F2A-9D1E-6C7A2B91E5F6}'
    render_category_guid: str = '{F1C8A9D6-6E73-5B5F-92D0-3A7E1C8F6B25}'

    def package_manifest(self) -> dict:
        # Retains the selected-triad identity established in the static analysis.
        # This digest describes bytes, separately from Windows catalog trust.
        return {'schema': 'voxmod-analysis-selected-driver-triad-v1',
                'files': [dict(path=f.name, size=f.size, sha256=f.sha256)
                          for f in sorted(self.files, key=lambda f: f.name)]}

    def calculated_package_hash(self) -> str:
        data = json.dumps(self.package_manifest(), ensure_ascii=False, sort_keys=True,
                          separators=(',', ':')).encode('utf-8')
        return hashlib.sha256(data).hexdigest()


DUBBING_AI_AUDIO = DriverDescriptor(
    descriptor_id=FEED_DESCRIPTOR_ID, sink_kind=FEED_SINK_KIND,
    hardware_id=FEED_DRIVER_HARDWARE_ID, service=FEED_DRIVER_SERVICE,
    version=FEED_DRIVER_VERSION, class_guid=FEED_DRIVER_CLASS_GUID,
    package_hash=FEED_PACKAGE_HASH,
    files=(DriverFile('DubbingAIAudio.inf', 12506,
                      '303809cc37bba4085e7aacc6c4610cd0471857e68067fa6d5cfec79dd04da7ec'),
           DriverFile('DubbingAIAudio.sys', 77216,
                      'aaaffbe2be45be092f47c2b410ac4807f49375e3afb6406e2631faaede29f2e3'),
           DriverFile('dubbingaiaudio.cat', 11508,
                      '5348113fa42b7fcf6f269b2d6bf2839b334e54c152c424dbe50567d26676ddf5')))


def get_driver_descriptor(descriptor_id: str = FEED_DESCRIPTOR_ID) -> DriverDescriptor:
    if descriptor_id != FEED_DESCRIPTOR_ID:
        raise ValueError('Unsupported driver descriptor')
    return DUBBING_AI_AUDIO
