"""Rebuild checkpoint-bound editorial evidence and original voice artwork.

Run with the existing application environment. No network, playback, microphone,
checkpoint deserialization or new dependencies are used. Acoustic estimates are
measurements of the referenced clip, never a listening or identity assessment.
"""
from __future__ import annotations

import argparse
import colorsys
from collections import Counter
import hashlib
from html import escape
import json
import math
import os
from pathlib import Path
import pickletools
import re
import sys
import wave
import zipfile


def write_json(path, value, *, indent=2):
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=indent) + "\n", encoding="utf-8")
    os.replace(temporary, path)


def checkpoint_labels(path):
    """Read only archive names and literal pickle opcodes, without unpickling."""
    with zipfile.ZipFile(path) as archive:
        member = next(name for name in archive.namelist() if name.endswith("/data.pkl"))
        if archive.getinfo(member).file_size > 4 * 1024 * 1024:
            raise ValueError("Checkpoint metadata exceeds the inspection bound")
        ops = list(pickletools.genops(archive.read(member)))
        fields = {}
        string_ops = {"BINUNICODE", "SHORT_BINUNICODE", "UNICODE"}
        for index, (op, arg, _) in enumerate(ops):
            if op.name in string_ops and arg in ("sr", "version"):
                following = [(item.name, value) for item, value, _ in ops[index + 1:index + 5]
                             if item.name not in {"BINPUT", "LONG_BINPUT", "MEMOIZE"}]
                if following and following[0][0] in string_ops:
                    fields[arg] = following[0][1]
        return dict(archive_root=member.split("/", 1)[0],
                    sample_rate=int(fields["sr"][:-1]) * 1000 if re.fullmatch(r"\d+k", fields.get("sr", "")) else None,
                    version=fields.get("version"))


def analyze_wav(path):
    import numpy as np
    from scipy.signal import find_peaks

    with wave.open(str(path), "rb") as stream:
        channels, width, rate, count = stream.getnchannels(), stream.getsampwidth(), stream.getframerate(), stream.getnframes()
        if width != 2 or count / rate > 60 or not 8000 <= rate <= 96000:
            raise ValueError("Analysis expects a bounded 16-bit PCM audition")
        samples = np.frombuffer(stream.readframes(count), dtype="<i2").astype(np.float64)
    samples = samples.reshape(-1, channels).mean(axis=1) / 32768
    frame_size, hop = 2 ** round(math.log2(rate * .046)), max(1, round(rate * .01))
    if len(samples) < frame_size:
        raise ValueError("Audition is too short for the analysis window")
    frames = np.lib.stride_tricks.sliding_window_view(samples, frame_size)[::hop]
    rms = np.sqrt(np.mean(frames ** 2, axis=1))
    active = rms > max(.003, float(np.max(rms)) * .10)
    centered = frames - frames.mean(axis=1, keepdims=True)
    windowed = centered * np.hanning(frame_size)
    spectrum = np.abs(np.fft.rfft(windowed, axis=1))
    frequency = np.fft.rfftfreq(frame_size, 1 / rate)
    centroid = np.sum(spectrum * frequency, axis=1) / np.maximum(spectrum.sum(axis=1), 1e-12)
    transformed = np.fft.rfft(windowed, n=frame_size * 2, axis=1)
    autocorrelation = np.fft.irfft(transformed * transformed.conj(), n=frame_size * 2, axis=1)[:, :frame_size]
    pitches = []
    low_lag, high_lag = int(rate / 600), min(int(rate / 60), frame_size - 2)
    for index in np.flatnonzero(active):
        row = autocorrelation[index]
        peaks, _ = find_peaks(row[low_lag:high_lag + 1])
        peaks = peaks + low_lag
        if not len(peaks) or row[0] <= 0:
            continue
        strengths = row[peaks] / row[0]
        best = float(np.max(strengths))
        if best < .5:
            continue
        lag = float(peaks[np.flatnonzero(strengths >= best * .95)[0]])
        integer_lag = int(lag)
        before, center, after = row[integer_lag - 1:integer_lag + 2]
        divisor = before - 2 * center + after
        if abs(divisor) > 1e-12:
            lag += float(.5 * (before - after) / divisor)
        pitches.append(rate / lag)
    envelope = [float(np.sqrt(np.mean(chunk ** 2))) for chunk in np.array_split(samples, 49)]
    peak_envelope = max(envelope) or 1
    result = dict(method="windowed_autocorrelation_v1", frame_samples=frame_size,
                  hop_samples=hop, f0_range_hz=[60, 600], periodicity_threshold=.5,
                  median_f0_hz=round(float(np.median(pitches)), 1) if pitches else None,
                  f0_p10_hz=round(float(np.quantile(pitches, .1)), 1) if pitches else None,
                  f0_p90_hz=round(float(np.quantile(pitches, .9)), 1) if pitches else None,
                  median_spectral_centroid_hz=round(float(np.median(centroid[active])), 1) if active.any() else None,
                  rms_dbfs=round(float(20 * np.log10(max(np.sqrt(np.mean(samples ** 2)), 1e-12))), 1),
                  peak_dbfs=round(float(20 * np.log10(max(np.max(np.abs(samples)), 1e-12))), 1),
                  estimated_periodic_frames=len(pitches), active_frames=int(active.sum()),
                  sample_rate=rate, channels=channels, duration_seconds=round(count / rate, 6),
                  clip_sha256=hashlib.sha256(path.read_bytes()).hexdigest(),
                  listening_review_completed=False, checkpoint_correspondence_verified=False,
                  limitations="基频估计可能有倍频/半频误差；统计只描述该试听，不证明人物、性别、年龄或模型来源。")
    return result, [round((value / peak_envelope) ** .6, 4) for value in envelope]


