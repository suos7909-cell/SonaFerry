from __future__ import annotations

import json
import hashlib
import importlib.util
import os
import subprocess
import sys
from dataclasses import dataclass, replace
from functools import lru_cache
from pathlib import Path

from .domain import app_root, atomic_json, user_root

RESOURCE_MANIFEST_PATH = "/api/local/v1/resources/manifest/"


def source_environment_ready(root: Path, python: Path | None) -> bool:
    """Recognize this checkout's existing venv, never a packaged distribution."""
    from .security_mode import protected_local
    root = Path(root).resolve()
    if (getattr(sys, 'frozen', False) or protected_local()
            or (root / 'data/runtime-resources.json').is_file()
            or python is None or not Path(python).is_file()
            or Path(sys.prefix).resolve() != root / '.venv'
            or Path(python).resolve().parent.parent != Path(sys.prefix).resolve()
            or not (root / 'src/voice_studio/worker_entry.py').is_file()
            or not (root / 'engine/infer/rtrvc.py').is_file()):
        return False
    dependencies = ('torch', 'torchaudio', 'numpy', 'scipy', 'librosa', 'sounddevice', 'transformers')
    try:
        return all(importlib.util.find_spec(name) is not None for name in dependencies)
    except (ImportError, AttributeError, ValueError):
        return False


@lru_cache(maxsize=4)
def _source_cuda_probe(python: str, package_stamp: tuple[int, int]) -> int | None:
    """Check the driver and tensor readback outside the GUI, once per install."""
    code = """import json, torch
proof = {'available': False}
if torch.cuda.is_available():
    index = max(range(torch.cuda.device_count()), key=lambda n: torch.cuda.get_device_properties(n).total_memory)
    device = torch.device('cuda', index)
    result = (torch.ones(4, device=device, dtype=torch.float32) + 1).sum()
    proof = dict(available=True, cuda_version=torch.version.cuda,
                 tensor_device=str(result.device), finite=bool(torch.isfinite(result).item()),
                 value=float(result.cpu().item()))
    torch.cuda.synchronize(device)
print(json.dumps(proof))
"""
    try:
        result = subprocess.run([python, '-I', '-B', '-c', code], capture_output=True,
                                text=True, encoding='utf-8', errors='replace', timeout=20,
                                creationflags=subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0)
        if result.returncode:
            return None
        proof = json.loads(result.stdout)
        if (not isinstance(proof, dict) or proof.get('available') is not True
                or proof.get('finite') is not True or proof.get('value') != 8.0
                or not isinstance(proof.get('tensor_device'), str)
                or not proof['tensor_device'].startswith('cuda:')
                or not isinstance(proof.get('cuda_version'), str)):
            return None
        major = int(proof['cuda_version'].split('.')[0])
        return major if major in (12, 13) else None
    except (OSError, subprocess.SubprocessError, ValueError, TypeError):
        return None


def source_cuda_ready(root: Path, python: Path | None, major: int) -> bool:
    if type(major) is not int or major not in (12, 13) or not source_environment_ready(root, python):
        return False
    try:
        spec = importlib.util.find_spec('torch')
        stamp = Path(spec.origin).stat()
        return _source_cuda_probe(str(python), (stamp.st_mtime_ns, stamp.st_size)) == major
    except (OSError, AttributeError, TypeError, ValueError):
        return False


def resource_configuration():
    import re
    from .cloud_security import cloud_origin
    raw = (app_root() / "data/runtime-resources.json").read_bytes()
    if not 0 < len(raw) <= 8192:
        raise ValueError("运行资源配置无效，请重新安装")
    config, origin = json.loads(raw), cloud_origin()
    if (not isinstance(config, dict) or config.get("mode") != "online"
            or any(not isinstance(config.get(key), str) or not re.fullmatch(
                r"[A-Za-z0-9][A-Za-z0-9._-]{0,95}", config[key]) for key in ("profile", "resource_id"))
            or not isinstance(config.get("manifest_sha256"), str)
            or not re.fullmatch(r"[a-f0-9]{64}", config["manifest_sha256"])
            or config.get("manifest_url") != origin + RESOURCE_MANIFEST_PATH + config["resource_id"]):
        raise ValueError("运行资源地址和版本必须与客户端配置的 HTTPS 服务匹配")
    return config, origin


