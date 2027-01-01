from __future__ import annotations

import base64
import hashlib
import json
import math
import os
import platform
import time
import uuid
from dataclasses import dataclass, field, replace
from pathlib import Path

# Keep legacy catalog keys for signed manifests, favourites and old settings.
QINGZHI_ID = "free_female"
REQUIRED_CATALOG_IDS = frozenset({"free_male", QINGZHI_ID})
NUOMI_SHA256 = "1e06a35d8669464f72e43e3d5e1b5ec97c6289fd1adbeaa8dd5b79540d061589"
NUOMI_ID = "rvc_" + NUOMI_SHA256[:20]
NUOMI_SIZE = 55_217_797

# Acoustic calibration belongs to the verified checkpoint. New downloads or
# catalog renames must not silently opt a different network into a profile.
_CONTENT_PROFILES = {
    NUOMI_SHA256: "nuomi",
    "76179ab61bf1822f5dbaa111d5512281b3adc10c9e910b5b0de5a7319a847b53": "muchuan",
    "fb48c0a982317073c343e440e0c88337c3c605908429d81d420ea123bc83b5b5": "linked_v1",
    "94343db388942ffd82366261f4c13b01bb53d2782afb0735b44840cd68e51125": "linked_v1",
    "94efc06f24776483676d9d1d675eb9b68f6ffee4e233a5f53d629b01b9ca0610": "linked_v2",
    "5a4920ef7b8c28be41dbd3afe2bd8cc852bccc5da82ac0590afb2a160ca81bb2": "linked_v1",
    "9b3808d83e99b7c7b01cc1e33cee79ab8f1ebed08708b72066917465ea336e56": "linked_v1",
}


def content_profile(sha256: str | None) -> str | None:
    return _CONTENT_PROFILES.get(sha256)


FREE_MODELS = frozenset({"free_male", NUOMI_ID})
TIER_FEATURES = {
    "free": frozenset({"realtime", "pitch", "denoise", "monitor", "device_select"}),
    "plus": frozenset({"realtime", "pitch", "denoise", "monitor", "device_select", "advanced_tuning", "presets"}),
    "pro": frozenset({"realtime", "pitch", "denoise", "monitor", "device_select", "advanced_tuning", "presets", "recording"}),
}
TIER_NAMES = {"free": "开源版", "plus": "开源版", "pro": "开源版"}  # open-source build: tier names are cosmetic only
PLAN_NAMES = {'free':'开源版','monthly':'开源版','annual':'开源版','lifetime':'开源版'}  # open-source build: plans carry no meaning


def app_root() -> Path:
    import sys
    if getattr(sys,'frozen',False):return Path(sys._MEIPASS)
    if os.environ.get('VOICE_STUDIO_LOCAL_RUNTIME')=='1':
        return Path(os.environ['VOICE_STUDIO_LOCAL_RESOURCE_ROOT']).resolve()
    return Path(__file__).resolve().parents[2]


def user_root() -> Path:
    override = os.environ.get("VOICE_STUDIO_USER_DATA")
    if override:
        return Path(override)
    return Path(os.environ.get("LOCALAPPDATA", Path.home())) / 'VoiceStudio'


def machine_id() -> str:
    identity = f"{platform.node()}:{uuid.getnode()}"
    if os.name == "nt":
        try:
            import winreg
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Cryptography", 0, winreg.KEY_READ | winreg.KEY_WOW64_64KEY) as key:
                identity = winreg.QueryValueEx(key, "MachineGuid")[0]
        except OSError:
            pass
    return hashlib.sha256(identity.encode()).hexdigest()


def atomic_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(path.name + ".tmp")
    temp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(temp, path)


@dataclass(frozen=True)
class Model:
    id: str
    name: str
    subtitle: str
    gender: str
    category: str
    color: str
    symbol: str
    description: str
    weights: str | None = None
    index: str | None = None
    sha256: str | None = None
    size_bytes: int = 0
    filename: str | None = None
    version: str | None = None
    sample_rate: int | None = None
    rights: str = "待确认"
    aliases: tuple[str, ...] = ()
    avatar: str | None = None
    preview: str | None = None

    @property
    def free(self):
        return self.id in FREE_MODELS

    @property
    def installed(self):
        return bool(self.weights and Path(self.weights).is_file())


