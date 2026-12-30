import traceback
import os
from pathlib import Path
from time import perf_counter as ttime
import numpy as np
try:  # 可选依赖：缺失时 PM 音高提取自动回退到 rmvpe
    import parselmouth
except Exception:  # pragma: no cover
    parselmouth = None
import torch
import torch.nn as nn
import torch.nn.functional as F
from torchaudio.transforms import Resample

from infer.hubert import extract_hubert_features, load_hubert_model
from infer.retrieval import retrieval_weights
from infer.pitch_quality import soft_pitch_ceiling, protect_unvoiced_features
from i18n.i18n import I18nAuto
from tools.cuda_graph import run_cuda_graph


i18n = I18nAuto()


def f0_analysis_samples(chunk_samples, available_samples, method, *, fcpe_history_ms=300):
    """Past analysis window, independent from output size and bounded by input.

    Keep RMVPE's existing 32-frame shape rule and its edge trimming unchanged.
    FCPE retains at least 300 ms when small output blocks are requested; this
    uses already retained samples and never requests future microphone audio.
    """
    if (type(chunk_samples) is not int or chunk_samples <= 0 or
            type(available_samples) is not int or available_samples <= 0):
        raise ValueError("Invalid F0 audio window")
    frames = chunk_samples + 800
    if method == 'rmvpe':
        frames = 5120 * ((frames-1)//5120+1) - 160
    elif method == 'fcpe':
        if (type(fcpe_history_ms) not in (int, float) or
                not np.isfinite(fcpe_history_ms) or not 300 <= fcpe_history_ms <= 1000):
            raise ValueError("FCPE history must be between 300 and 1000 ms")
        frames = max(frames, int(np.ceil(fcpe_history_ms/10))*160)
    elif method != 'pm':
        raise ValueError("Unsupported F0 method")
    return min(frames, available_samples)


def configured_f0_device(config, model_device, method):
    """Resolve an explicit tested candidate or retain the historical default.

    CPU or the already selected model GPU are the only supported boundaries.
    Unrelated GPU adapters are not silently opened for the pitch estimator.
    """
    model_device = torch.device(model_device)
    explicit = getattr(config, 'f0_device', None)
    if explicit is None:
        if method == 'pm' or (method == 'rmvpe' and
                (model_device.type == 'mps' or (model_device.type == 'privateuseone'
                 and getattr(config, 'directml_cpu_pitch', False)))):
            return torch.device('cpu')
        return model_device
    selected = torch.device(explicit)
    if selected.type == 'cpu':
        return torch.device('cpu')
    if method == 'pm' or selected.type != model_device.type or (
            selected.index is not None and selected.index != model_device.index):
        raise ValueError('F0 device must be CPU or the selected model device')
    return model_device


def _f0_backend_key(config, device, method, is_half):
    selected = configured_f0_device(config, device, method)
    return (str(selected), bool(is_half) if method == 'rmvpe' and selected.type == 'cuda' else False)


def printt(strr, *args):
    if len(args) == 0:
        print(strr)
    else:
        print(strr % args)


def get_synthesizer(pth_path, device=torch.device("cpu")):
    from infer.module.models import (
        SynthesizerTrnMs256NSFsid,
        SynthesizerTrnMs256NSFsid_nono,
        SynthesizerTrnMs768NSFsid,
        SynthesizerTrnMs768NSFsid_nono,
    )

    cpt = torch.load(pth_path, map_location=torch.device("cpu"), weights_only=True)
    cpt["config"][-3] = cpt["weight"]["emb_g.weight"].shape[0]
    if_f0 = cpt.get("f0", 1)
    version = cpt.get("version", "v1")
    if version == "v1":
        if if_f0 == 1:
            net_g = SynthesizerTrnMs256NSFsid(*cpt["config"], is_half=False)
        else:
            net_g = SynthesizerTrnMs256NSFsid_nono(*cpt["config"])
    elif version == "v2":
        if if_f0 == 1:
            net_g = SynthesizerTrnMs768NSFsid(*cpt["config"], is_half=False)
        else:
            net_g = SynthesizerTrnMs768NSFsid_nono(*cpt["config"])
    del net_g.enc_q
    net_g.load_state_dict(cpt["weight"], strict=False)
    net_g = net_g.float()
    net_g.eval()
    net_g.remove_weight_norm()
    net_g = net_g.to(device)
    return net_g, cpt


# config.device=torch.device("cpu")########强制cpu测试
# config.is_half=False########强制cpu测试
class RVC:
    def __init__(
        self,
        key,
        formant,
        pth_path,
        index_path,
        index_rate,
        config,
        last_rvc=None,
    ) :
        """
        初始化
        """
        try:
            # global config
            self.config = config
            # device="cpu"########强制cpu测试
            self.device = config.device
            self.f0_up_key = key
            self.formant_shift = formant
            self.f0_min = 50
            self.f0_max = 1100
            self.f0_mel_min = 1127 * np.log(1 + self.f0_min / 700)
            self.f0_mel_max = 1127 * np.log(1 + self.f0_max / 700)
            self.is_half = config.is_half
            if index_rate != 0:
                import faiss
                self.index = faiss.read_index(index_path)
                self.big_npy = self.index.reconstruct_n(0, self.index.ntotal)
                printt(i18n("已启用索引检索"))
            self.pth_path = pth_path
            self.index_path = index_path
            self.index_rate = index_rate
            # DirectML RMVPE returns a tiny CPU F0 vector. Quantization and
            # history maintenance on the GPU would dispatch many small kernels
            # and then copy them again for the next block. Upload only the
            # final model inputs; CUDA keeps its existing all-device path.
            self.pitch_device = torch.device('cpu') if self.device.type in {'privateuseone', 'mps'} else self.device
            self.cache_pitch = torch.zeros(
                1024, device=self.pitch_device, dtype=torch.long
            )
            self.cache_pitchf = torch.zeros(
                1024, device=self.pitch_device, dtype=torch.float32
            )
            self._length_tensors = {}
            self._speaker_tensor = torch.zeros(1, device=self.device, dtype=torch.long)
            self.infer_count = 0

            self.resample_kernel = {}

            if last_rvc is None:
                self.model = load_hubert_model(self.device, self.is_half)
            else:
                self.model = last_rvc.model

            self.net_g = None

            def set_synthesizer():
                self.net_g, cpt = get_synthesizer(self.pth_path, self.device)
                self.tgt_sr = cpt["config"][-1]
                cpt["config"][-3] = cpt["weight"]["emb_g.weight"].shape[0]
                self.if_f0 = cpt.get("f0", 1)
                self.version = cpt.get("version", "v1")
                if self.is_half:
                    self.net_g = self.net_g.half()
                else:
                    self.net_g = self.net_g.float()

            if last_rvc is None or last_rvc.pth_path != self.pth_path:
                set_synthesizer()
            else:
                self.tgt_sr = last_rvc.tgt_sr
                self.if_f0 = last_rvc.if_f0
                self.version = last_rvc.version
                self.is_half = last_rvc.is_half
                self.net_g = last_rvc.net_g

            if (last_rvc is not None and hasattr(last_rvc, "model_rmvpe") and
                    getattr(last_rvc, '_rmvpe_backend_key', None) ==
                    _f0_backend_key(config, self.device, 'rmvpe', self.is_half)):
                self.model_rmvpe = last_rvc.model_rmvpe
                self._rmvpe_backend_key = last_rvc._rmvpe_backend_key
            if (last_rvc is not None and hasattr(last_rvc, "model_fcpe") and
                    getattr(last_rvc, '_fcpe_backend_key', None) ==
                    _f0_backend_key(config, self.device, 'fcpe', self.is_half)):
                self.model_fcpe = last_rvc.model_fcpe
                self._fcpe_backend_key = last_rvc._fcpe_backend_key
        except Exception:
            raise

    def change_key(self, new_key):
        self.f0_up_key = new_key

    def change_formant(self, new_formant):
        self.formant_shift = new_formant

    def change_index_rate(self, new_index_rate):
        if new_index_rate != 0 and self.index_rate == 0:
            import faiss
            new_index = faiss.read_index(self.index_path)
            new_vectors = new_index.reconstruct_n(0, new_index.ntotal)
            self.index, self.big_npy = new_index, new_vectors
            printt(i18n("已启用索引检索"))
        self.index_rate = new_index_rate

    def get_f0_post(self, f0):
        mode = getattr(getattr(self, 'config', None), 'pitch_protection', 'off')
        if mode != 'off':
            if torch.is_tensor(f0):
                f0 = f0.detach().cpu().numpy()
            f0 = soft_pitch_ceiling(f0, mode)
        if not torch.is_tensor(f0):
            f0 = torch.from_numpy(f0)
        f0 = f0.float().to(getattr(self, 'pitch_device', self.device)).squeeze()
        f0_mel = 1127 * torch.log(1 + f0 / 700)
        f0_mel[f0_mel > 0] = (f0_mel[f0_mel > 0] - self.f0_mel_min) * 254 / (
            self.f0_mel_max - self.f0_mel_min
        ) + 1
        f0_mel[f0_mel <= 1] = 1
        f0_mel[f0_mel > 255] = 255
        f0_coarse = torch.round(f0_mel).long()
        return f0_coarse, f0

    def get_f0(self, x, f0_up_key, method="rmvpe"):
        if method == "rmvpe":
            return self.get_f0_rmvpe(x, f0_up_key)
        if method == "fcpe":
            return self.get_f0_fcpe(x, f0_up_key)
        if method != "pm":
            raise ValueError(f"Unsupported F0 method: {method}")
        if parselmouth is None:  # 未安装 parselmouth 时改用 rmvpe，保证链路可用
            return self.get_f0_rmvpe(x, f0_up_key)
        x = x.cpu().numpy()
        p_len = x.shape[0] // 160 + 1
        f0_min = 65
        l_pad = int(np.ceil(1.5 / f0_min * 16000))
        r_pad = l_pad + 1
        s = parselmouth.Sound(np.pad(x, (l_pad, r_pad)), 16000).to_pitch_ac(
            time_step=0.01,
            voicing_threshold=0.6,
            pitch_floor=f0_min,
            pitch_ceiling=1100,
        )
        assert np.abs(s.t1 - 1.5 / f0_min) < 0.001
        f0 = s.selected_array["frequency"]
        if len(f0) < p_len:
            f0 = np.pad(f0, (0, p_len - len(f0)))
        f0 = f0[:p_len]
        # NSF uses zero F0 for unvoiced excitation; keep the estimator's mask.
        f0 *= pow(2, f0_up_key / 12)
        return self.get_f0_post(f0)

    def get_f0_rmvpe(self, x, f0_up_key):
        if hasattr(self, "model_rmvpe") == False:
            from infer.rmvpe import RMVPE

            printt(i18n("正在加载RMVPE模型"))
            self.model_rmvpe = RMVPE(
                str(Path(os.environ["VOICE_STUDIO_ASSETS"]) / "rmvpe/rmvpe.pt"),
                is_half=self.is_half,
                device=configured_f0_device(self.config, self.device, 'rmvpe'),
            )
            self._rmvpe_backend_key = _f0_backend_key(
                self.config, self.device, 'rmvpe', self.is_half)
        f0 = self.model_rmvpe.infer_from_audio(x, thred=0.03)
        # NSF uses zero F0 for unvoiced excitation; keep the estimator's mask.
        f0 *= pow(2, f0_up_key / 12)
        return self.get_f0_post(f0)

    def get_f0_fcpe(self, x, f0_up_key):
        if hasattr(self, "model_fcpe") == False:
            from infer.fcpe import FCPEInfer

            printt("Loading fcpe model")
            self.model_fcpe = FCPEInfer(configured_f0_device(self.config, self.device, 'fcpe'))
            self._fcpe_backend_key = _f0_backend_key(
                self.config, self.device, 'fcpe', self.is_half)
        f0 = self.model_fcpe.infer(
            x.unsqueeze(0).float(),
            sr=16000,
            decoder_mode="local_argmax",
            threshold=0.006,
        ).squeeze().detach().cpu().numpy()
        # NSF uses zero F0 for unvoiced excitation; keep the estimator's mask.
        f0 *= pow(2, f0_up_key / 12)
        return self.get_f0_post(f0)

    def infer(
        self,
        input_wav,
        block_frame_16k,
        skip_head,
        return_length,
        f0method,
        pitch_audio=None,
    ) :
        report_status = self.infer_count < 3 or self.infer_count % 100 == 0
        report_status = report_status or os.environ.get("VOICE_STUDIO_PROFILE") == "1"
        self.infer_count += 1
        t1 = ttime()
        with torch.no_grad():
            if self.config.is_half:
                feats = input_wav.half().view(1, -1)
            else:
                feats = input_wav.float().view(1, -1)
            feats = extract_hubert_features(
                self.model,
                feats,
                self.version,
            )
            feats = torch.cat((feats, feats[:, -1:, :]), 1)
        t2 = ttime()
        original_feats = (feats.clone() if self.if_f0 == 1 and self.index_rate != 0
                          and hasattr(self, 'index') else None)
        try:
            if hasattr(self, "index") and self.index_rate != 0:
                npy = feats[0][skip_head // 2 :].cpu().numpy().astype("float32")
                score, ix = self.index.search(npy, k=8)
                if (ix >= 0).all():
                    weight = retrieval_weights(score)
                    npy = np.sum(
                        self.big_npy[ix] * np.expand_dims(weight, axis=2), axis=1
                    )
                    if self.config.is_half:
                        npy = npy.astype("float16")
                    feats[0][skip_head // 2 :] = (
                        torch.from_numpy(npy).unsqueeze(0).to(self.device)
                        * self.index_rate
                        + (1 - self.index_rate) * feats[0][skip_head // 2 :]
                    )
                else:
                    printt(
                        i18n("索引无效：必须使用added_xxxx.index，不能使用trained_xxxx.index")
                    )
            else:
                if report_status:
                    printt(i18n("索引检索失败或未启用"))
        except Exception:
            traceback.print_exc()
            printt(i18n("索引检索失败"))
        t3 = ttime()
        p_len = input_wav.shape[0] // 160
        factor = pow(2, self.formant_shift / 12)
        return_length2 = int(np.ceil(return_length * factor))
        if self.if_f0 == 1:
            # Keep DirectML RMVPE on its small, prewarmed 32-frame graph.
            # Larger I/O buffers must not double the network shape and create
            # a second overload. Update pitch history in chronological chunks.
            source = pitch_audio if pitch_audio is not None else input_wav
            pitch_device = configured_f0_device(self.config, self.device, f0method)
            chunk_limit = (3840 if f0method == 'rmvpe' and pitch_device.type == 'privateuseone'
                else block_frame_16k)
            for offset in range(0, block_frame_16k, chunk_limit):
                chunk = min(chunk_limit, block_frame_16k-offset)
                end = source.shape[0]-block_frame_16k+offset+chunk
                f0_extractor_frame = f0_analysis_samples(chunk, end, f0method,
                    fcpe_history_ms=getattr(self.config, 'fcpe_history_ms', 300))
                self.f0_analysis = dict(method=f0method, device=str(pitch_device),
                    analysis_samples=f0_extractor_frame, analysis_ms=f0_extractor_frame/16,
                    retained_input_samples=end)
                pitch, pitchf = self.get_f0(source[:end][-f0_extractor_frame:],
                    self.f0_up_key-self.formant_shift, f0method)
                shift = chunk//160
                self.cache_pitch[:-shift] = self.cache_pitch[shift:].clone()
                self.cache_pitchf[:-shift] = self.cache_pitchf[shift:].clone()
                self.cache_pitch[4-pitch.shape[0]:] = pitch[3:-1]
                self.cache_pitchf[4-pitch.shape[0]:] = pitchf[3:-1]
            cache_pitch = self.cache_pitch[None, -p_len:].to(self.device)
            cache_pitchf = (self.cache_pitchf[None, -p_len:] * return_length2 / return_length).to(self.device)
        t4 = ttime()
        # Nearest x2 interpolation is exact duplication. DirectML's nearest1d
        # fallback unnecessarily transfers the entire feature map to CPU.
        feats = feats.unsqueeze(2).expand(-1, -1, 2, -1).reshape(feats.shape[0], -1, feats.shape[2])
        feats = feats[:, :p_len, :]
        if original_feats is not None:
            original_feats = original_feats.unsqueeze(2).expand(-1, -1, 2, -1).reshape(
                original_feats.shape[0], -1, original_feats.shape[2])[:, :p_len, :]
            feats = protect_unvoiced_features(feats, original_feats, cache_pitchf)
        p_len_tensor = self._length_tensors.get(p_len)
        if p_len_tensor is None:
            p_len_tensor = torch.tensor([p_len], dtype=torch.long, device=self.device)
            self._length_tensors[p_len] = p_len_tensor
        sid = self._speaker_tensor
        skip_head_value = int(skip_head)
        return_length_value = int(return_length)
        return_length2_value = int(return_length2)
        with torch.no_grad():
            if self.if_f0 == 1:
                infered_audio = run_cuda_graph(
                    self.net_g,
                    "rvc-realtime-f0-%s-%s-%s"
                    % (skip_head_value, return_length_value, return_length2_value),
                    lambda phone, lengths, coarse, continuous, speaker: self.net_g.infer(
                        phone,
                        lengths,
                        coarse,
                        continuous,
                        speaker,
                        skip_head_value,
                        return_length_value,
                        return_length2_value,
                    )[0],
                    feats,
                    p_len_tensor,
                    cache_pitch,
                    cache_pitchf,
                    sid,
                )
            else:
                infered_audio = run_cuda_graph(
                    self.net_g,
                    "rvc-realtime-no-f0-%s-%s-%s"
                    % (skip_head_value, return_length_value, return_length2_value),
                    lambda phone, lengths, speaker: self.net_g.infer(
                        phone,
                        lengths,
                        speaker,
                        skip_head_value,
                        return_length_value,
                        return_length2_value,
                    )[0],
                    feats,
                    p_len_tensor,
                    sid,
                )
        infered_audio = infered_audio.squeeze(1).float()
        upp_res = int(np.floor(factor * self.tgt_sr // 100))
        if upp_res != self.tgt_sr // 100:
            if upp_res not in self.resample_kernel:
                self.resample_kernel[upp_res] = Resample(
                    orig_freq=upp_res,
                    new_freq=self.tgt_sr // 100,
                    dtype=torch.float32,
                ).to(self.device)
            infered_audio = self.resample_kernel[upp_res](
                infered_audio[:, : return_length * upp_res]
            )
        t5 = ttime()
        # Host intervals include dispatch and any implicit waits. They are not
        # isolated GPU kernel times; final completion is measured by readback.
        self.timings_ms = dict(hubert_host=(t2-t1)*1000, retrieval_host=(t3-t2)*1000,
            pitch_host=(t4-t3)*1000, synthesis_host=(t5-t4)*1000)
        if report_status:
            printt(
                i18n("耗时：特征=%.3f秒，索引=%.3f秒，音高=%.3f秒，模型=%.3f秒"),
                t2 - t1,
                t3 - t2,
                t4 - t3,
                t5 - t4,
            )
        return infered_audio.squeeze()
