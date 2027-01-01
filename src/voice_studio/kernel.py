"""RVC neural inference on GPU, streaming DSP on CPU outside audio callbacks."""
import numpy as np
import time
import torch
import torchaudio.transforms as tat
from scipy.signal import correlate
from infer import rtrvc as rvc_for_realtime
from .denoise import VoiceDenoiser
from .gate import StreamingSoftGate
from .noise_rack import InputNoiseRack
from .voice_quality import StreamingLoudnessMatcher, ArticulationContour, content_encoder_gain, window_energies
from .voice_quality import StreamingSpeechSupport, blend_speech_overlap, VoiceCleanup
from .acceleration_evidence import InferenceExecutionEvidence
from .stream_recovery import NonFiniteRender
from tools.host_staging import HostReadback


def sola_offset(audio, overlap):
    """Normalized overlap correlation without a GPU scalar read-back."""
    numerator = correlate(audio, overlap, mode='valid', method='direct')
    denominator = np.sqrt(window_energies(audio, len(overlap)) + 1e-8)
    return int(np.argmax(numerator / denominator))


class RealtimeKernel:
    def setup(self):
        self.rvc = rvc_for_realtime.RVC(self.gui_config.pitch, self.gui_config.formant,
            self.gui_config.pth_path, self.gui_config.index_path, self.gui_config.index_rate,
            self.config, getattr(self, 'rvc', None))
        self.readback = HostReadback()
        self.execution_evidence = InferenceExecutionEvidence(self.config.device, self.rvc, self.gui_config.f0method)
        self.gui_config.samplerate = self.get_device_samplerate()
        if self.gui_config.samplerate != 48000:
            raise ValueError('实时降噪与变声链路需要 48 kHz 音频')
        self.gui_config.channels = self.get_device_channels()
        self.zc = 480
        self.block_frame = round(self.gui_config.block_time * 100) * self.zc
        self.block_frame_16k = self.block_frame // 3
        self.crossfade_frame = round(self.gui_config.crossfade_time * 100) * self.zc
        self.sola_buffer_frame = min(self.crossfade_frame, 4 * self.zc)
        self.sola_search_frame = self.zc
        self.extra_frame = round(self.gui_config.extra_time * 100) * self.zc
        count = self.extra_frame + self.crossfade_frame + self.sola_search_frame + self.block_frame
        self.input_wav = np.zeros(count, dtype=np.float32)
        self.pitch_audio = torch.zeros(count // 3, dtype=torch.float32)
        self.input_wav_res = torch.zeros(count // 3, device=self.config.device, dtype=torch.float32)
        self.loudness_matcher = StreamingLoudnessMatcher()
        self.sola_buffer = np.zeros(self.sola_buffer_frame, dtype=np.float32)
        self.skip_head = self.extra_frame // self.zc
        self.return_length = (self.block_frame + self.sola_buffer_frame + self.sola_search_frame) // self.zc
        self.fade_in_window = np.sin(.5 * np.pi * np.linspace(0, 1, self.sola_buffer_frame, dtype=np.float32)) ** 2
        self.fade_out_window = 1 - self.fade_in_window
        # Preserve sinc filters. Only compact 16 kHz input and generated audio
        # cross the GPU boundary; avoid tiny DSP dispatches and scalar readbacks.
        self.resampler = tat.Resample(48000, 16000, dtype=torch.float32)
        self.resampler2 = tat.Resample(self.rvc.tgt_sr, 48000, dtype=torch.float32) if self.rvc.tgt_sr != 48000 else None
        if not hasattr(self, 'input_denoiser'):
            self.input_denoiser = VoiceDenoiser()
            self.output_denoiser = VoiceDenoiser()
        tail_protection = getattr(self.gui_config, 'tail_protection', False)
        if not hasattr(self, 'input_gate') or tail_protection != getattr(self, 'tail_protection', None):
            self.tail_protection = tail_protection
            self.input_gate = (StreamingSoftGate(hysteresis_db=10, hold_ms=240, release_ms=160,
                speech_threshold=.3, soft_vad=True) if tail_protection else StreamingSoftGate())
        if not hasattr(self, 'noise_rack'):
            self.noise_rack = InputNoiseRack()
        self.cleanup = VoiceCleanup(getattr(self.gui_config, 'hum_filter', 'auto'))
        self.noise_rack.configure(getattr(self.gui_config, 'noise_rack', None))
        self.reset_stream()

    @torch.inference_mode(False)
    @torch.no_grad()
    def reset_stream(self, *, preserve_output_guard=False):
        # Live recovery resets model/DSP history upstream of the transition.
        # Retain the downstream limiter's gain so the transition stays smooth.
        # Startup and stream reconfiguration still use the full default reset.
        self.cleanup.reset()
        self.input_wav.fill(0)
        self.focus_mask = None
        if getattr(self, 'speaker_focus', None) is not None:
            self.speaker_focus.reset()
            self.focus_mask = np.zeros_like(self.input_wav)
        self.pitch_audio.zero_()
        self.input_wav_res.zero_()
        self.sola_buffer.fill(0)
        self.rvc.cache_pitch.zero_()
        self.rvc.cache_pitchf.zero_()
        self.loudness_matcher.reset()
        self.speech_support = StreamingSpeechSupport() if self.tail_protection else None
        self.articulation = (ArticulationContour()
                             if getattr(self.gui_config, 'extra_time', .5) >= 1.5 else None)
        self.content_gain = 1.
        self.input_denoiser.reset()
        self.output_denoiser.reset()
        self.input_gate.reset()
        self.noise_rack.reset()
        # Both states were just reset. Record the configured switches so the
        # first input block does not reset them again and erase a calibration
        # request submitted immediately after startup.
        self.denoise_enabled = (self.gui_config.I_noise_reduce, self.gui_config.O_noise_reduce)
        self.timings_ms = {}
        self.denoise_ms = 0.
        self.sola_similarity = None
        self.sola_offset_samples = 0
        if not preserve_output_guard and hasattr(self, 'output_guard'):
            self.output_guard.reset()

    # DirectML's Conv1d fallback sets tensor version counters. Inference
    # tensors have no counter, so HuBERT fails before the first audio stream
    # opens. no_grad still disables autograd while retaining normal tensors.
    # Explicitly leave an outer inference context (including validation tools)
    # so cached pitch/model state also remains safe to reset between sessions.
    @torch.inference_mode(False)
    @torch.no_grad()
    def process(self, indata):
        process_started = time.perf_counter()
        samples = self.cleanup.apply_input(np.mean(indata, axis=1, dtype=np.float32))
        enabled = (self.gui_config.I_noise_reduce, self.gui_config.O_noise_reduce)
        if enabled[0] != self.denoise_enabled[0]:
            self.input_denoiser.reset()
            self.input_gate.reset()
            self.noise_rack.reset()
        if enabled[1] != self.denoise_enabled[1]:
            self.output_denoiser.reset()
        self.denoise_enabled = enabled
        stage = time.perf_counter()
        focus = getattr(self, 'speaker_focus', None)
        rack_enabled = focus is None and enabled[0] and self.noise_rack.config.enabled
        if focus is not None:
            # One input enhancement stage only. Applying RNNoise or a second
            # gate to extracted speech can drop quiet consonants twice.
            samples = focus.process48(samples)
            self.focus_mask[:-self.block_frame] = self.focus_mask[self.block_frame:]
            self.focus_mask[-self.block_frame:] = focus.mask
        elif rack_enabled:
            samples = self.noise_rack.process_input(samples, self.input_denoiser,
                getattr(self.gui_config, 'denoise_strength', .75))
        elif enabled[0]:
            samples = self.input_denoiser.process(samples, getattr(self.gui_config, 'denoise_strength', .75))
        input_denoise_ms = (time.perf_counter()-stage)*1000
        stage = time.perf_counter()
        if focus is None and not rack_enabled:
            samples = self.input_gate.process(samples, self.gui_config.threhold,
                self.input_denoiser.frame_speech_probabilities if enabled[0] else None)
        gate_ms = (time.perf_counter()-stage)*1000
        stage = time.perf_counter()
        self.input_wav[:-self.block_frame] = self.input_wav[self.block_frame:]
        self.input_wav[-len(samples):] = samples
        resample_input = self.input_wav[-len(samples)-2*self.zc:]
        resampled = self.resampler(torch.from_numpy(resample_input))[160:]
        self.pitch_audio[:-self.block_frame_16k] = self.pitch_audio[self.block_frame_16k:].clone()
        self.pitch_audio[-len(resampled):] = resampled
        if self.config.device.type == 'privateuseone':
            # The complete 16 kHz rolling buffer already exists for CPU RMVPE
            # preprocessing. One small upload avoids a GPU clone, overlapping
            # history assignment and a separate per-block upload on DirectML.
            self.input_wav_res = self.pitch_audio.to(self.config.device)
        else:
            self.input_wav_res[:-self.block_frame_16k] = self.input_wav_res[self.block_frame_16k:].clone()
            self.input_wav_res[-len(resampled):] = resampled.to(self.config.device)
        content = self.input_wav_res
        pitch = self.pitch_audio if self.config.device.type == 'privateuseone' else None
        version = getattr(self.rvc, 'version', None)
        profile = getattr(self.gui_config, 'content_profile', None)
        if self.function == 'vc' and self.articulation is not None and (
                version == 'v2' or (version == 'v1' and profile == 'linked_v1')):
            # Measure on the CPU mirror, without synchronizing the GPU.
            # Keep the rolling buffer and F0 estimator at their original level.
            self.content_gain = content_encoder_gain(self.pitch_audio.numpy(),
                profile=profile, pitch=self.gui_config.pitch)
            if self.content_gain < 1.:
                if pitch is None:
                    pitch = self.input_wav_res
                content = self.input_wav_res * self.content_gain
        input_resample_ms = (time.perf_counter()-stage)*1000
        stage = time.perf_counter()
        if self.function == 'vc':
            model_output = self.rvc.infer(content, self.block_frame_16k,
                self.skip_head, self.return_length, self.gui_config.f0method,
                pitch_audio=pitch)
            model_submit_ms = (time.perf_counter()-stage)*1000
            transfer_started = time.perf_counter()
            generated = self.readback.copy(model_output,
                enabled=getattr(self.gui_config, 'cuda_staging', False))
            readback_wait_ms = (time.perf_counter()-transfer_started)*1000
            # Count only after the read-back completed successfully, while
            # preserving the actual neural output device before CPU DSP.
            self.execution_evidence.observe(content, model_output)
        else:
            generated = None
            model_submit_ms = readback_wait_ms = 0.
        # .cpu() above includes completion of GPU work and transfer. This is a
        # measured stage duration, not a claimed microphone-to-speaker latency.
        model_and_transfer_ms = (time.perf_counter()-stage)*1000
        stage = time.perf_counter()
        if generated is not None:
            if self.resampler2 is not None:
                generated = self.resampler2(generated)
            audio = generated.numpy()
            if not np.isfinite(audio).all():
                raise NonFiniteRender('音色模型返回无效数值')
        else:
            audio = self.input_wav[self.extra_frame:].copy()
        if getattr(self.gui_config, 'quality_alignment', False):
            from .voice_quality import overlap_alignment
            offset, self.sola_similarity = overlap_alignment(audio[:self.sola_buffer_frame+self.sola_search_frame], self.sola_buffer)
        else:
            offset = sola_offset(audio[:self.sola_buffer_frame+self.sola_search_frame], self.sola_buffer)
        self.sola_offset_samples = int(offset)
        audio = audio[offset:]
        if self.speech_support is not None and self.function == 'vc':
            audio[:self.sola_buffer_frame] = blend_speech_overlap(self.sola_buffer,
                audio[:self.sola_buffer_frame], self.fade_in_window, self.sola_similarity)
        else:
            audio[:self.sola_buffer_frame] *= self.fade_in_window
            audio[:self.sola_buffer_frame] += self.sola_buffer * self.fade_out_window
        self.sola_buffer[:] = audio[self.block_frame:self.block_frame+self.sola_buffer_frame]
        mono = audio[:self.block_frame]
        if self.function == 'vc':
            # Match the already aligned output, keeping one causal envelope
            # across blocks. The reference follows the same SOLA offset.
            start = self.extra_frame + offset
            end = start + self.block_frame
            reference = self.input_wav[start:end]
            mono = self.loudness_matcher.process(reference, mono, self.gui_config.rms_mix_rate)
            if self.articulation is not None:
                # Only inspect the overlap already captured for this inference.
                # A short crossfade or a late SOLA match can leave fewer frames.
                mono = self.articulation.process(reference, mono, following=self.input_wav[end:])
            if self.speech_support is not None:
                mono = self.speech_support.process(reference, mono)
        if focus is not None:
            # The model can emit speech-like sound on silent input. Align
            # admission with the actual SOLA offset before either output tap.
            start = self.extra_frame + offset
            mono = mono * self.focus_mask[start:start+self.block_frame]
        output_dsp_ms = (time.perf_counter()-stage)*1000
        stage = time.perf_counter()
        if enabled[1] and self.function == 'vc':
            # A second strong VAD on converted speech can mistake a stylized
            # timbre for noise. Keep the output pass at plain RNNoise strength.
            mono = self.output_denoiser.process(mono, .5)
        output_denoise_ms = (time.perf_counter()-stage)*1000
        stage = time.perf_counter()
        if rack_enabled and self.function == 'vc':
            mono = self.noise_rack.guard_output(mono)
        if self.function == 'vc':
            mono = self.cleanup.apply_output(reference, mono)
        silence_guard_ms = (time.perf_counter()-stage)*1000
        output = np.repeat(mono[:,None], self.gui_config.channels, axis=1)
        self.denoise_ms = input_denoise_ms + output_denoise_ms + silence_guard_ms
        self.timings_ms = dict(input_denoise=input_denoise_ms, gate=gate_ms,
            input_resample=input_resample_ms, model_and_transfer=model_and_transfer_ms,
            model_submit=model_submit_ms, readback_wait=readback_wait_ms,
            output_dsp=output_dsp_ms, output_denoise=output_denoise_ms, silence_guard=silence_guard_ms,
            total=(time.perf_counter()-process_started)*1000)
        return output