def verify_resource_binding(envelope, *, raw=None):
    from .release_integrity import canonical_manifest
    config, origin = resource_configuration()
    payload = envelope.get("payload") if isinstance(envelope, dict) else None
    if not isinstance(payload, dict) or payload.get("resource_id") != config["resource_id"]:
        raise ValueError("运行资源版本与当前安装包不匹配")
    raw = canonical_manifest(envelope) if raw is None else raw
    if hashlib.sha256(raw).hexdigest() != config["manifest_sha256"]:
        raise ValueError("运行资源清单与当前安装包绑定的哈希不匹配")
    return origin


def resolve_existing(value: str) -> Path:
    path = Path(value)
    if path.is_absolute():
        return path
    for anchor in (app_root(), *app_root().parents):
        candidate = (anchor / path).resolve()
        if candidate.exists():
            return candidate
    return (app_root() / path).resolve()


@dataclass
class Component:
    id: str
    name: str
    root: Path
    backend: str
    vendor_root: Path | None = None
    resources_verified: bool = True
    resource_config: Path | None = None
    packaged_test_worker: bool = False
    source_development: bool = False
    source_python: Path | None = None

    @property
    def python(self):
        if self.source_development:
            return self.source_python
        if self.packaged_test_worker:
            current = self.root / 'VoxModWorker.exe'
            return current if current.is_file() else self.root / 'VoxModTestWorker.exe'
        return self.root / "runtime/python.exe"

    @property
    def available(self):
        if self.source_development:
            if not self.resources_verified or not source_environment_ready(self.root, self.source_python):
                return False
            if self.backend in ('cuda12', 'cuda13'):
                return source_cuda_ready(self.root, self.source_python, int(self.backend[4:]))
            return self.backend == 'cpu'
        if self.packaged_test_worker:
            return self.python.is_file() and (self.root / '_internal/torch').is_dir()
        return self.resources_verified and self.python.is_file() and (self.root / "runtime/Lib/site-packages/torch").is_dir()


