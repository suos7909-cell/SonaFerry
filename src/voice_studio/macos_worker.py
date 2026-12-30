"""JSON worker protocol for the Mac app; no audio streams before Start."""
import json
import sys
import threading


def main():
    output = sys.stdout
    sys.stdout = sys.stderr
    lock = threading.Lock()
    def emit(event, **data):
        with lock:
            output.write(json.dumps(dict(event=event, **data), ensure_ascii=False) + '\n')
            output.flush()
    from .macos_engine import MacSession, asset_status
    from .domain import read_catalog
    session = None
    emit('ready')
    for line in sys.stdin:
        try:
            if len(line) > 16384:
                raise ValueError('工作进程请求过大')
            body = json.loads(line)
            command = body['command']
            if command in ('probe', 'check', 'start') and session and session.thread.is_alive():
                raise ValueError('请先停止变声再执行此操作')
            if command == 'probe':
                import torch
                from .macos_audio import devices, routing_status
                rows = devices()
                emit('probe', devices=rows, routing=routing_status(rows),
                     mps=torch.backends.mps.is_available(), torch=torch.__version__)
            elif command == 'check':
                model = next(row for row in read_catalog() if row.id == body['model_id'])
                emit('assets', **asset_status(body.get('assets'), model))
            elif command == 'start':
                if session and not session.cleanup_ok:
                    raise RuntimeError('上次音频设备清理失败，请重启工作进程')
                emit('state', state='loading')
                session = MacSession(body['config'], emit)
                session.start()
            elif command == 'stop':
                if session:
                    session.cancel.set()
                else:
                    emit('state', state='idle')
            elif command == 'exit':
                break
            else:
                raise ValueError('未知 Mac 工作进程命令')
        except Exception as error:
            emit('error', message=str(error))
    if session:
        session.cancel.set()
        session.thread.join(timeout=3)
