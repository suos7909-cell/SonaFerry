"""Internal driverless test profile; never imported by production launchers."""
from dataclasses import fields, replace
import json
from pathlib import Path

from .domain import AudioSettings, NUOMI_ID, SettingsStore, atomic_json

from .product_info import SOURCE_VERSION as TEST_VERSION
TEST_DATA_NAME = 'VoxModCompatibilityTest'
ATTESTATION_TEST_DATA_NAME = 'VoxModIndependentAttestationTest'
ATTESTATION_TEST_PROFILE = 'independent-attestation-x64-test'
ATTESTATION_TEST_PACKAGE = '5ec63c7d44df7d952d751279ecfc3a7249dd0494f57c3f7a3a0f21847aa09182'


def attestation_test_active(app_root):
    """Only a build with the compiled 2.0.0 wire identity can use this route."""
    from .voxmod_audio_descriptor import DESCRIPTOR, require_wire_descriptor

    try:
        declaration = json.loads((Path(app_root) / 'data/compat-test.json').read_text(encoding='utf-8'))
        if declaration.get('profile') != ATTESTATION_TEST_PROFILE:
            return False
        descriptor = require_wire_descriptor(DESCRIPTOR)
    except (OSError, ValueError, AttributeError):
        return False
    return (descriptor.driver_version == '2.0.0.0' and descriptor.package_sha256 == ATTESTATION_TEST_PACKAGE
            and declaration.get('driver_package_sha256') == ATTESTATION_TEST_PACKAGE
            and declaration.get('production_approved') is False)


def initialize_settings(destination, legacy_roots=(), *, vm_installed=False, attestation_test=False):
    """Copy audio preferences only; never change the original installation."""
    destination = Path(destination)
    path = destination / 'settings.json'
    known = {field.name for field in fields(AudioSettings)}

    def read(source):
        if source.stat().st_size > 65536 or source.is_symlink():
            raise ValueError('音频配置文件格式无效，已保留原文件')
        raw = json.loads(source.read_text(encoding='utf-8'))
        if not isinstance(raw, dict):
            raise ValueError('音频配置文件格式无效，已保留原文件')
        return AudioSettings(**{key: value for key, value in raw.items() if key in known}).validate()

    migration = destination / 'gpu-preference-v1.json'
    if path.exists():
        settings = read(path)
        if not migration.exists():
            # Earlier compatibility packages exposed CPU only. Migrate just
            # that forced backend once; keep every audio endpoint and slider.
            if settings.component == 'cpu':
                settings = replace(settings, component='auto', device_index=-1)
                SettingsStore(destination).save(settings)
            atomic_json(migration, {'schema': 1, 'gpu_first': True})
        return settings
    chosen = None
    for root in legacy_roots:
        source = Path(root) / 'settings.json'
        if not source.exists():
            continue
        try:
            candidate = read(source)
        except (OSError, ValueError, TypeError):
            continue
        if candidate.route_mode in ('cable', 'voicemeeter'):
            chosen = candidate
            break
        if chosen is None:
            chosen = replace(candidate, output_key='', route_mode='voicemeeter' if vm_installed else 'cable')
    if chosen is None:
        route = 'voicemeeter' if vm_installed else 'independent' if attestation_test else 'cable'
        chosen = AudioSettings(route_mode=route, model_id=NUOMI_ID, monitor_key='', extra_time=1.5)
    # Retain audio preferences, while matching this package's actual runtime.
    chosen = replace(chosen, component='auto', device_index=-1)
    destination.mkdir(parents=True, exist_ok=True)
    SettingsStore(destination).save(chosen)
    atomic_json(migration, {'schema': 1, 'gpu_first': True})
    # Never import old Feed selections, licenses, account tokens, or journals.
    atomic_json(destination / 'audio-route-selection.json', {'schema': 1, 'audio_sink': None})
    return chosen
