"""Local WASAPI playback of already converted X-VC audio, without changing defaults."""
from __future__ import annotations


def normalize_output(spec):
    if not isinstance(spec,dict) or spec.get('kind') not in ('paired-wasapi','monitor-only'):
        from .voxmod_audio_descriptor import normalize_sink
        return normalize_sink(spec)
    key = spec.get('output_key')
    if (set(spec) != {'kind','output_key'} or not isinstance(key,str) or not key.strip()
            or len(key) > 4096 or any(ord(c)<32 or 127 <= ord(c) <= 159 for c in key)):
        raise ValueError('请重新选择有效的 WASAPI 播放设备。')
    return dict(spec)


def validate_monitor_device(device):
    if (not isinstance(device, dict) or type(device.get('index')) is not int or device['index'] < 0
            or device.get('classification') != 'physical' or device.get('virtual') is True
            or device.get('identity_status') != 'resolved'
            or device.get('hostapi_name') != 'Windows WASAPI'
            or type(device.get('endpoint_flow')) is not int or device['endpoint_flow'] != 0
            or type(device.get('endpoint_state')) is not int or device['endpoint_state'] != 1
            or device.get('endpoint_loopback') is True
            or not isinstance(device.get('endpoint_id'), str) or not device['endpoint_id']):
        raise ValueError('耳返请选择已核验的活动实体 WASAPI 耳机或扬声器')
    return device


def output_plan(spec, devices):
    from .runtime import choose_device
    from .audio_inventory import require_virtual_output_pair

    spec = normalize_output(spec)
    device = choose_device(devices, spec['output_key'], 'output')
    if spec['kind'] == 'paired-wasapi':
        pair = require_virtual_output_pair(device)
        capture_id = pair['capture_endpoint_id']
    elif spec['kind'] == 'monitor-only':
        validate_monitor_device(device)
        capture_id = ''
    else:
        raise ValueError('请重新选择线路。')
    return dict(spec, device_index=device['index'], capture_endpoint_id=capture_id,
                render_endpoint_id=device.get('endpoint_id'))


class WasapiOutput:
    """Two-channel primary output. Standalone monitoring uses the same sink."""
    def __init__(self, backend, spec, cancellation):
        from .audio_pool import BlockPool

        self.backend = backend
        self.spec = spec
        self.cancel = cancellation
        self.pool = BlockPool(5760,2,playback_reserve_frames=1920,fade_frames=240)
        self.streams = []
        self.statuses = 0
        self.closed = False

    def start(self):
        import sounddevice as sd

        if self.spec.get('render_endpoint_id'):
            # Loading the large checkpoint can take seconds. Do not re-use
            # a device index if Windows reassigned it in the meantime.
            requested = {k:self.spec[k] for k in ('kind','output_key')}
            if output_plan(requested, self.backend.probe()) != self.spec:
                raise ValueError('加载模型期间播放设备发生了变化，请重新检测。')
        plan = dict(output_device={'index':self.spec['device_index']},
                    extra=sd.WasapiSettings(auto_convert=True))

        def render(output, count, times, status):
            if self.closed or self.cancel.is_set():
                output.fill(0)
                return
            if status:
                self.statuses += 1
            self.pool.render_chunk(output)

        self.streams, _ = self.backend.open_monitor(plan,render,self.cancel)

    def check_error(self):
        if self.closed or not self.streams or any(not s.active for s in self.streams):
            raise RuntimeError('变声播放端已断开，请重新选择音频设备。')

    def produce(self, block):
        import numpy as np

        if self.closed or self.cancel.is_set():
            return False
        self.check_error()
        if block.shape != (self.pool.frames,) or not np.isfinite(block).all():
            raise ValueError('参考音色输出无效，已停止发送。')
        if not self.pool.produce(np.repeat(np.clip(block,-1.,1.)[:,None],2,axis=1)):
            raise RuntimeError('播放端连续阻塞，请检查设备或降低显卡负载。')
        return True

    def snapshot(self):
        return dict(kind=self.spec['kind'], health_dropped=self.pool.dropped,
                    health_underruns=max(0,self.pool.underruns-self.pool.startup_underruns),
                    callback_status=self.statuses, delivery_verified=False)

    def close(self):
        self.closed = True
        if self.streams:
            self.backend.close_monitor(self.streams)
            self.streams = []