class RuntimeRegistry:
    def __init__(self, settings_root: Path | None = None):
        self.settings_root = settings_root or user_root()
        override = self.settings_root / "runtime-config.json"
        self.assets, self.components = Path(""), []
        self.online_resources = (app_root() / "data/runtime-resources.json").is_file()
        self.resource_envelope = None
        self.resource_roots = {}
        self.resource_cache_root = None
        self.resource_pending = False
        self._configured_components = []
        for path in (override, app_root().parent / "runtime-manifest.json", app_root() / "data/runtime-defaults.json"):
            try:
                if path.stat().st_size > 20 * 1024 * 1024:
                    raise ValueError("运行组件配置过大")
                data = json.loads(path.read_text(encoding="utf-8"))
                assets = resolve_existing(data["asset_root"])
                test_package = (app_root() / 'data/compat-test.json').is_file()
                components = [Component(v["id"], v["name"], resolve_existing(v["root"]), v["backend"],
                                        packaged_test_worker=test_package and v.get('packaged_test_worker') is True)
                              for v in data["components"]]
                if not components or len({v.id for v in components}) != len(components):
                    raise ValueError("运行组件配置无效")
                prepared = data.get("resource_bundles")
                if prepared is not None:
                    if (not isinstance(prepared, dict) or not isinstance(prepared.get("manifest"), dict)
                            or set(prepared.get("roots", {})) != {"directml", "assets", "worker_vendor"}
                            or not all(isinstance(value, str) and Path(value).is_absolute()
                                       for value in prepared["roots"].values())
                            or not isinstance(prepared.get("cache_root"), str)
                            or not Path(prepared["cache_root"]).is_absolute()):
                        raise ValueError("运行资源记录无效，请重新准备")
                    self.resource_envelope = prepared["manifest"]
                    self.resource_roots = {key: Path(value) for key, value in prepared["roots"].items()}
                    self.resource_cache_root = Path(prepared["cache_root"])
                    self.resource_pending = True
                    # An on-disk marker is not proof. Re-check the signed file
                    # sets in a background job before any downloaded runtime runs.
                    for component in components:
                        component.resources_verified = False
                        component.vendor_root = self.resource_roots["worker_vendor"] / "worker_vendor"
                        component.resource_config = override
                self.assets, self.components = assets, components
                break
            except (OSError, ValueError, KeyError, TypeError):
                continue
        self._configured_components = list(self.components)
        self._add_source_environment()

    def _add_source_environment(self):
        """Use source code with its own installed dependencies when running a checkout."""
        if self.online_resources or self.resource_pending:
            return
        root = app_root().resolve()
        python = Path(sys.prefix) / ('Scripts/python.exe' if os.name == 'nt' else 'bin/python')
        if not source_environment_ready(root, python):
            return
        if not any(c.id == 'cpu' and c.available for c in self.components):
            source = Component('cpu', 'CPU · 当前源码环境', root, 'cpu',
                               source_development=True, source_python=python)
            self.components = [c for c in self.components if c.id != 'cpu'] + [source]
        for major in (13, 12):
            identifier = f'cuda{major}'
            if (not any(c.id == identifier and c.available for c in self.components)
                    and source_cuda_ready(root, python, major)):
                source = Component(identifier, f'NVIDIA CUDA {major} · 当前源码环境', root, identifier,
                                   source_development=True, source_python=python)
                self.components = [c for c in self.components if c.id != identifier] + [source]
        # Shipped defaults are installation-relative (../assets). A checkout
        # keeps its real models inside assets; retain a valid user-selected path.
        required = ('hubert_base/config.json', 'hubert_base/pytorch_model.bin', 'rmvpe/rmvpe.pt')
        local_assets = root / 'assets'
        if (not all((self.assets / path).is_file() for path in required)
                and all((local_assets / path).is_file() for path in required)):
            self.assets = local_assets

    def resources_required(self):
        if self.resource_pending:
            return True
        if not self.online_resources:
            return False
        return (not any(component.available for component in self.components)
                or not (self.assets / "hubert_base/config.json").is_file()
                or not (self.assets / "rmvpe/rmvpe.pt").is_file())

    def register_prepared_resources(self, envelope, roots, cache_root, *, progress=None,
                                    cancelled=None, trusted_keys=None, expected_origin="https://example.com", persist=True):
        """Activate only complete, signed resources; call off the GUI thread."""
        from .runtime_download import verify_runtime_manifest, verify_cached_bundle
        if self.online_resources:
            if verify_resource_binding(envelope) != expected_origin:
                raise ValueError("运行资源来源与客户端服务配置不匹配")
        verified = verify_runtime_manifest(envelope, trusted_keys=trusted_keys, expected_origin=expected_origin)
        if not isinstance(roots, dict) or set(roots) != {"directml", "assets", "worker_vendor"}:
            raise ValueError("运行资源尚未完整准备")
        resolved = {key: Path(value).absolute() for key, value in roots.items()}
        for bundle_id, path in resolved.items():
            if not verify_cached_bundle(verified, bundle_id, path, progress=progress, cancelled=cancelled):
                raise ValueError("运行资源校验失败，请重新下载：" + bundle_id)
        directml = Component("directml", "通用显卡 / CPU", resolved["directml"] / "components/directml",
                             "directml", resolved["worker_vendor"] / "worker_vendor",
                             resource_config=self.settings_root / "runtime-config.json")
        assets = resolved["assets"] / "assets"
        if (not directml.available or not (assets / "hubert_base/config.json").is_file()
                or not (assets / "rmvpe/rmvpe.pt").is_file()):
            raise ValueError("签名资源未包含完整运行环境和公共底模")
        if cancelled and cancelled():
            raise InterruptedError("准备已暂停，下次可继续")
        components = [directml, *(replace(component, resources_verified=False)
                                 for component in self.components if component.id != "directml")]
        record = {"manifest": envelope, "roots": {key: str(path) for key, path in resolved.items()},
                  "cache_root": str(Path(cache_root).absolute())}
        # Commit metadata only after every bundle passes. The previous working
        # installation and configuration remain intact on any failed download.
        if persist:
            self._save_configuration(assets, components, record)
        self.assets, self.components = assets, components
        self.resource_envelope, self.resource_roots = envelope, resolved
        self.resource_cache_root = Path(cache_root).absolute()
        self.resource_pending = False

    def select(self, choice: str, gpu_names: list[str] | None = None) -> Component:
        available = [c for c in self.components if c.available]
        if choice == 'cpu':
            packaged = next((c for c in available if c.id == 'cpu'), None)
            if packaged is not None:
                return packaged
        if choice not in {"auto", "cpu"}:
            selected = next((c for c in available if c.id == choice), None)
            if selected is None:
                raise FileNotFoundError("所选加速组件尚未准备，请在设置中定位运行环境")
            return selected
        names = " ".join(gpu_names or display_gpu_names()).lower()
        if "nvidia" in names or "geforce" in names:
            order = ["cuda13", "cuda12", "cuda11", "directml"]
        else:
            order = ["cuda13", "directml", "cuda12", "cuda11"]
        for name in order:
            selected = next((c for c in available if c.id == name), None)
            if selected:
                return selected
        packaged = next((c for c in available if c.id == 'cpu'), None)
        if packaged is not None:
            return packaged
        raise FileNotFoundError("还没有可用的推理组件，请在设置中选择已解包的运行环境")

    def save_root(self, component_id: str, root: Path):
        item = next(c for c in self.components if c.id == component_id)
        candidate = Component(item.id, item.name, root, item.backend, packaged_test_worker=item.packaged_test_worker)
        if not candidate.available:
            raise ValueError("该目录缺少 runtime/python.exe 或 Torch 组件")
        if item.source_development:
            candidate.root = root.resolve()
            previous_components = self.components
            previous_configured = self._configured_components
            self.components = [candidate if c is item else c for c in self.components]
            self._configured_components = [c for c in self._configured_components if c.id != candidate.id] + [candidate]
            try:
                self.save()
            except Exception:
                self.components = previous_components
                self._configured_components = previous_configured
                raise
            return
        else:
            item.root = root.resolve()
        self.save()

    def save_assets(self, root: Path):
        if not (root / "hubert_base/config.json").is_file() or not (root / "rmvpe/rmvpe.pt").is_file():
            raise ValueError("请选择包含 hubert_base 与 rmvpe 的 assets 目录")
        self.assets = root.resolve()
        self.save()

    def save(self):
        prepared = None
        if self.resource_envelope is not None:
            prepared = {"manifest": self.resource_envelope,
                        "roots": {key: str(path) for key, path in self.resource_roots.items()},
                        "cache_root": str(self.resource_cache_root)}
        self._save_configuration(self.assets, self.components, prepared)

    def _save_configuration(self, assets, components, prepared):
        # The source venv is discovered locally. Never serialize it as an
        # embedded runtime or replace the user's configured packaged CPU path.
        configured = {component.id: component for component in self._configured_components}
        components = [configured.get(c.id) if c.source_development else c for c in components]
        components = [c for c in components if c is not None]
        data = {"asset_root": str(assets), "components": [
            {"id": c.id, "name": c.name, "root": str(c.root), "backend": c.backend,
             **({'packaged_test_worker': True} if c.packaged_test_worker else {})} for c in components]}
        if prepared is not None:
            data["resource_bundles"] = prepared
        atomic_json(self.settings_root / "runtime-config.json", data)


