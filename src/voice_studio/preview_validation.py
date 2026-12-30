"""Decode every bundled audition using the shipped Qt backend, without playback."""
import json
from pathlib import Path
import wave

from PySide6.QtCore import QTimer, QUrl


def check_previews(app, resources, state):
    from .preview_audio import AudioPreview  # Detect missing frozen modules too.
    from PySide6.QtMultimedia import QAudioDecoder
    resources, state = Path(resources), Path(state)
    models = json.loads((resources/'data/catalog.json').read_text(encoding='utf-8'))['models']
    paths = [resources/'data/previews'/m['preview'] for m in models if m.get('preview')]
    expected = {}
    for path in paths:
        if path.parent != resources/'data/previews':
            raise ValueError('试听路径无效')
        with wave.open(str(path),'rb') as stream:
            if stream.getcomptype()!='NONE' or not stream.getnframes() or stream.getsampwidth()!=2:
                raise ValueError('试听格式无效：'+path.name)
            expected[path.name] = stream.getnframes()*stream.getnchannels()
    decoder = None
    timer = QTimer(app);timer.setSingleShot(True);timer.setInterval(10000)
    result = dict(player_module_loaded=True,audio_opened=False,expected_count=len(paths),decoded=[])
    cursor = 0
    def detach():
        nonlocal decoder
        previous, decoder = decoder, None
        if previous is not None:
            previous.blockSignals(True)
            previous.stop()
            previous.deleteLater()
    def finish(error=None):
        timer.stop();detach()
        if error: result['error']=str(error)
        state.mkdir(parents=True,exist_ok=True)
        (state/'preview-decode-check.json').write_text(json.dumps(result,indent=2),encoding='utf-8')
        app.exit(2 if error or len(result['decoded'])!=len(paths) or not paths else 0)
    def next_clip():
        nonlocal decoder
        if cursor==len(paths):
            finish();return
        detach()
        # Reusing the FFmpeg decoder can emit the previous EOF while changing
        # source. A per-file object and identity guard prevent a false zero-
        # sample completion from being attributed to the next voice.
        current = QAudioDecoder(app)
        decoder = current
        count = 0
        def ready():
            nonlocal count
            if decoder is not current: return
            while current.bufferAvailable():
                buffer=current.read()
                if buffer.isValid(): count+=buffer.sampleCount()
        def decoded():
            nonlocal cursor
            if decoder is not current: return
            ready();timer.stop()
            name=paths[cursor].name
            if count!=expected[name]:
                result['failed_clip']=dict(file=name,expected_samples=expected[name],actual_samples=count)
                finish('试听解码长度不匹配：'+name);return
            result['decoded'].append(dict(file=name,samples=count))
            cursor+=1
            detach()
            QTimer.singleShot(0,next_clip)
        def failed(code):
            if decoder is current: finish(current.errorString())
        current.bufferReady.connect(ready)
        current.finished.connect(decoded)
        current.error.connect(failed)
        current.setSource(QUrl.fromLocalFile(str(paths[cursor])))
        timer.start();current.start()
    timer.timeout.connect(lambda: finish('试听解码超时'))
    QTimer.singleShot(0,next_clip)
