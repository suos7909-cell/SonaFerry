"""Prepare an isolated X-VC inference overlay without changing the product venv.

This helper never loads model checkpoints, opens devices, or allocates CUDA tensors.
Run with the product interpreter and an action: plan, install, or verify.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import venv

ROOT = Path(__file__).resolve().parent.parent
ENV = ROOT / ".experiments" / "xvc-env"
PYTHON = ENV / "Scripts" / "python.exe"
BASE_SITE = ROOT / ".venv" / "Lib" / "site-packages"
LOCAL_SITE = ENV / "Lib" / "site-packages"
REQUIREMENTS = [
    "transformers==4.44.1", "x-transformers==1.40.2", "hydra-core==1.3.2",
    "descript-audiotools==0.7.2", "wandb==0.18.5", "tensorboard==2.20.0",
    "matplotlib", "tqdm", "soxr", "soundfile",
]
PROTECTED = {"torch", "torchaudio", "numpy", "safetensors"}
VERIFIED_WANDB = {
    "filename": "wandb-0.18.5-py3-none-win_amd64.whl",
    "size": 15417794,
    "sha256": "83b619167eb2ffdd1188cba3805ccad158f6fd7fc06bef43daf6d2729a787fa0",
    "source": "https://pypi.org/pypi/wandb/0.18.5/json",
}


def requirements():
    result = list(REQUIREMENTS)
    wheel = ENV / "wheels" / VERIFIED_WANDB["filename"]
    if wheel.is_file():
        digest = hashlib.sha256(wheel.read_bytes()).hexdigest()
        if wheel.stat().st_size != VERIFIED_WANDB["size"] or digest != VERIFIED_WANDB["sha256"]:
            raise RuntimeError("Local wandb wheel does not match the official PyPI artifact.")
        result[result.index("wandb==0.18.5")] = str(wheel)
        (ENV / "wheels" / "wandb-provenance.json").write_text(
            json.dumps(VERIFIED_WANDB, indent=2), encoding="utf-8")
    return result


def environment():
    env = os.environ.copy()
    env.update(PYTHONNOUSERSITE="1", PIP_REQUIRE_VIRTUALENV="true",
               HF_HUB_OFFLINE="1", TRANSFORMERS_OFFLINE="1",
               HF_HUB_DISABLE_TELEMETRY="1", HF_HOME=str(ENV / "huggingface-cache"),
               WANDB_MODE="disabled", MPLBACKEND="Agg",
               MPLCONFIGDIR=str(ENV / "matplotlib-cache"))
    return env


def base_inventory():
    result = {}
    for metadata in sorted(BASE_SITE.glob("*.dist-info/METADATA")):
        raw = metadata.read_bytes()
        result[str(metadata.relative_to(BASE_SITE))] = {
            "sha256": hashlib.sha256(raw).hexdigest(), "size": len(raw),
            "mtime_ns": metadata.stat().st_mtime_ns,
        }
    return result


def prepare(*, new_plan=False):
    if not BASE_SITE.is_dir():
        raise RuntimeError(f"Product environment not found: {BASE_SITE}")
    if not PYTHON.is_file():
        venv.EnvBuilder(with_pip=True, system_site_packages=False).create(ENV)
    LOCAL_SITE.mkdir(parents=True, exist_ok=True)
    # A child venv does not inherit its parent venv. Append the parent package
    # directory after this overlay's own packages, before global site-packages.
    # Process the parent's legitimate .pth hooks as a normal site directory.
    # In particular, Python 3.12 needs setuptools' distutils compatibility hook.
    (LOCAL_SITE / "xvc_product_runtime.pth").write_text(
        "import site; site.addsitedir(" + ascii(str(BASE_SITE)) + ")\n", encoding="utf-8")
    check = subprocess.check_output([str(PYTHON), "-I", "-X", "utf8", "-c", "import sys; print(sys.prefix)"],
                                    encoding="utf-8", env=environment()).strip()
    if Path(check).resolve() != ENV.resolve():
        raise RuntimeError(f"Refusing pip outside isolated environment: {check}")
    before = ENV / "product-metadata-before.json"
    if new_plan or not before.exists():
        before.write_text(json.dumps(base_inventory(), indent=2), encoding="utf-8")
    protected_code = "import importlib.metadata as m,json; print(json.dumps({n:m.version(n) for n in " + repr(sorted(PROTECTED)) + "}))"
    versions = json.loads(subprocess.check_output([str(PYTHON), "-I", "-X", "utf8", "-c", protected_code], encoding="utf-8", env=environment()))
    constraints = ENV / "constraints.txt"
    constraints.write_text("\n".join(f"{n}=={v}" for n, v in sorted(versions.items())) + "\n", encoding="utf-8")
    return constraints


def plan(constraints):
    report = ENV / "pip-dry-run.json"
    cmd = [str(PYTHON), "-m", "pip", "install", "--dry-run", "--report", str(report),
           "--disable-pip-version-check", "--constraint", str(constraints), *requirements()]
    subprocess.run(cmd, check=True, env=environment())
    proposed = json.loads(report.read_text(encoding="utf-8"))["install"]
    forbidden = {"torch", "torchaudio", "torchvision", "deepspeed", "lightning"}
    bad = [p["metadata"]["name"] for p in proposed if p["metadata"]["name"].lower().replace("_", "-") in forbidden]
    if bad:
        raise RuntimeError(f"Refusing unexpected runtime/training package changes: {bad}")
    print(json.dumps({"planned": [{"name": p["metadata"]["name"], "version": p["metadata"]["version"]} for p in proposed]}, indent=2))


def install(constraints):
    report = ENV / "pip-dry-run.json"
    if not report.exists():
        raise RuntimeError("Run plan and inspect the report before installing.")
    proposed = json.loads(report.read_text(encoding="utf-8"))["install"]
    forbidden = {"torch", "torchaudio", "torchvision", "deepspeed", "lightning"}
    if any(p["metadata"]["name"].lower().replace("_", "-") in forbidden for p in proposed):
        raise RuntimeError("Dry-run contains forbidden runtime or training packages.")
    # Install exactly the reviewed artifact URLs and hashes, without another solve.
    # This also retains the local verified wheel used after a truncated download.
    pins = []
    for package in proposed:
        info = package["download_info"]
        digest = info.get("archive_info", {}).get("hashes", {}).get("sha256")
        if not digest:
            raise RuntimeError(f"Reviewed artifact has no SHA256: {info['url']}")
        pins.append(info["url"].split("#")[0] + "#sha256=" + digest)
    if pins:
        subprocess.run([str(PYTHON), "-m", "pip", "install", "--no-deps", "--disable-pip-version-check",
                        "--constraint", str(constraints), *pins], check=True, env=environment())
    unchanged()


def unchanged():
    before = json.loads((ENV / "product-metadata-before.json").read_text(encoding="utf-8"))
    after = base_inventory()
    (ENV / "product-metadata-after.json").write_text(json.dumps(after, indent=2), encoding="utf-8")
    if before != after:
        raise RuntimeError("Product environment package metadata changed during setup.")
    print("Product environment package metadata unchanged.")


def verify(*, check=False):
    code = r'''
import importlib, importlib.metadata as metadata, json, sys
modules = ["torch", "torchaudio", "transformers", "hydra", "omegaconf", "x_transformers", "einops", "audiotools", "wandb", "matplotlib", "tensorboard", "soxr", "soundfile", "tqdm"]
results = []
for name in modules:
    module = importlib.import_module(name)
    results.append({"module": name, "path": getattr(module, "__file__", None), "version": getattr(module, "__version__", None)})
from transformers.cache_utils import Cache, DynamicCache, EncoderDecoderCache, StaticCache
from transformers.modeling_attn_mask_utils import AttentionMaskConverter
from transformers import WhisperFeatureExtractor
from x_transformers.x_transformers import RotaryEmbedding, apply_rotary_pos_emb
from audiotools import AudioSignal
from torch.utils.tensorboard import SummaryWriter
from pathlib import Path
source = Path(sys.prefix).parent / "X-VC"
source_classes = []
if (source / "configs" / "xvc.yaml").is_file():
    sys.path.insert(0, str(source))
    from bins.infer_utils import run_stream_chunk_forward, precompute_conditions, load_xvc
    from hydra.utils import get_class
    from omegaconf import OmegaConf
    def inspect_targets(value):
        if isinstance(value, dict):
            if "_target_" in value:
                target = value["_target_"]
                klass = get_class(target)
                source_classes.append({"target": target, "module": klass.__module__})
            for child in value.values(): inspect_targets(child)
        elif isinstance(value, list):
            for child in value: inspect_targets(child)
    config = OmegaConf.to_container(OmegaConf.load(source / "configs" / "xvc.yaml"))
    inspect_targets(config["model"]["generator"])
print(json.dumps({"python": sys.executable, "prefix": sys.prefix, "modules": results, "private_apis": "imported", "source_classes": source_classes, "cuda_build": __import__("torch").version.cuda, "cuda_tensor_operations": False, "audio_devices_opened": False}, indent=2))
'''
    result = subprocess.run([str(PYTHON), "-I", "-B", "-X", "utf8", "-c", code], encoding='utf-8',
                            errors='replace', capture_output=True, env=environment())
    if check:
        if result.returncode:
            raise RuntimeError(result.stderr[-900:])
        return
    (ENV / "import-verification.stdout.txt").write_text(result.stdout, encoding="utf-8")
    (ENV / "import-verification.stderr.txt").write_text(result.stderr, encoding="utf-8")
    print(result.stdout)
    print(result.stderr, file=sys.stderr)
    unchanged()
    if result.returncode:
        raise RuntimeError(f"Import verification failed with exit code {result.returncode}")
    (ENV / "import-verification.json").write_text(result.stdout, encoding="utf-8")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=["plan", "install", "verify", "check"])
    action = parser.parse_args().action
    if action == "check":
        verify(check=True)
        sys.exit(0)
    constraints = prepare(new_plan=action == "plan")
    if action == "plan":
        plan(constraints)
    elif action == "install":
        install(constraints)
    else:
        verify()
