"""Private voice importer. Native UI supplies file paths over stdin, never via URLs."""
from __future__ import annotations

import json
import os
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT/'src'), str(ROOT/'engine')]


def main():
    output = sys.stdout
    sys.stdout = sys.stderr
    os.environ.update(HF_HUB_OFFLINE='1', TRANSFORMERS_OFFLINE='1', HF_HUB_DISABLE_TELEMETRY='1',
                      MKL_NUM_THREADS='1', OMP_NUM_THREADS='1', OPENBLAS_NUM_THREADS='1')
    try:
        from voice_studio.personal_voices import import_voice
        request = json.loads(sys.stdin.buffer.read(65537).decode('utf-8'))
        if not isinstance(request,dict):
            raise ValueError('导入请求无效。')
        model = import_voice(**request)
        reply = {'id':model.id}
    except ImportError:
        reply = {'error':'缺少音频或推理组件，请重新运行启动声渡.bat 修复环境。'}
    except ValueError as exc:
        reply = {'error':str(exc)[:240]}
    except OSError:
        reply = {'error':'文件无法读取或保存，请检查剩余空间和目录权限。'}
    except Exception:
        reply = {'error':'音色格式无法识别，请重新导出后再试。'}
    output.write(json.dumps(reply, ensure_ascii=True)+'\n')
    output.flush()
    return int('error' in reply)


if __name__ == '__main__':
    raise SystemExit(main())
