"""Display-only voice evidence, bound to both stable ID and checkpoint digest.

This module intentionally has no inference or third-party audio dependencies.  A
catalog nickname, archive label or acoustic statistic does not establish a
speaker's identity, a model author or a distribution license.
"""
from __future__ import annotations

from functools import lru_cache
import json
from pathlib import Path
import re
import wave

from .domain import app_root


def _strings(value):
    return [item for item in value if isinstance(item, str) and item.strip()] if isinstance(value, (list, tuple)) else []


def _stamp(path):
    try:
        info = path.stat()
        return info.st_mtime_ns, info.st_size
    except OSError:
        return 0, 0


@lru_cache(maxsize=8)
def _read_rows(path, stamp):
    if not stamp[1] or stamp[1] > 4 * 1024 * 1024:
        return {}
    try:
        document = json.loads(Path(path).read_text(encoding="utf-8"))
        if document.get("schema_version") != 1 or not isinstance(document.get("voices"), list):
            return {}
        rows = {}
        for row in document["voices"]:
            if isinstance(row, dict) and isinstance(row.get("id"), str) and isinstance(row.get("sha256"), str):
                key = row["id"], row["sha256"]
                # Ambiguous editorial evidence is never attached to a voice.
                rows[key] = None if key in rows else row
        return rows
    except (OSError, ValueError, AttributeError, TypeError):
        return {}


def _local_file(root, relative, *, basename=False):
    if not isinstance(relative, str) or not relative:
        return None
    if basename and ("/" in relative or "\\" in relative):
        return None
    try:
        candidate = root / relative
        if candidate.is_file() and candidate.resolve().is_relative_to(root.resolve()):
            return candidate
    except (OSError, ValueError):
        pass
    return None


@lru_cache(maxsize=256)
def _wav_duration(path, stamp):
    try:
        with wave.open(path, "rb") as stream:
            frames, rate = stream.getnframes(), stream.getframerate()
            return round(frames / rate, 6) if frames and rate else 0
    except (OSError, wave.Error, EOFError, ZeroDivisionError):
        return 0


def voice_details(model, *, data_root=None) -> dict:
    """Return safe UI fields; optional data_root supports isolated validation.

    Availability always describes the catalog's actual local WAV.  An editorial
    row cannot silently substitute another preview or change model identity.
    """
    root = Path(data_root) if data_root is not None else app_root() / "data"
    path = root / "voice-metadata.json"
    row = _read_rows(str(path), _stamp(path)).get((model.id, getattr(model, "sha256", None))) or {}
    gender = getattr(model, "gender", "")
    category = "角色" if gender == "cute" or getattr(model, "category", "") == "角色" else {
        "male": "男声", "female": "女声"}.get(gender, "特色")
    aliases = list(dict.fromkeys(_strings(getattr(model, "aliases", ())) + _strings(row.get("aliases"))))
    source_name = row.get("source_name") if isinstance(row.get("source_name"), str) else ""
    if source_name and source_name not in aliases:
        aliases.append(source_name)
    artwork = row.get("artwork", "")
    if not (isinstance(artwork, str) and re.fullmatch(r"voice-art/[a-z0-9_-]{1,80}\.svg", artwork)
            and _local_file(root, artwork)):
        artwork = ""
    preview = _local_file(root / "previews", getattr(model, "preview", None), basename=True)
    duration = _wav_duration(str(preview), _stamp(preview)) if preview else 0
    text = lambda key, default="": row.get(key) if isinstance(row.get(key), str) else default
    details = dict(category=category, aliases=aliases, traits=_strings(row.get("traits")),
                source_name=source_name, source_url=text("source_url"), author=text("author"),
                license=text("license", "未记录"), source_status=text("source_status", "unverified"),
                source_note=text("source_name_evidence"), preview_origin=text("preview_origin", "unavailable"),
                review_status=text("review_status", "awaiting_review"),
                review_label=text("review_label", "资料待复核"),
                artwork="../" + artwork if artwork else "",
                artwork_status=text("artwork_status", "placeholder"),
                preview_available=bool(duration), preview_duration=duration,
                description=text("description", getattr(model, "description", "")),
                acoustic_analysis=dict(row["acoustic_analysis"]) if isinstance(row.get("acoustic_analysis"), dict) else {})
    if row.get("preview") and row["preview"] != getattr(model, "preview", None):
        # An older valid signed catalogue can still select a retained legacy
        # clip (or explicitly withdraw it). Evidence about the bundled audition
        # must never be presented as a measurement of that different clip.
        details.update(traits=[], acoustic_analysis={},
                       preview_origin="catalog_preview_unverified" if duration else "unavailable",
                       review_status="catalog_preview_awaiting_review",
                       review_label="当前试听待核对" if duration else "当前目录无可用试听",
                       description="当前试听与已整理样本不同，声学描述待核对。" if duration else "当前目录未提供对应试听。")
    return details
