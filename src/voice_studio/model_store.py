"""Verified local model references; payloads are independent of the client install."""
from __future__ import annotations

import hashlib
import json
from dataclasses import replace
from pathlib import Path

from .domain import app_root, atomic_json, user_root


def digest(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def resolve_models(models, root=None):
    root = root or user_root()
    try:
        locations = json.loads((root / "model-locations.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        locations = {}
    if not isinstance(locations, dict):
        locations = {}
    result = []
    for model in models:
        weight = model.weights
        if model.sha256:
            bundled = app_root() / "data/models" / (model.sha256 + ".pth")
            cache = root / "models" / (model.sha256 + ".pth")
            source = locations.get(model.sha256)
            # Open build: every checkpoint shipped inside data/models is usable,
            # not only the two legacy free-tier slots.
            weight = (str(bundled) if bundled.is_file() else str(cache) if cache.is_file()
                      else source if isinstance(source, str) else None)
        result.append(replace(model, weights=weight))
    return result


def attach_directory(directory, models, root=None, progress=None):
    """Only register payloads present in the shipped, trusted catalog; never unpickle."""
    root = root or user_root()
    directory = Path(directory)
    if not directory.is_dir():
        raise ValueError("模型目录不存在")
    wanted = {m.sha256 for m in models if m.sha256}
    by_size = {m.size_bytes for m in models if m.sha256}
    found = {}
    rejected = 0
    paths = sorted(directory.glob("*.pth"))
    for i, path in enumerate(paths):
        if progress:
            progress(i, len(paths), path.name)
        if path.stat().st_size not in by_size:
            rejected += 1
            continue
        sha = digest(path)
        if sha in wanted:
            found.setdefault(sha, str(path.resolve()))
        else:
            rejected += 1
    try:
        locations = json.loads((root / "model-locations.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        locations = {}
    if not isinstance(locations, dict):
        locations = {}
    locations.update(found)
    atomic_json(root / "model-locations.json", locations)
    return {"files": len(paths), "unique": len(found), "models": sum(m.sha256 in found for m in models), "rejected": rejected}


def verify_model(model):
    from .personal_voices import is_personal, verify_personal_model
    if is_personal(model.id):
        return verify_personal_model(model)
    if model.sha256 and (Path(model.weights).stat().st_size != model.size_bytes or digest(Path(model.weights)) != model.sha256):
        raise ValueError("模型文件校验失败，请重新定位或下载；未加载该模型")