def sample_naming(model, analysis, *, enabled=False):
    """Name a measured sample without claiming a speaker's natural register."""
    original = next((alias for alias in [model["name"], *model["aliases"]]
                     if re.fullmatch(r"角色音色-\d{2}", alias)), None)
    f0 = analysis.get("median_f0_hz")
    if not original or not f0:
        return None
    nicknames = ("青弦", "晓漪", "竹音", "微澜", "清砚", "松序", "栖月", "浅川", "暖弦", "岚声",
                 "山岑", "远屿", "疏影", "墨染", "星弦", "溪语", "谷声", "云川", "晞光", "夜笛",
                 "雪弦", "白榆", "初霁", "风澈", "海汐", "晴禾")
    number = int(original.rsplit("-", 1)[1])
    if not 1 <= number <= len(nicknames):
        return None
    register = "低音区" if f0 < 165 else "中音区" if f0 < 260 else "高音区"
    label = "样本" + register + "-" + nicknames[number - 1]
    if not enabled and model["name"] != label:
        return None
    if enabled:
        model["aliases"] = list(dict.fromkeys([*model["aliases"], model["name"], model["subtitle"], original, label]))
        model["name"] = label
        model["subtitle"] = f"合成样本估计基频 {f0:g} Hz · 待听辨"
    return dict(original_name=original, display_name=label, median_f0_hz=f0,
                method="Measured sample register plus original editorial nickname",
                register_thresholds_hz=dict(low_below=165, high_from=260),
                nickname_is_editorial_alias=True, listening_review_completed=False,
                rationale="音区只按当前同一 SAPI 参考、音调 0 的输出片段估计值分组，阈值是编辑分组约定；原创昵称用于区分条目，不暗示原人物、性别、年龄或作者。RVC 输出受输入音高影响，不代表说话人的固有音域。")


