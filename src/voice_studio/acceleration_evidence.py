"""Evidence from actual model calls, without importing Torch in the GUI.

Tensor placement is stronger than an adapter name, but is not an operator-level
GPU trace: DirectML may dispatch unsupported operators to the CPU internally.
Never infer utilization, hardware speedup or exclusive GPU execution from it.
"""
from __future__ import annotations


def backend_name(device):
    kind = str(device).split(':', 1)[0]
    return {'cuda': 'CUDA', 'privateuseone': 'DirectML', 'mps': 'Metal',
            'cpu': 'CPU'}.get(kind, '未知后端')


def module_placement(module):
    if module is None or not callable(getattr(module, 'parameters', None)):
        return {'devices': [], 'dtypes': [], 'parameter_tensors': 0}
    devices, dtypes, count = set(), set(), 0
    for parameter in module.parameters():
        devices.add(str(parameter.device))
        dtypes.add(str(parameter.dtype).removeprefix('torch.'))
        count += 1
    return {'devices': sorted(devices), 'dtypes': sorted(dtypes), 'parameter_tensors': count}


def _same_device(left, right):
    def key(value):
        kind, _, index = str(value).partition(':')
        return (kind, '' if kind == 'cpu' else index or '0')
    return key(left) == key(right)


class InferenceExecutionEvidence:
    """Observe the tensors used/returned by RVC, before its CPU read-back."""
    def __init__(self, device, rvc, f0method):
        self.device, self.rvc, self.f0method = str(device), rvc, f0method
        self.models = {'hubert': module_placement(getattr(rvc, 'model', None)),
                       'synthesizer': module_placement(getattr(rvc, 'net_g', None))}
        self.warmup_calls = 0
        self.live_calls = 0
        self.live = False
        self.last_input_device = self.last_output_device = self.last_output_dtype = None
        self.placement_mismatch_calls = 0

    def begin_live(self):
        self.live_calls = 0
        self.placement_mismatch_calls = 0
        self.live = True

    def observe(self, inputs, generated):
        self.last_input_device = str(inputs.device)
        self.last_output_device = str(generated.device)
        self.last_output_dtype = str(generated.dtype).removeprefix('torch.')
        if self.live:
            self.live_calls += 1
            if not _same_device(self.last_input_device, self.device) or not _same_device(self.last_output_device, self.device):
                self.placement_mismatch_calls += 1
        else:
            self.warmup_calls += 1

    def snapshot(self):
        pitch = getattr(self.rvc, 'model_rmvpe' if self.f0method == 'rmvpe' else 'model_fcpe', None)
        # PM is a CPU Parselmouth path. RMVPE/FCPE are instantiated lazily;
        # record the actual extractor object, not its desired configuration.
        pitch_device = ('not-used' if getattr(self.rvc, 'if_f0', 1) != 1 else
                        'cpu' if self.f0method == 'pm' else str(getattr(pitch, 'device', 'unknown')))
        all_parameters_match = all(m['parameter_tensors'] and m['devices']
                                   and all(_same_device(d, self.device) for d in m['devices'])
                                   for m in self.models.values())
        return dict(schema='voxmod-inference-execution-v1',
                    evidence_scope='model_parameters_and_rvc_io_after_readback',
                    backend=backend_name(self.last_output_device or self.device),
                    configured_backend=backend_name(self.device),
                    configured_device=self.device, models=self.models,
                    input_tensor_device=self.last_input_device, output_tensor_device=self.last_output_device,
                    output_dtype=self.last_output_dtype, warmup_model_calls=self.warmup_calls,
                    live_model_calls=self.live_calls, placement_mismatch_calls=self.placement_mismatch_calls,
                    model_tensor_path_verified=bool(self.live_calls and all_parameters_match
                        and _same_device(self.last_input_device, self.device) and _same_device(self.last_output_device, self.device)
                        and not self.placement_mismatch_calls),
                    f0_method=self.f0method, f0_device=pitch_device,
                    pitch_history_device=str(getattr(self.rvc, 'pitch_device', 'unknown')),
                    dsp_device='cpu', operator_placement_verified=False,
                    driver_gpu_activity_verified=None, gpu_utilization_percent=None,
                    limitations=['Tensor/model placement and completed calls do not measure GPU utilization.',
                                 'Intermediate tensor/buffer placement is not traced.',
                                 'Operator-level CPU fallback has not been measured.'])


def execution_caption(evidence, device):
    """A legacy worker's display name must never imply a verified GPU backend."""
    if not isinstance(evidence, dict):
        return '本地推理 · ' + device + ' · 后端未报告'
    backend = evidence.get('backend', '未知后端')
    caption = f'本地推理 · {backend} · {device}'
    if evidence.get('live_model_calls', 0) and not evidence.get('model_tensor_path_verified'):
        caption += ' · 模型设备待核对'
    if evidence.get('fallback_reason'):
        caption += ' · 已回退 CPU'
    return caption


def execution_detail(evidence):
    if not isinstance(evidence, dict):
        return '当前组件未报告执行证据，不能仅凭显卡名称判断是否启用了 GPU。'
    backend = evidence.get('backend', '未知后端')
    live_calls = evidence.get('live_model_calls', 0)
    verified = evidence.get('model_tensor_path_verified', False)
    state = ('主模型张量路径已核对' if verified else
             '模型设备路径不一致或证据不足' if live_calls else '等待实际音频块核对主模型路径')
    text = (f'{backend} · {state} · 已处理 {live_calls} 个音频块\n'
            f'音高提取 {evidence.get("f0_method", "未知")}：{evidence.get("f0_device", "unknown")}；'
            '降噪、重采样与拼接：CPU。\n'
            '张量核对不等于 GPU 占用率或全链路 GPU 执行；算子级 CPU 回退尚未测量。')
    if evidence.get('fallback_reason'):
        text += '\n实际采用 CPU：' + evidence['fallback_reason']
    from .gpu_activity import activity_detail
    text += '\n' + activity_detail(evidence.get('gpu_activity'))
    return text
