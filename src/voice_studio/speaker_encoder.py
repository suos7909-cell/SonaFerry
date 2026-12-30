"""Local 16 kHz embeddings for the verified 3D-Speaker CAM++ ONNX model."""
import numpy as np
import torch
from torchaudio.compliance import kaldi

from .speaker_assets import ort_runtime


class SpeakerEncoder:
    def __init__(self, checkpoint):
        ort = ort_runtime()
        opts = ort.SessionOptions()
        opts.intra_op_num_threads = 2
        opts.inter_op_num_threads = 1
        opts.add_session_config_entry('session.intra_op.allow_spinning', '0')
        self.net = ort.InferenceSession(checkpoint, opts, providers=['CPUExecutionProvider'])
        self.input_name = self.net.get_inputs()[0].name

    @torch.inference_mode()
    def encode(self, audio):
        x = np.asarray(audio, np.float32)
        if x.ndim != 1 or not 1920 <= x.size <= 160000 or not np.isfinite(x).all():
            raise ValueError('声纹核对需要清晰的单声道语音。')
        # This export expects normalized PCM, 80 Kaldi bands and temporal
        # mean subtraction. Keep verification on CPU, off the game's GPU.
        mel = kaldi.fbank(torch.from_numpy(x.copy())[None], num_mel_bins=80,
                          sample_frequency=16000, frame_length=25, frame_shift=10, dither=0.)
        mel -= mel.mean(dim=0, keepdim=True)
        out = self.net.run(None, {self.input_name: mel[None].numpy()})[0]
        if out.shape != (1, 192) or out.dtype != np.float32 or not np.isfinite(out).all():
            raise ValueError('声纹核对模型返回无效结果，已停止处理。')
        norm = np.linalg.norm(out[0])
        if not np.isfinite(norm) or norm < 1.e-7:
            raise ValueError('无法从这段声音中提取有效的声纹。')
        return out[0]/norm