def legacy_device_key(device: dict) -> str:
    """The exact four-field identity generated by earlier desktop releases."""
    return json.dumps([device["hostapi_name"], device["name"], device["max_input_channels"], device["max_output_channels"]], ensure_ascii=False, separators=(",", ":"))


def parse_endpoint_key(key: str) -> tuple[str, str, int] | None:
    """Decode a proven endpoint key without normalizing its opaque ID."""
    if not isinstance(key, str):
        return None
    try:
        value = json.loads(key)
    except (ValueError, TypeError):
        return None
    if (not isinstance(value, list) or len(value) != 4 or value[0] != "windows-endpoint-v1"
            or not isinstance(value[1], str) or not value[1]
            or not isinstance(value[2], str) or not value[2]
            or type(value[3]) is not int or value[3] not in (0, 1)):
        return None
    return value[1], value[2], value[3]


def device_key(device: dict) -> str:
    endpoint = device.get("endpoint_id")
    flow = device.get("endpoint_flow")
    if (device.get("identity_status") == "resolved" and isinstance(device.get("hostapi_name"), str)
            and device["hostapi_name"] and isinstance(endpoint, str) and endpoint
            and type(flow) is int and flow in (0, 1)):
        return json.dumps(["windows-endpoint-v1", device["hostapi_name"], endpoint, flow],
                          ensure_ascii=False, separators=(",", ":"))
    return legacy_device_key(device)