def artwork_svg(model, ordinal, analysis, envelope):
    """Original instrument-like geometry; no borrowed character or portrait."""
    seed = int(model["sha256"][:12], 16)
    measured = bool(analysis)
    f0 = analysis.get("median_f0_hz") if measured else None
    hue = 154 - 78 * min(1, max(0, ((f0 or 180) - 90) / 230)) if measured else 112
    r, g, b = colorsys.hls_to_rgb(hue / 360, .70 if measured else .53, .68 if measured else .15)
    accent = "#%02x%02x%02x" % (int(r * 255), int(g * 255), int(b * 255))
    if not envelope:
        import math
        envelope = [.18 + .22 * abs(math.sin(index * .32 + seed % 9)) for index in range(49)]
    bars = []
    for index, amplitude in enumerate(envelope):
        height = 18 + amplitude * (210 if measured else 95)
        bars.append(f'<rect x="{79 + index * 10}" y="{320 - height / 2:.2f}" width="4" height="{height:.2f}" rx="2" opacity="{.4 + amplitude * .58:.3f}"/>')
    status = "ACOUSTIC STUDY" if measured else "AWAITING AUDITION"
    chinese = "片段声学图 · 待听辨复核" if measured else "原创占位图 · 待试听复核"
    title = escape(model["name"] + " · " + chinese)
    return f'''<svg xmlns="http://www.w3.org/2000/svg" width="640" height="640" viewBox="0 0 640 640" role="img" aria-labelledby="title desc">
<title id="title">{title}</title><desc id="desc">声渡 原创参数化图形。{'波形高度来自当前试听的均方根包络，色彩来自估计基频。' if measured else '该音色缺少可核对试听，图形不表示真实声纹。'}不是人物肖像，也不证明声音身份或来源。</desc>
<defs><radialGradient id="glow"><stop stop-color="{accent}" stop-opacity=".11"/><stop offset="1" stop-color="{accent}" stop-opacity="0"/></radialGradient><linearGradient id="surface" x2="1" y2="1"><stop stop-color="#202925"/><stop offset="1" stop-color="#111716"/></linearGradient><pattern id="grid" width="32" height="32" patternUnits="userSpaceOnUse"><path d="M32 0H0V32" fill="none" stroke="#8fa295" stroke-opacity=".055"/></pattern></defs>
<rect width="640" height="640" fill="url(#surface)"/><rect width="640" height="640" fill="url(#grid)"/>
<circle cx="320" cy="310" r="295" fill="url(#glow)"/>
<g fill="none" stroke="{accent}"><circle cx="320" cy="320" r="205" stroke-opacity=".11"/><circle cx="320" cy="320" r="177" stroke-opacity=".21"/><circle cx="320" cy="320" r="151" stroke-opacity=".10"/>
<path d="M115 320A205 205 0 0 1 320 115" stroke-width="2" stroke-opacity=".6"/><path d="M525 320A205 205 0 0 1 320 525" stroke-width="2" stroke-opacity=".32"/>
<path d="M320 96v24m0 400v24M96 320h24m400 0h24" stroke-opacity=".5"/>
<circle cx="320" cy="320" r="226" stroke-opacity=".16" stroke-dasharray="1 14"/>
</g><path d="M72 320H568" stroke="{accent}" stroke-opacity=".12"/>
<g fill="{accent}">{''.join(bars)}</g>
<g font-family="Segoe UI, Microsoft YaHei, sans-serif"><text x="48" y="61" fill="#a4ada6" font-size="12" letter-spacing="3">VOXMOD / VOICE STUDY</text><text x="590" y="62" text-anchor="end" fill="{accent}" font-size="14" letter-spacing="2">{ordinal:02d}</text>
<text x="48" y="566" fill="{accent}" font-size="12" letter-spacing="2">{status}</text><text x="48" y="593" fill="#8c9a90" font-size="13">{chinese}</text></g>
</svg>'''