def _catalog_with_local_media(models: list[Model], bundled: list[Model], data_root: Path) -> list[Model]:
    identity_fields = ("name", "subtitle", "gender", "category", "color", "symbol", "description", "aliases")
    bundled_by_identity = {(model.id, model.sha256): model for model in bundled if model.sha256}

    def available(folder: str, filename: str | None) -> bool:
        return bool(filename and Path(filename).name == filename and (data_root / folder / filename).is_file())

    result = []
    for model in models:
        avatar_exists = available("avatars", model.avatar)
        preview_exists = available("previews", model.preview)
        current = bundled_by_identity.get((model.id, model.sha256))
        # A signed catalog may intentionally withdraw an audition. Only a
        # named, missing file permits fallback; None must remain unavailable.
        missing_named_media = bool(model.avatar and not avatar_exists) or bool(model.preview and not preview_exists)
        same_identity = current is not None and all(getattr(model, name) == getattr(current, name)
            for name in identity_fields)
        if same_identity and missing_named_media:
            bundled_avatar_exists = available("avatars", current.avatar)
            bundled_preview_exists = available("previews", current.preview)
            if bundled_avatar_exists or bundled_preview_exists:
                # Refresh the whole display identity for this exact checkpoint
                # so an old portrait cannot accompany its new voice preview.
                # Rights and model paths remain from the verified cache.
                # Signed website names remain authoritative. A local portrait
                # must never silently rename a newly synchronized voice.
                changes = {}
                changes["avatar"] = current.avatar if model.avatar and bundled_avatar_exists else None
                changes["preview"] = current.preview if model.preview and bundled_preview_exists else None
                model = replace(model, **changes)
        result.append(replace(
            model,
            avatar=model.avatar if available("avatars", model.avatar) else None,
            preview=model.preview if available("previews", model.preview) else None,
        ))
    return result


def read_catalog(path: Path | None = None) -> list[Model]:
    from .security_mode import cloud_only
    cloud = cloud_only()
    bundled_data = json.loads((path or app_root() / "data/catalog.json").read_text(encoding="utf-8"))
    data = bundled_data
    if cloud:
        public_fields = {"id", "name", "subtitle", "gender", "category", "color", "symbol",
                         "description", "rights", "aliases", "avatar", "preview"}
        data = {"schema_version": bundled_data.get("schema_version"),
                "models": [{key: value for key, value in item.items() if key in public_fields}
                           for item in bundled_data.get("models", [])]}
    elif path is None:
        try:
            from .catalog_sync import verify_manifest
            data=verify_manifest(json.loads((user_root()/'catalog.signed.json').read_text(encoding='utf-8')))
        except Exception:pass
    if data.get("schema_version") != 1:
        raise ValueError("模型目录版本不兼容")
    if not cloud and path is None and bundled_data.get('naming_revision',0)>data.get('naming_revision',0):
        # A newer shipped naming revision may precede its website deployment.
        # Apply display-only names to the exact same checkpoint. Later signed
        # publisher revisions take precedence again; no model binding changes.
        by_identity={(m['id'],m.get('sha256')):m for m in bundled_data['models']}
        rows=[]
        for item in data['models']:
            local=by_identity.get((item['id'],item.get('sha256')))
            updates={key:local[key] for key in ('name','subtitle','category','aliases')} if local else {}
            rows.append(dict(item,**updates))
        data=dict(data,models=rows)
    def display_model(item):
        # A cached signed catalog may still describe the pre-0.6.34 free tier.
        model = Model(**item)
        if model.id == QINGZHI_ID:
            return replace(model, subtitle="绿茶女声", category="女声" if model.category == "免费体验" else model.category)
        if model.id == NUOMI_ID:
            return replace(model, subtitle="乖甜女声")
        return model

    models = [display_model(item) for item in data["models"]]
    if len({m.id for m in models}) != len(models):
        raise ValueError("模型身份重复")
    if not models:
        raise ValueError("音色目录为空")
    if path is None and not cloud:
        from .model_store import resolve_models
        bundled_models = [display_model(item) for item in bundled_data["models"]]
        # The packaged offline slot is bound to one specific model. Older
        # signed catalogues can omit it, or still label it as a paid voice.
        default = next((m for m in bundled_models if m.id == NUOMI_ID and
                        m.sha256 == NUOMI_SHA256 and m.size_bytes == NUOMI_SIZE), None)
        if default:
            if not any(m.id == NUOMI_ID for m in models):
                models.append(default)
        models = _catalog_with_local_media(models, bundled_models, app_root() / "data")
        # Only show the legacy catalog when the user owns matching local files.
        starter = app_root() / 'data/starter-voices.json'
        if starter.is_file():
            supplied = [Model(**row) for row in json.loads(starter.read_text(encoding='utf-8'))['models']]
            ids = {m.id for m in models}
            models = [m for m in supplied if m.id not in ids] + models
        models = resolve_models(models)
        from .personal_voices import personal_models
        existing = {m.id for m in models}
        models.extend(m for m in personal_models() if m.id not in existing)
    return models