def _endpoint_devices(devices: list[dict]) -> list[dict]:
    # A 0.6.2 native worker still supplies ordinary PortAudio rows. Enrich only
    # those missing identity metadata, in one batch. Never cache by PA index or
    # overwrite complete metadata supplied by an already-enriched probe.
    missing = [index for index, device in enumerate(devices)
               if not all(field in device for field in ("endpoint_id", "endpoint_flow", "identity_status"))]
    if not missing:
        return devices
    try:
        from .audio_inventory import enrich_audio_devices
        enriched = enrich_audio_devices([devices[index] for index in missing], hardware=True)
        if not isinstance(enriched, list) or len(enriched) != len(missing) or not all(isinstance(row, dict) for row in enriched):
            raise ValueError("Invalid audio inventory result")
        result = list(devices)
        for index, metadata in zip(missing, enriched):
            if metadata.get("index", devices[index].get("index")) != devices[index].get("index"):
                raise ValueError("Audio inventory changed a current PortAudio index")
            result[index] = {**devices[index], **metadata}
        return result
    except Exception:
        raise ValueError("无法确认所选音频端点，请刷新设备列表后重新选择") from None


def choose_device(devices: list[dict], key: str, direction: str) -> dict:
    if direction not in ("input", "output"):
        raise ValueError("音频方向无效，请重新选择输入或输出")
    endpoint = parse_endpoint_key(key)
    if endpoint is not None:
        if endpoint[2] != (1 if direction == "input" else 0):
            raise ValueError("音频端点方向与所选输入 / 输出不匹配，请重新选择")
        candidates = _endpoint_devices(devices)
        matches = [device for device in candidates
                   if device.get("identity_status") == "resolved" and device.get("hostapi_name") == endpoint[0]
                   and device.get("endpoint_id") == endpoint[1]
                   and type(device.get("endpoint_flow")) is int and device["endpoint_flow"] == endpoint[2]
                   and device.get(f"max_{direction}_channels", 0) > 0]
        if not matches:
            raise ValueError("所选音频端点已断开或身份无法确认，请刷新设备列表后重新选择")
        if len(matches) != 1:
            raise ValueError("所选音频端点存在多个匹配，无法唯一确认，请重新选择")
    else:
        try:
            old = json.loads(key)
        except (ValueError, TypeError):
            old = None
        if (not isinstance(old, list) or len(old) != 4
                or not all(isinstance(value, str) and value for value in old[:2])
                or not all(type(value) is int and value >= 0 for value in old[2:])):
            raise ValueError("音频设备标识无效，请重新选择")
        canonical = json.dumps(old, ensure_ascii=False, separators=(",", ":"))
        matches = [device for device in devices if legacy_device_key(device) == canonical
                   and device.get(f"max_{direction}_channels", 0) > 0]
    if len(matches) != 1:
        raise ValueError("音频设备已更改或无法唯一匹配，请重新选择")
    selected = dict(matches[0])
    selected["key"] = device_key(selected)
    if "classification" in selected:
        # Older native workers overwrite this flag from the display name after
        # device_key(). Restore the evidence-based flag at the selection boundary.
        selected["virtual"] = selected["classification"] == "virtual"
    return selected


def display_gpu_names():
    import os
    if os.name != "nt":
        return []
    import ctypes
    from ctypes import wintypes

    class DisplayDevice(ctypes.Structure):
        _fields_ = [("cb", wintypes.DWORD), ("DeviceName", wintypes.WCHAR * 32), ("DeviceString", wintypes.WCHAR * 128), ("StateFlags", wintypes.DWORD), ("DeviceID", wintypes.WCHAR * 128), ("DeviceKey", wintypes.WCHAR * 128)]

    result = []
    index = 0
    while True:
        device = DisplayDevice()
        device.cb = ctypes.sizeof(device)
        if not ctypes.windll.user32.EnumDisplayDevicesW(None, index, ctypes.byref(device), 0):
            break
        if device.DeviceID.startswith("PCI\\"):
            result.append(device.DeviceString)
        index += 1
    return result
