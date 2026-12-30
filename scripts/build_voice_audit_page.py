"""Build a local, honest audition index from the completed verification report."""
import html
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
FOLDER = ROOT / 'docs/verification/all-voices-cuda13'


def main():
    report = json.loads((FOLDER / 'report.json').read_text(encoding='utf-8'))
    if report['status'] != 'complete':
        raise SystemExit('Wait for the entire audit to finish before generating the delivery index.')
    analysis = json.loads((FOLDER / 'analysis.json').read_text(encoding='utf-8'))
    flagged = {row['model_id'] for row in analysis.get('findings', []) if row.get('review_flags')}
    groups = {}
    for case in report['cases']:
        groups.setdefault(case['model_id'], []).append(case)
    directions = []
    for kind, title in [('cross_register_up12', '男转女 · 原糯米模型 / +12 半音'),
                        ('cross_register_down12', '女转男 · 原沐川模型 / −12 半音')]:
        case = next(item for item in report['cases'] if item['case'] == kind)
        relative = (ROOT / case['output']).relative_to(FOLDER).as_posix()
        directions.append(f'<div>{title}<audio controls preload="none" src="{html.escape(relative)}"></audio></div>')
    rows = []
    for model_id, cases in groups.items():
        name = html.escape(cases[0]['display_name'])
        cells = []
        for kind in ('male_reference', 'nuomi_reference'):
            case = next(item for item in cases if item['case'] == kind)
            relative = (ROOT / case['output']).relative_to(FOLDER).as_posix()
            p95 = case['completed_timing_summary']['p95_ms']
            cells.append(f'<td><audio controls preload="none" src="{html.escape(relative)}"></audio><small>P95 {p95:.1f} ms / 200 ms 处理块</small></td>')
        status = '静音段残留需复核' if model_id in flagged else '自动信号检查通过'
        rows.append(f'<tr><th>{name}<code>{html.escape(model_id)}</code></th>{"".join(cells)}<td>{status}<br><span>听感自然度尚未认证</span></td></tr>')
    page = '''<!doctype html><html lang="zh-CN"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>VoxMod 全音色测试样本</title><style>body{font:16px/1.6 system-ui,sans-serif;background:#101513;color:#e7ece8;margin:32px auto;padding:0 24px;max-width:1500px}h1{color:#d5fc6a}p{max-width:1000px}table{border-collapse:collapse;width:100%}th,td{padding:18px 12px;border-bottom:1px solid #344038;text-align:left;vertical-align:top}thead{color:#d5fc6a}code,small{display:block;color:#a2ada5;font-size:12px}audio{max-width:300px;width:100%}span{color:#dfbd78}a{color:#d5fc6a}.refs{display:flex;gap:30px;flex-wrap:wrap}input{padding:12px;background:#1c241f;border:1px solid #53624c;color:white;border-radius:6px;width:300px;margin:20px 0}</style><h1>65 个音色 · 实际转换测试样本</h1><p>输入使用保留的原男声与糯米试听。模型、原试听和目录绑定保持不变。下列样本只用于验证，没有替换软件内的真人试听。固定 CUDA 13、FP32、1.5 秒上下文；表中两列均为原音调转换，用于隔离模型差异。</p><p><strong>自动检测验证运行和信号完整性，不能证明“每个都像真人”。所有听感认证状态均保持未确认。</strong> 详细异常和对照见 <a href="README.md">测试说明</a>。</p><div class="refs"><div>原男声参考<audio controls preload="none" src="../../../data/previews/free_male-preview4.wav"></audio></div><div>原糯米参考<audio controls preload="none" src="../../../data/previews/rvc_1e06a35d8669464f72e4-preview4.wav"></audio></div></div><input type="search" placeholder="按原始音色名查找" aria-label="搜索测试音色"><table><thead><tr><th>音色</th><th>输入：原男声</th><th>输入：原糯米</th><th>验收状态</th></tr></thead><tbody>ROWS</tbody></table><script>document.querySelector('input').addEventListener('input',e=>{const q=e.target.value.toLocaleLowerCase();document.querySelectorAll('tbody tr').forEach(r=>r.hidden=!r.querySelector('th').textContent.toLocaleLowerCase().includes(q))});document.addEventListener('play',e=>document.querySelectorAll('audio').forEach(a=>{if(a!==e.target)a.pause()}),true)</script></html>'''
    page = page.replace('<input type="search"', '<h2>两款原默认音色的跨音区测试</h2><p>与软件的“男转女 / 女转男”显式预设对应；没有自动改动用户音调，也未标为听感已通过。</p><div class="refs">' + ''.join(directions) + '</div><input type="search"')
    (FOLDER / 'auditions.html').write_text(page.replace('ROWS', ''.join(rows)), encoding='utf-8')
    print(f'Created local audition index: {len(groups)} original voices.')


if __name__ == '__main__':
    main()