@dataclass(frozen=True)
class Entitlements:
    tier: str = "free"
    models: frozenset[str] = field(default_factory=frozenset)
    expires: int | None = None
    valid: bool = True
    message: str = "开源版 · 全部音色与功能均已解锁"
    tier_expires: int | None = None
    subscription_models: frozenset[str] = field(default_factory=frozenset)
    subscription_expires: int = 0
    membership_plan: str = 'free'

    # Open-source build: this software has no accounts, no paid tiers and no
    # expiring leases. Every caller asking about a capability or a voice gets a
    # positive answer; the signature is kept so existing calls stay untouched.
    def feature(self, name: str) -> bool:
        return True

    def model(self, model_id: str) -> bool:
        return True


OPEN_SOURCE_NOTICE = "开源版 · 全部音色与功能均已解锁"


def unrestricted_entitlements() -> Entitlements:
    return Entitlements(tier="pro", message=OPEN_SOURCE_NOTICE, membership_plan="lifetime")


def load_entitlements(token_path: Path | None = None, key_path: Path | None = None, *, now: int | None = None, device_id: str | None = None) -> Entitlements:
    """Open-source build: nothing is gated, so no licence file is ever read."""
    return unrestricted_entitlements()



def _cloud_ui_entitlements(*, now: int | None = None, local=False) -> Entitlements:
    """Open-source build: cloud account state is irrelevant, everything is open."""
    return unrestricted_entitlements()


def require_model(entitlements: Entitlements, model: Model):
    # Open-source build: no entitlement check, only the local file must exist.
    from .security_mode import cloud_only
    if not cloud_only() and not model.installed:
        raise FileNotFoundError("模型文件尚未准备，请先定位或下载当前音色")