def write_inventory(root, document):
    inventory, voices = document["inventory"], document["voices"]
    generated = sum(row["preview_origin"] == "local_synthetic_reference_conversion" for row in voices)
    existing = sum(row["preview_origin"] == "existing_catalog_reference" for row in voices)
    lines = ["# 音色与素材盘点", "", "日期：2026-12-20。仅核对本地文件与模型元数据；没有上传音频或作出人物身份判断。", "",
             f"当前目录 **{len(voices)} 项**，本地权重 **{inventory['model_file_count']} 份**，原创 SVG **{len(voices)} 张**。",
             f"已分析现有试听 {existing} 项，本机合成参考转换试听 {generated} 项；缺少试听 {inventory['missing_previews']} 项。",
             f"试听文件共 {inventory['total_preview_count']} 份，其中原有 {inventory['original_preview_count']} 份、新生成 {inventory['generated_preview_count']} 份。原头像 {inventory['original_avatar_count']} 份。",
             f"未引用试听 {len(inventory['orphan_previews'])} 份、原头像 {len(inventory['orphan_avatars'])} 份，全部保留；完整文件名见 `data/voice-metadata.json` 的 inventory。", "",
             "## 已完成与待复核", "",
             "- 稳定 ID、权重文件名和摘要保持不变；显示名保留原目录线索。已经撤回按合成参考音高推导的 26 个样本昵称，待真实听辨后再命名。",
             "- 规范分类来自现有 gender/category 声明，不代表新的听辨判断。角色模型版本与采样率已按实际检查点元数据修正。",
             "- 原检查点 ZIP 根标签只是一条来源线索，不能证明人物、作者、上游网址或许可；65 项作者/上游网址仍未记录。",
             "- 新配图为原创参数化 SVG，按 MIT 提供；并非人物/角色肖像。色彩和波形采用片段声学统计，不是真实身份或生物声纹证明。",
             "- 所有片段均尚未进行人工听辨；现有试听与检查点的历史对应关系尚未独立核验。缺少对应试听的条目明确禁用试听按钮，不随机分配其他文件。",
             "- 65 份未经听辨的 SAPI 合成参考转换已从产品试听撤下，文件和推理报告仅作诊断留档。它们不代表模型自然听感；同一输入音高会影响输出。", "",
             "## 可复现流程", "", "使用已有 `.venv`，无需下载新依赖：", "",
             "```powershell", ".venv\\Scripts\\python.exe scripts\\prepare_voice_assets.py --correct-catalog",
             ".venv\\Scripts\\python.exe -m unittest discover -s tests -p test_voice_metadata.py -v", "```", "",
             "生成器只生成待审核文件，禁止直接挂接到产品音色库。原文件不覆盖、不删除。上一批默认参考由本机 Windows SAPI 慧慧离线合成，没有麦克风采集、设备播放或网络请求。",
             "参考 WAV 在 `docs/voice-inventory-reference.wav`；逐模型输入/输出摘要、参数与结果见 `docs/voice-inventory-generated-previews.json`。使用自备参考可传 `--input <local.wav>`，不会伪称为 SAPI 来源。",
             "参考与模型的再分发许可并未因生成成功而得到确认。源代码许可、音色权重、参考/试听与原创图形分别记录。", "",
             "这些对应关系描述当前随源码提供的目录。应用若载入既有、有效的已签名目录缓存，可能继续使用缓存指定的旧试听；这里没有更改目录验证或覆盖发布者显式撤回的 preview=None。应在实际客户端所选目录上分别核对，不能把本清单当作所有缓存的播放保证。", "",
             "## 声学方法与边界", "",
             "采用 Hann 窗自相关估计 60–600 Hz 基频，仅保留活跃且周期性得分达到阈值的帧；另外计算活跃帧频谱重心、RMS 和峰值。包络来自整段试听的 49 个 RMS 分段。",
             "基频可能存在倍频/半频误差，频谱重心受参考文本、发音和录制条件影响。数值描述当前片段，不能替代听辨或授权证据。", "",
             "## 逐项对应", "", "| 音色 / 稳定 ID | 原检查点标签（未核实身份） | 分类 | 试听状态 | 估计基频中位数 |",
             "| --- | --- | --- | --- | --- |"]
    for row in voices:
        f0 = row["acoustic_analysis"].get("median_f0_hz")
        frequency = f"{f0:g} Hz" if f0 is not None else "—"
        state = "本机合成 · 待听辨" if row["preview_origin"] == "local_synthetic_reference_conversion" else "现有试听 · 待核对" if row["acoustic_analysis"] else "缺少试听"
        lines.append(f'| {row["display_name"]}<br>`{row["id"]}` | `{row["source_name"]}` | {row["category"]} | {state} | {frequency} |')
    lines.extend(["", "## 后续听辨与来源补录", "",
                  "逐项试听后填写人耳可确认的声线描述、听辨者与日期，再将拟定昵称作为显示别名；先核实具体作者、原模型页面和许可证据，再补来源链接。不要用统计值或 ZIP 标签替代这些确认。", ""])
    (root / "docs").mkdir(exist_ok=True)
    (root / "docs/voice-inventory.md").write_text("\n".join(lines), encoding="utf-8")


