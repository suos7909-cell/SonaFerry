"""Summarize numerical voice audit evidence; never score naturalness."""
from __future__ import annotations

import csv
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
AUDIT = ROOT / 'docs/verification/all-voices-cuda13'
NUOMI = 'rvc_1e06a35d8669464f72e4'


def main():
    report = json.loads((AUDIT / 'report.json').read_text(encoding='utf-8'))
    rows = report['cases']
    baselines = {label: next(x for x in rows if x['model_id'] == model_id and x['case'] == label)
        for label, model_id in [('male_reference', 'free_male'), ('nuomi_reference', NUOMI)]}
    findings = []
    for row in rows:
        flags = []
        env, signal = row['aligned_envelope'], row['output_artifacts']
        if signal['hard_clip_fraction']:
            flags.append('hard_clipping')
        if row['recovery']['invalid_render_blocks']:
            flags.append('invalid_render')
        if signal['rms_dbfs'] < -65:
            flags.append('very_low_output_level')
        if env['output_silent_fraction_on_active_reference'] is not None and env['output_silent_fraction_on_active_reference'] > .10:
            flags.append('low_output_during_active_reference')
        if row['completed_timing_summary']['p95_ms'] >= 200:
            flags.append('p95_exceeds_200ms_budget')
        if row['decoder_near_full_scale_fraction'] > .02 or row['output_levels']['limiter_reduction_db'] > 6:
            flags.append('decoder_level_requires_frequent_or_deep_limiting')
        base = baselines.get(row['case'])
        deltas = {}
        if base:
            b = base['aligned_envelope']
            quiet, base_quiet = env['output_rms_on_quiet_reference_dbfs'], b['output_rms_on_quiet_reference_dbfs']
            if quiet is not None and base_quiet is not None:
                deltas['quiet_reference_output_db_vs_default'] = quiet - base_quiet
                normalized_delta = env['quiet_to_active_output_db'] - b['quiet_to_active_output_db']
                deltas['quiet_to_active_output_db_vs_default'] = normalized_delta
                if (env['quiet_reference_frames'] >= 10 and quiet > max(-55, base_quiet + 12)
                        and normalized_delta > 6):
                    flags.append('quiet_reference_output_above_default_review_threshold')
            ratio = signal['boundary_jump_to_control_p95']
            if ratio > max(3, base['output_artifacts']['boundary_jump_to_control_p95'] * 2.5):
                flags.append('boundary_statistic_outlier')
            deltas['rms_db_vs_default'] = signal['rms_dbfs'] - base['output_artifacts']['rms_dbfs']
        findings.append(dict(model_id=row['model_id'], case=row['case'], output=row['output'],
            review_flags=flags, comparisons_to_runtime_default=deltas,
            p95_ms=row['completed_timing_summary']['p95_ms'],
            max_ms=row['completed_timing_summary']['max_ms'],
            quiet_reference_output_dbfs=env['output_rms_on_quiet_reference_dbfs'],
            quiet_to_active_output_db=env['quiet_to_active_output_db'],
            silent_active_fraction=env['output_silent_fraction_on_active_reference'],
            boundary_to_control_ratio=signal['boundary_jump_to_control_p95'],
            limiter_reduction_db=row['output_levels']['limiter_reduction_db'],
            estimated_f0_hz=row['output_acoustic']['median_f0_hz'],
            actual_rmvpe_f0_p10_p50_p90=row['actual_rmvpe_f0']['positive_p10_p50_p90_hz'],
            subjective_naturalness_certified=False))
    controls = []
    for path in sorted((AUDIT / 'controls').glob('*/report.json')):
        item = json.loads(path.read_text(encoding='utf-8'))
        for row in item['cases']:
            primary = next(x for x in rows if x['model_id'] == item['model_id'] and x['case'] == row['case'])
            controls.append(dict(model_id=item['model_id'], case=row['case'],
                control_output=row['output'], primary_output=primary['output'],
                context_control=item['context_seconds'], context_primary=1.5,
                diagnostic_ablation=item.get('ablation', 'full'),
                control_articulation=row['articulation_enabled'], primary_articulation=primary['articulation_enabled'],
                control_content_gain_min=row['content_gain_min'], primary_content_gain_min=primary['content_gain_min'],
                control_envelope=row['aligned_envelope'], primary_envelope=primary['aligned_envelope'],
                control_artifacts=row['output_artifacts'], primary_artifacts=primary['output_artifacts'],
                control_limiter=row['output_levels'], primary_limiter=primary['output_levels'],
                control_f0=row['output_acoustic']['median_f0_hz'],
                primary_f0=primary['output_acoustic']['median_f0_hz'], listening_review_completed=False))
    summary = dict(schema_version=1, audit_status=report['status'],
        models_completed=sum(x['status'] == 'complete' for x in report['model_runs']),
        cases_completed=len(rows), failed_models=[x for x in report['model_runs'] if x['status'] != 'complete'],
        hard_clipped_cases=sum(x['output_artifacts']['hard_clip_fraction'] > 0 for x in rows),
        invalid_render_cases=sum(x['recovery']['invalid_render_blocks'] > 0 for x in rows),
        cases_over_p95_budget=sum(x['completed_timing_summary']['p95_ms'] >= 200 for x in rows),
        maximum_completed_block_ms=max(x['completed_timing_summary']['max_ms'] for x in rows),
        maximum_case_p95_ms=max(x['completed_timing_summary']['p95_ms'] for x in rows),
        asset_hashes_unchanged=report.get('asset_hashes_unchanged'),
        modified_asset_paths=report.get('modified_asset_paths'),
        subjective_naturalness_certified=False, listening_review_completed=False,
        review_thresholds=dict(quiet_reference='> max(-55 dBFS, matched default +12 dB), normalized quiet/active delta >6 dB, >=10 quiet frames',
            active_dropout='>10% active reference frames with output RMS <=-60 dBFS',
            boundary='ratio >max(3, 2.5*matched default); statistical outlier, not a proven audible click',
            limiter='decoder >=.999 for >2% samples or gain reduction >6 dB'),
        findings=findings, controlled_comparisons=controls)
    model_summaries = []
    for run in report['model_runs']:
        model_id = run['model_id']
        cases = [x for x in findings if x['model_id'] == model_id]
        source = next((x for x in rows if x['model_id'] == model_id), {})
        detail_path = AUDIT / 'models' / model_id / 'report.json'
        detail = json.loads(detail_path.read_text(encoding='utf-8')) if detail_path.is_file() else {}
        review = run['status'] != 'complete' or any(x['review_flags'] for x in cases)
        model_summaries.append(dict(model_id=model_id, display_name=source.get('display_name', model_id),
            automatic_signal_status='需复核' if review else '自动信号检查通过',
            runtime_status=run['status'], case_count=len(cases),
            actual_version=detail.get('actual_version'), actual_sample_rate=detail.get('actual_sample_rate'),
            uses_f0=detail.get('uses_f0'), catalog_version=detail.get('catalog_version'),
            catalog_sample_rate=detail.get('catalog_sample_rate'),
            review_flags=sorted({flag for item in cases for flag in item['review_flags']}),
            maximum_case_p95_ms=max((x['p95_ms'] for x in cases), default=None),
            subjective_naturalness_certified=False, listening_review_completed=False))
    summary['models'] = model_summaries
    summary['models_needing_signal_review'] = sum(x['automatic_signal_status'] == '需复核' for x in model_summaries)
    summary['models_passing_automatic_signal_checks'] = len(model_summaries) - summary['models_needing_signal_review']
    summary['diagnostic_control_cases_completed'] = len(controls)
    isolated_findings = []
    for model_id in sorted({x['model_id'] for x in controls}):
        selected = [x for x in controls if x['model_id'] == model_id]
        by_condition = {(x['context_control'], x['diagnostic_ablation']): x for x in selected}
        if not all(key in by_condition for key in
                   [(0.5, 'full'), (1.5, 'calibration_off'), (1.5, 'contour_off')]):
            continue
        short = by_condition[(0.5, 'full')]
        uncalibrated = by_condition[(1.5, 'calibration_off')]
        no_contour = by_condition[(1.5, 'contour_off')]
        quiet_key = 'output_rms_on_quiet_reference_dbfs'
        isolated_findings.append(dict(model_id=model_id, case=short['case'],
            contour_off_minus_primary_quiet_db=no_contour['control_envelope'][quiet_key] - no_contour['primary_envelope'][quiet_key],
            calibration_off_minus_contour_off_quiet_db=uncalibrated['control_envelope'][quiet_key] - no_contour['control_envelope'][quiet_key],
            short_minus_long_uncalibrated_quiet_db=short['control_envelope'][quiet_key] - uncalibrated['control_envelope'][quiet_key],
            interpretation='In these two references the measured quiet residual persists without contour/content calibration; 1.5 s context has lower quiet energy than .5 s. This does not locate a perceptual robotic-voice cause or prove naturalness.',
            production_changes_applied=False, listening_review_completed=False))
    summary['isolated_control_findings'] = isolated_findings
    pitch_path = AUDIT / 'pitch-recheck.json'
    pitch_recheck = json.loads(pitch_path.read_text(encoding='utf-8')) if pitch_path.is_file() else None
    if pitch_recheck:
        summary['independent_pitch_recheck'] = pitch_recheck
    (AUDIT / 'analysis.json').write_text(json.dumps(summary, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    with (AUDIT / 'cases.csv').open('w', encoding='utf-8-sig', newline='') as stream:
        writer = csv.DictWriter(stream, fieldnames=['model_id', 'case', 'p95_ms', 'max_ms',
            'estimated_f0_hz', 'quiet_reference_output_dbfs', 'quiet_to_active_output_db',
            'silent_active_fraction', 'boundary_to_control_ratio', 'limiter_reduction_db',
            'review_flags', 'output'])
        writer.writeheader()
        for item in findings:
            writer.writerow({k: ';'.join(item[k]) if k == 'review_flags' else item[k]
                             for k in writer.fieldnames})
    text = [
        '# 65 音色 CUDA13 逐项验证', '',
        '所有原模型、原试听均不由本脚本修改；只在独立验证目录生成素材。**自动信号检查通过不等于自然度通过：所有音色均未完成主观听辨认证。**', '',
        f"当前执行状态：{report['status']}；{summary['models_completed']}/65 模型，{len(rows)}/132 例。自动信号检查通过 {summary['models_passing_automatic_signal_checks']} 款，需复核 {summary['models_needing_signal_review']} 款。", '',
        '使用原版认可的 free_male-preview4.wav 与 rvc_1e06a35d8669464f72e4-preview4.wav；真人录制出处仍未知，不把文件名或用户认可当成来源证明。没有使用 SAPI、打开音频设备、播放或上传。', '',
        '每个模型分别转换两参考，固定 pitch=0、CUDA13、全网络 FP32/IEEE、1.5 秒历史、200 ms 块、40 ms 交叠、RMVPE及原有保护路径；两个默认另有 +12/−12 跨音区案例。比较输出不绑定目录、不覆盖原文件。', '',
        f"已测输出：硬削波 {summary['hard_clipped_cases']} 例，无效渲染 {summary['invalid_render_cases']} 例，P95 超过 200 ms 预算 {summary['cases_over_p95_budget']} 例；最大单块 {summary['maximum_completed_block_ms']:.3f} ms，最大案例 P95 {summary['maximum_case_p95_ms']:.3f} ms。这不是物理端到端延迟或持续实时认证。", '',
        f"catalog.json、data/models/*.pth、data/previews/*.wav 的前后逐文件 SHA-256 相同：{summary['asset_hashes_unchanged']}。范围不包括头像、索引或其他项目文件；索引/头像也未被本脚本写入。完整清单在 assets-before.json 与 assets-after.json。", '',
        '需复核阈值只是挑选复听样本：较默认高的静段能量同时扣除活动音量差；活动段输出过低；边界/邻近对照异常；频繁/深度限幅；运行或预算异常。它们不是自然度分数，较高边界统计不能单独证明可听爆音。', '',
        '| 原音色名称 | 自动信号状态 | 最慢案例 P95（ms） | 独立验证素材 |',
        '| --- | --- | ---: | --- |',
    ]
    for model in model_summaries:
        model_id = model['model_id']
        name = model['display_name'].replace('|', '\\|')
        p95 = f"{model['maximum_case_p95_ms']:.2f}" if model['maximum_case_p95_ms'] is not None else '—'
        media = f'[男参考](models/{model_id}/male_reference.wav) · [Nuomi参考](models/{model_id}/nuomi_reference.wav) · [参数](models/{model_id}/report.json)'
        text.append(f"| {name} | {model['automatic_signal_status']} | {p95} | {media} |")
    text += ['', '原名、ID、权重与试听均保留。详细的 132 例数字在 cases.csv，实际网络参数/设备/精度、逐块计时、F0、输入静段与输出对齐结果、检查点/输出摘要见 report.json 和每模型 report.json。', '',
             '所有模型使用独立子进程（90 秒上限）串行运行；每例 8 个原参考块预热后清空历史。实际模型版本/采样率来自加载后的检查点，和原目录声明分别记录，不擅自修写原目录。', '',
             f'另有 {len(controls)} 例控制实验，只改变隔离测试对象的历史/既有校准/contour 条件，不改变生产引擎、设置或模型；结果见 analysis.json 的 controlled_comparisons。未批准其中任何输出为产品试听。', '',
             '最强两项静段异常的消融结果（正值表示旁路或缩短后静段能量增加）：', '',
             '| 模型 ID | 仅旁路 contour，dB | 再旁路内容校准，dB | 无二者时 .5s 相对 1.5s，dB |',
             '| --- | ---: | ---: | ---: |']
    for item in isolated_findings:
        text.append(f"| {item['model_id']} | {item['contour_off_minus_primary_quiet_db']:.6f} | {item['calibration_off_minus_contour_off_quiet_db']:.3f} | {item['short_minus_long_uncalibrated_quiet_db']:.3f} |")
    text += ['',
             '这些对照没有把静段残留归因于 contour 或内容校准；1.5 秒历史的静段能量反而更低。仍需听辨确认残留是否可闻、具体音节是否机械，不能把这些数字扩展成全部音色的自然度结论。控制路径同样保留现有响度匹配、SOLA片段拼接及输出保护，因此本轮没有把残留进一步拆分为模型生成与这些保留模块各自的贡献。', '',
             '固定 pitch=0 的案例用于等条件检查，不代表男女转换推荐音高。默认两款另附 ±12 示例；实际传入 RMVPE/F0 轨迹记录在每例报告，输出音高估计可能出现谐波/倍频误判。音高不用于推断性别、身份或自然度。', '']
    if pitch_recheck:
        text += ['独立 CPU YIN 复核四个已生成默认案例，移除已知 5ms 保护延迟并仅比较稳定有声帧。误差为相对实际传入合成器的 F0；并非目标音色的自然度评分。', '',
                 '| 模型 / 案例 | 音高偏移 | 差异中位数（音分） | ±150 音分内 | 近倍频差异 |',
                 '| --- | ---: | ---: | ---: | ---: |']
        for item in pitch_recheck['cases']:
            text.append(f"| {item['model_id']} / {item['case']} | {item['pitch_semitones']:+d} | {item['median_absolute_difference_cents']:.2f} | {item['fraction_within_150_cents']:.1%} | {item['fraction_near_octave_difference']:.1%} |")
        text += ['', '在这段原男参考上，Nuomi 的 +12 案例与传入 F0 的吻合率高于 0 案例；近倍频差异也更少。它支持分别验证跨音区预设，不能仅凭统一 pitch=0 判断模型质量。倍频差异仍可能含估计器的谐波误判，未做听辨就不能把它宣布为可听机械音。free_male 的 −12 案例同样保留为独立验证素材，没有写入用户设置。详细方法与所有帧数见 pitch-recheck.json。', '']
    text += ['复现脚本：scripts/audit_all_voices.py；汇总脚本：scripts/summarize_voice_audit.py；音高复核：scripts/recheck_voice_pitch.py。主批量拒绝覆盖已有目录；不要删除证据来重复运行。', '']
    (AUDIT / 'README.md').write_text('\n'.join(text), encoding='utf-8')
    print(json.dumps({k: v for k, v in summary.items() if k not in
        {'findings', 'controlled_comparisons', 'review_thresholds', 'models'}}, ensure_ascii=False, indent=2))
    print('REVIEW_FLAGS', json.dumps([x for x in findings if x['review_flags']], ensure_ascii=False, indent=2))
    return summary


if __name__ == '__main__':
    main()