@dataclass
class AudioSettings:
    pitch: int = 0
    formant: float = 0.0
    index_rate: float = 0.0
    rms_mix_rate: float = 1.0
    output_gain_db: float = 0.0
    pitch_protection: str = 'off'
    tail_protection: bool = True
    block_time: float = 0.20
    crossfade_time: float = 0.04
    extra_time: float = 1.5
    threshold: float = -55.0
    input_denoise: bool = True
    output_denoise: bool = False
    denoise_strength: float = 0.75
    f0method: str = "rmvpe"
    input_key: str = ""
    output_key: str = ""
    monitor_key: str = ""
    hostapi: str = "Windows WASAPI"
    # Desktop route preference only. Excluded from the DSP wire format so
    # installed server-authorized inference cores remain compatible.
    route_mode: str = "independent"
    model_id: str = NUOMI_ID
    component: str = "cuda13"
    device_index: int = -1
    inference_precision: str = 'float32'
    hum_filter: str = 'auto'

    def validate(self, entitlement: Entitlements | None = None):
        ranges = {"pitch": (-24, 24), "formant": (-12, 12), "index_rate": (0, 1), "rms_mix_rate": (0, 1), "output_gain_db": (-18, 6), "denoise_strength": (0, 1), "block_time": (0.08, 0.5), "crossfade_time": (0.01, 0.08), "extra_time": (0.5, 2.5), "threshold": (-60, -10)}
        for name, (low, high) in ranges.items():
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or not low <= value <= high:
                raise ValueError(f"音频参数超出范围：{name}")
        if type(self.pitch) is not int or type(self.device_index) is not int or self.device_index < -1:
            raise ValueError("设备或音调格式无效")
        if type(self.input_denoise) is not bool or type(self.output_denoise) is not bool:
            raise ValueError("降噪设置格式无效")
        if self.pitch_protection not in ('off', 'natural', 'strong') or type(self.tail_protection) is not bool:
            raise ValueError('音质保护设置无效')
        if self.hum_filter not in ('auto', 'off', '50', '60'):
            raise ValueError('除电流声档位无效')
        if self.f0method not in {"rmvpe", "fcpe", "pm"}:
            raise ValueError("不支持的音高算法")
        if not isinstance(self.inference_precision, str) or self.inference_precision not in {'float32', 'float16'}:
            raise ValueError('不支持的推理精度')
        if self.component not in {"auto", "cpu", "directml", "cuda11", "cuda12", "cuda13"}:
            raise ValueError("不支持的运行组件")
        if not isinstance(self.route_mode, str) or self.route_mode not in ("independent", "dubbing_compat", "voicemeeter", "cable"):
            raise ValueError("请选择声域虚拟麦、兼容声卡、Voicemeeter 或 VB-CABLE 音频方案")
        if self.crossfade_time > self.block_time:
            raise ValueError("交叉淡化长度超过音频块")
        if entitlement is not None and (self.formant != 0 or self.index_rate != 0 or self.rms_mix_rate != 1) and not entitlement.feature("advanced_tuning"):
            raise PermissionError("当前音频环境不支持该调音参数")
        if entitlement is not None and self.denoise_strength != 0.75 and not entitlement.feature("advanced_tuning"):
            raise PermissionError("当前音频环境使用固定基础降噪强度")
        return self


def runtime_settings(settings: AudioSettings, *, include_output_gain=False, include_quality_controls=False) -> dict:
    """Keep GUI route preferences out of existing local/cloud core requests."""
    from dataclasses import asdict
    result = asdict(settings)
    result.pop("route_mode", None)
    # Existing server-authorized and cloud cores use the previous wire schema.
    # Only a matching rebuilt local worker opts into the new output control.
    if not include_output_gain:
        result.pop("output_gain_db", None)
    if not include_quality_controls:
        result.pop('pitch_protection', None)
        result.pop('tail_protection', None)
        result.pop('inference_precision', None)
        result.pop('hum_filter', None)
    return result