def prepare(root, correct_catalog=False, name_samples=False):
    data = root / "data"
    catalog_path = data / "catalog.json"
    catalog = json.loads(catalog_path.read_text(encoding="utf-8"))
    voices, corrections = [], []
    previous_path = data / "voice-metadata.json"
    if previous_path.exists():
        previous = json.loads(previous_path.read_text(encoding="utf-8"))
        corrections = previous.get("inventory", {}).get("catalog_corrections", [])
    generated_path = root / "docs/voice-inventory-generated-previews.json"
    generation = json.loads(generated_path.read_text(encoding="utf-8")) if generated_path.exists() else {}
    generated_rows = {(row["id"], row["sha256"], row.get("preview")): row for row in generation.get("rows", [])
                      if row.get("status") == "rendered"}
    initial_corrections = len(corrections)
    art_root = data / "voice-art"
    art_root.mkdir(exist_ok=True)
    for ordinal, model in enumerate(catalog["models"], 1):
        labels = checkpoint_labels(data / "models" / model["filename"])
        for key in ("version", "sample_rate"):
            actual = labels.get(key)
            if actual is not None and actual != model[key]:
                corrections.append(dict(id=model["id"], field=key, previous=model[key], corrected=actual,
                                        evidence="checkpoint data.pkl literal metadata, inspected without deserialization"))
                if correct_catalog:
                    model[key] = actual
        category = "角色" if model["gender"] == "cute" or model["category"] == "角色" else {"male": "男声", "female": "女声"}.get(model["gender"], "特色")
        if model["category"] != category:
            corrections.append(dict(id=model["id"], field="category", previous=model["category"], corrected=category,
                                    evidence="normalize existing gender/category declarations; not a new listening judgment"))
            if correct_catalog:
                model["category"] = category
        preview = data / "previews" / model["preview"] if model.get("preview") else None
        analysis, envelope = analyze_wav(preview) if preview and preview.is_file() else ({}, [])
        generated = generated_rows.get((model["id"], model["sha256"], model.get("preview")))
        if not (generated and analysis and generated.get("output_sha256") == analysis["clip_sha256"]):
            generated = None
        if generated:
            analysis["checkpoint_correspondence_verified"] = True
        old_name, old_subtitle = model["name"], model["subtitle"]
        naming = sample_naming(model, analysis, enabled=name_samples) if generated else None
        for key, previous_value in (("name", old_name), ("subtitle", old_subtitle)):
            if model[key] != previous_value:
                corrections.append(dict(id=model["id"], field=key, previous=previous_value, corrected=model[key],
                                        evidence="Measured synthetic-reference sample; neutral sample label and editorial alias, human listening pending"))
        traits = []
        if analysis:
            if analysis["median_f0_hz"]:
                traits.append(f'估计基频 {analysis["median_f0_hz"]:g} Hz')
            traits.append(f'频谱重心 {analysis["median_spectral_centroid_hz"]:g} Hz')
            description = (f'本机合成试听 {analysis["duration_seconds"]:g} 秒，同一合成参考输入、音调 0。用于比较，待听辨复核。'
                           if generated else f'现有试听 {analysis["duration_seconds"]:g} 秒，单声道。声学统计仅描述该片段，尚未听辨核对。')
        else:
            description = "本机已有音色权重；尚无对应试听。保留原名线索，待生成样本后复核声线描述。"
        art = "voice-art/" + model["id"] + ".svg"
        (data / art).write_text(artwork_svg(model, ordinal, analysis, envelope), encoding="utf-8")
        voices.append(dict(id=model["id"], sha256=model["sha256"], display_name=model["name"],
                           aliases=list(dict.fromkeys(model["aliases"])), category=category,
                           source_name=labels["archive_root"], source_name_evidence="Original checkpoint ZIP root label; speaker identity unverified",
                           source_url="", author="", license="未记录", source_status="unverified",
                           review_status="generated_awaiting_listening" if generated else "acoustic_analysis_only" if analysis else "awaiting_preview",
                           review_label="本机合成试听 · 待听辨" if generated else "声学统计完成 · 待听辨" if analysis else "待生成试听 · 待复核",
                           traits=traits, description=description, acoustic_analysis=analysis,
                           editorial_naming=naming,
                           preview=model.get("preview"),
                           preview_origin="local_synthetic_reference_conversion" if generated else "existing_catalog_reference" if analysis else "unavailable",
                           preview_generation=dict(report="docs/voice-inventory-generated-previews.json", reference=generation.get("reference"),
                                                   settings=generation.get("settings"), result=generated) if generated else None,
                           preview_evidence="Exact checkpoint digest and rendered output digest recorded by the existing local engine" if generated else "Existing catalog file reference; model-to-clip correspondence not independently verified" if analysis else "No stable-ID filename candidate exists",
                           artwork=art, artwork_status="acoustic_interpretation" if analysis else "placeholder",
                           artwork_provenance=dict(creator="SonaFerry project contributors", method="Original parameterized SVG geometry generated by scripts/prepare_voice_assets.py",
                                                   license="MIT", portrait=False, copied_character_art=False,
                                                   input_evidence="Referenced clip RMS envelope and estimated F0" if analysis else "Stable ID; visibly marked unreviewed placeholder"),
                           checkpoint_metadata=labels))
    if correct_catalog or name_samples:
        if name_samples:
            catalog["naming_revision"] = max(3, catalog.get("naming_revision", 0))
        write_json(catalog_path, catalog, indent=1)
    referenced_previews = {m["preview"] for m in catalog["models"] if m.get("preview")}
    referenced_avatars = {m["avatar"] for m in catalog["models"] if m.get("avatar")}
    orphan_previews = sorted(p.name for p in (data / "previews").glob("*.wav") if p.name not in referenced_previews)
    orphan_avatars = sorted(p.name for p in (data / "avatars").glob("*.webp") if p.name not in referenced_avatars)
    total_previews = len(list((data / "previews").glob("*.wav")))
    referenced_generated_previews = sum(v["preview_origin"] == "local_synthetic_reference_conversion" for v in voices)
    generated_names = {model["id"] + "-local-review.wav" for model in catalog["models"]}
    generated_previews = sum((data / "previews" / name).is_file() for name in generated_names)
    retained_media = {}
    for folder, suffix in (("previews", "*.wav"), ("avatars", "*.webp")):
        retained_media[folder] = [dict(file=path.name, size_bytes=path.stat().st_size,
                                     sha256=hashlib.sha256(path.read_bytes()).hexdigest())
                                  for path in sorted((data / folder).glob(suffix))
                                  if folder != "previews" or path.name not in generated_names]
    inventory = dict(catalog_count=len(voices), model_file_count=len(list((data / "models").glob("*.pth"))),
                     referenced_previews=len(referenced_previews), missing_previews=sum(not v["acoustic_analysis"] for v in voices),
                     original_avatar_count=len(list((data / "avatars").glob("*.webp"))),
                     total_preview_count=total_previews, generated_preview_count=generated_previews,
                     referenced_generated_preview_count=referenced_generated_previews,
                     original_preview_count=len(retained_media["previews"]), retained_original_media=retained_media,
                     category_counts=dict(Counter(v["category"] for v in voices)),
                     orphan_previews=orphan_previews, orphan_avatars=orphan_avatars,
                     orphan_media_action="Retained; never automatically reassigned or deleted",
                     catalog_corrections=corrections)
    document = dict(schema_version=1, generated_on="2026-12-20", generator="scripts/prepare_voice_assets.py",
                    evidence_scope="Local files only; no listening review, network attribution lookup or speaker identification",
                    voices=voices, inventory=inventory)
    write_json(data / "voice-metadata.json", document)
    write_inventory(root, document)
    print(json.dumps(dict(voices=len(voices), analyzed=sum(bool(v["acoustic_analysis"]) for v in voices),
                         artwork=len(voices), new_catalog_corrections=len(corrections) - initial_corrections,
                         catalog_correction_history=len(corrections),
                         orphan_previews=len(orphan_previews), orphan_avatars=len(orphan_avatars)), ensure_ascii=False))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument("--correct-catalog", action="store_true", help="Apply evidence-backed checkpoint metadata/category corrections")
    parser.add_argument("--name-samples", action="store_true", help="Give generic role entries neutral measured-sample labels, preserving original aliases")
    arguments = parser.parse_args()
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    prepare(arguments.root.resolve(), arguments.correct_catalog, arguments.name_samples)