class SettingsStore:
    def __init__(self, root: Path | None = None):
        self.root = root or user_root()

    def load(self) -> AudioSettings:
        from dataclasses import fields
        try:
            raw = json.loads((self.root / "settings.json").read_text(encoding="utf-8"))
            if not isinstance(raw, dict):
                return AudioSettings()
            # A malformed new optional control must not discard an existing
            # microphone/CABLE selection during an upgrade.
            if raw.get('pitch_protection', 'off') not in ('off', 'natural', 'strong'):
                raw.pop('pitch_protection', None)
            if type(raw.get('tail_protection', True)) is not bool:
                raw.pop('tail_protection', None)
            if raw.get('hum_filter','auto') not in ('auto','50','60','off'):
                raw.pop('hum_filter', None)
            precision = raw.get('inference_precision', 'float32')
            if not isinstance(precision, str) or precision not in {'float32', 'float16'}:
                raw.pop('inference_precision', None)
            value = AudioSettings(**{k: v for k, v in raw.items() if k in {f.name for f in fields(AudioSettings)}})
            return value.validate()
        except (OSError, ValueError, TypeError):
            return AudioSettings()

    def save(self, settings: AudioSettings):
        from dataclasses import asdict
        settings.validate()
        atomic_json(self.root / "settings.json", asdict(settings))

    def set_route_mode(self, mode: str, *, current_settings: AudioSettings | None = None):
        """Explicit preference change only; never starts or configures audio."""
        if not isinstance(mode, str) or mode not in ("independent", "dubbing_compat", "voicemeeter", "cable"):
            raise ValueError("无效的音频方案")
        from dataclasses import asdict, fields
        settings_path = self.root / "settings.json"
        try:
            raw = json.loads(settings_path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            raw = {}
        if not isinstance(raw, dict):
            raise ValueError("已有音频配置格式无效，原文件已保留，请先在客户端检查配置")
        # Installer handoff must not replace unreadable historical settings
        # with the permissive GUI loader's defaults.
        known = {f.name for f in fields(AudioSettings)}
        settings = AudioSettings(**{k: v for k, v in raw.items() if k in known}).validate()
        if current_settings is not None:
            if not isinstance(current_settings, AudioSettings):
                raise TypeError("当前音频配置格式无效")
            settings = replace(current_settings).validate()
        changed = settings.route_mode != mode
        settings.route_mode = mode
        if changed:
            settings.output_key = ""
        updated = {**raw, **asdict(settings)}
        if not changed:
            atomic_json(settings_path, updated)
            return settings

        # Prepare every write before changing either live file. If publishing
        # settings fails, restoring the previous selection needs only a rename,
        # not another allocation (important when the user disk is full).
        self.root.mkdir(parents=True, exist_ok=True)
        token = uuid.uuid4().hex
        staged_settings = self.root / f".route-settings-{token}.tmp"
        staged_sink = self.root / f".route-selection-{token}.tmp"
        saved_sink = self.root / f".route-selection-{token}.backup"
        sink_path = self.root / "audio-route-selection.json"
        try:
            prior_sink = sink_path.read_bytes()
        except FileNotFoundError:
            prior_sink = None
        published_sink = False
        keep_backup = False
        try:
            staged_settings.write_text(json.dumps(updated, ensure_ascii=False, indent=2), encoding="utf-8")
            staged_sink.write_text(json.dumps({"schema": 1, "audio_sink": None}), encoding="utf-8")
            if prior_sink is not None:
                saved_sink.write_bytes(prior_sink)
            os.replace(staged_sink, sink_path)
            published_sink = True
            os.replace(staged_settings, settings_path)
        except OSError as error:
            if published_sink:
                try:
                    if prior_sink is None:
                        sink_path.unlink(missing_ok=True)
                    else:
                        os.replace(saved_sink, sink_path)
                except OSError as restore_error:
                    keep_backup = True
                    raise OSError("音频方案保存失败，原方案未切换；线路备份已保留：" + str(saved_sink)) from restore_error
            raise error
        finally:
            for path in (staged_settings, staged_sink, *(() if keep_backup else (saved_sink,))):
                try:
                    path.unlink(missing_ok=True)
                except OSError:
                    pass
        return settings

    def load_audio_sink(self):
        """Transport selection is separate from backward-compatible DSP settings."""
        from .route_adapters import normalize_feed_sink
        path = self.root / 'audio-route-selection.json'
        try:
            raw = json.loads(path.read_text(encoding='utf-8'))
            if not isinstance(raw, dict) or raw.get('schema') != 1:
                raise ValueError('unknown route selection')
            return normalize_feed_sink(raw.get('audio_sink'))
        except FileNotFoundError:
            return None
        # A malformed saved route must not silently become a different output.
        except (OSError, ValueError, TypeError):
            return {'invalid_saved_route': True}

    def save_audio_sink(self, spec):
        from .route_adapters import normalize_feed_sink
        atomic_json(self.root / 'audio-route-selection.json',
                    {'schema': 1, 'audio_sink': normalize_feed_sink(spec)})

    def presets(self):
        try:
            data = json.loads((self.root / "presets.json").read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}

    def save_preset(self, name: str, settings: AudioSettings, entitlement: Entitlements):
        from dataclasses import asdict
        if not entitlement.feature("presets"):
            raise PermissionError("当前音频环境不支持个人预设")
        name = name.strip()[:32]
        if not name:
            raise ValueError("请输入预设名称")
        presets = self.presets()
        if name not in presets and len(presets) >= 30:
            raise ValueError("最多保存 30 个预设")
        presets[name] = asdict(settings.validate(entitlement))
        atomic_json(self.root / "presets.json", presets)
