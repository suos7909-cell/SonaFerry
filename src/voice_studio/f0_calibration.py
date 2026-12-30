"""Bounded, stopped-stream CPU-thread calibration of the existing F0 model.

No estimator/device substitution, microphone access or audio-route changes.
The probe checks numerical F0 continuity and completed *whole-kernel* times;
it is not a listening test or a sustained-load acceptance result.
"""
from collections import OrderedDict
import hashlib
import json
import os
from pathlib import Path
import time

from .f0_policy import enumerate_f0_candidates, assess_f0_trial, choose_f0_candidate

_cache = OrderedDict()


def forget_calibration(report):
    """Invalidate a cached choice when the subsequent full warmup fails."""
    _cache.pop(report.get('environment_key'), None)


def _identity(kernel, torch):
    rvc = kernel.rvc
    path = Path(rvc.pth_path)
    stat = path.stat()
    controls = {key: getattr(kernel.gui_config, key, None) for key in (
        'pitch', 'formant', 'block_time', 'extra_time', 'crossfade_time',
        'I_noise_reduce', 'O_noise_reduce', 'denoise_strength', 'threhold',
        'rms_mix_rate', 'f0method', 'noise_rack', 'tail_protection')}
    pitch_weights = Path(os.environ.get('VOICE_STUDIO_ASSETS', ''))/'rmvpe/rmvpe.pt'
    pitch_identity = None
    if pitch_weights.is_file():
        pitch_stat = pitch_weights.stat()
        pitch_identity = dict(path=str(pitch_weights.resolve()), size=pitch_stat.st_size,
            modified_ns=pitch_stat.st_mtime_ns)
    data = dict(model=str(path.resolve()), size=stat.st_size, modified_ns=stat.st_mtime_ns,
        device=str(kernel.config.device), dtype=str(getattr(rvc, 'is_half', False)),
        torch_version=str(torch.__version__), cpu_count=os.cpu_count(), controls=controls,
        pitch_protection=getattr(kernel.config, 'pitch_protection', 'off'),
        pitch_weights=pitch_identity)
    return hashlib.sha256(json.dumps(data, sort_keys=True, default=str).encode()).hexdigest()


def _f0_matches(np, reference, current):
    if len(reference) != len(current):
        return False
    for (old_coarse, old), (new_coarse, new) in zip(reference, current):
        if (old.shape != new.shape or not np.isfinite(new).all()
                or not np.array_equal(old_coarse, new_coarse)
                or not np.array_equal(old > 0, new > 0)):
            return False
        voiced = old > 0
        if voiced.any() and np.max(np.abs(1200*np.log2(new[voiced]/old[voiced]))) > 1:
            return False
    return True


def calibrate_f0_threads(kernel, np, torch, *, cancelled=None, budget_seconds=8.):
    """Choose only same-method/same-CPU thread variants with a >=5% gain.

    Trials execute before streams open. All other estimator/device candidates
    remain explicitly rejected pending separate quality/execution evidence.
    A failed/slow calibration restores the original thread count and normal
    warmup/adaptive buffering remains authoritative.
    """
    report = dict(schema='voxmod.f0-calibration.v1', status='skipped',
        scope='startup_synthetic_numerical_probe', listening_verified=False,
        sustained_load_verified=False, method_changed=False, device_changed=False,
        timing_scope='completed_kernel_including_readback_excluding_device_buffers_and_output_guard',
        selected_threads=None, trials=[])
    rvc = getattr(kernel, 'rvc', None)
    predictor = getattr(rvc, 'model_rmvpe', None)
    if (getattr(kernel.gui_config, 'f0method', None) != 'rmvpe'
            or str(getattr(predictor, 'device', 'unknown')) != 'cpu'
            or not hasattr(torch, 'get_num_threads') or not getattr(rvc, 'if_f0', 0)):
        report['reason'] = 'existing_cpu_rmvpe_not_active'
        return report
    if str(kernel.config.device).split(':', 1)[0] == 'cpu':
        # Global Torch threads also govern CPU HuBERT/synthesis. Real-speech
        # replay showed that a faster F0-only thread count can slow that chain.
        report['reason'] = 'cpu_main_model_retains_existing_threads_pending_real_speech_profile'
        return report
    baseline_threads = torch.get_num_threads()
    selected_threads = baseline_threads
    report['selected_threads'] = baseline_threads
    try:
        key = _identity(kernel, torch)
        report['environment_key'] = key
        if key in _cache:
            cached = _cache[key]
            selected_threads = cached['selected_threads']
            torch.set_num_threads(selected_threads)
            _cache.move_to_end(key)
            return {**cached, 'status': 'cached_pending_normal_warmup'}
        candidates = enumerate_f0_candidates(kernel.config.device, method='rmvpe',
            directml_cpu_pitch=True, cpu_threads=baseline_threads,
            rmvpe_onnx_available=(Path(os.environ.get('VOICE_STUDIO_ASSETS', ''))/'rmvpe/rmvpe.onnx').is_file())
        baseline_id = candidates[0].id
        # Try the nearby thread setting before a potentially costly single-
        # thread whole-model CPU trial. The baseline remains first.
        candidates = (candidates[0], *sorted(candidates[1:],
            key=lambda c: (c.requires_quality_review, abs(c.cpu_threads-baseline_threads))))
        # Six measured blocks follow two priming blocks. Vary voiced energy and
        # frequency; this is a deterministic numerical probe, not real speech.
        frames = kernel.block_frame
        phase = np.arange(frames, dtype=np.float32)/48000
        probes = [(np.float32(.025 if i % 4 != 3 else .0001) *
                   np.sin(np.float32(2*np.pi*(110+23*(i % 5)))*phase))[:, None]
                  for i in range(8)]
        report['probe_input_sha256'] = hashlib.sha256(b''.join(p.tobytes() for p in probes)).hexdigest()
        report['f0_consistency_gate'] = dict(exact_voicing_and_coarse_bins=True, max_voiced_cents=1.)
        reference = None
        started = time.perf_counter()
        for candidate in candidates:
            timings, values, finite, execution = [], [], True, False
            error = None
            allowed = (candidate.method == 'rmvpe' and candidate.device == 'cpu'
                and candidate.available and candidate.cpu_threads <= (os.cpu_count() or 1))
            if allowed:
                try:
                    if candidate.id != baseline_id and time.perf_counter()-started >= budget_seconds:
                        raise TimeoutError('calibration_time_budget_exhausted')
                    if cancelled is not None and cancelled():
                        raise InterruptedError('calibration_cancelled')
                    torch.set_num_threads(candidate.cpu_threads)
                    kernel.reset_stream()
                    for i, samples in enumerate(probes):
                        if cancelled is not None and cancelled():
                            raise InterruptedError('calibration_cancelled')
                        tick = time.perf_counter()
                        audio = kernel.process(samples)
                        duration = (time.perf_counter()-tick)*1000
                        finite = finite and audio.shape == (frames, kernel.gui_config.channels) and bool(np.isfinite(audio).all())
                        if i >= 2:
                            timings.append(duration)
                            values.append((rvc.cache_pitch.detach().cpu().numpy().copy(),
                                           rvc.cache_pitchf.detach().cpu().numpy().copy()))
                        if time.perf_counter()-started >= budget_seconds and i < 7:
                            raise TimeoutError('calibration_time_budget_exhausted')
                    execution = str(getattr(predictor, 'device', 'unknown')) == 'cpu'
                except Exception as exc:
                    error = type(exc).__name__ + ': ' + str(exc)
            else:
                error = 'candidate_not_enabled_without_separate_quality_and_execution_review'
            if candidate.id == baseline_id and len(values) == 6 and finite:
                reference = values
            consistent = reference is not None and _f0_matches(np, reference, values)
            assessment = assess_f0_trial(candidate, timings, block_ms=frames/48,
                finite_output=finite, f0_consistent=consistent, execution_verified=execution)
            assessment['completed_kernel_ms'] = timings
            if error:
                assessment['rejection_reasons'].append(error)
                assessment['accepted'] = False
            report['trials'].append(assessment)
        try:
            selected_id = choose_f0_candidate(report['trials'], baseline_id=baseline_id)
            selected_threads = next(c.cpu_threads for c in candidates if c.id == selected_id)
            if selected_id != baseline_id:
                # Short sweeps can rank differently under transient host load.
                # Recheck both the baseline and winner before changing threads.
                confirmations = []
                for candidate in (candidates[0], next(c for c in candidates if c.id == selected_id)):
                    torch.set_num_threads(candidate.cpu_threads)
                    kernel.reset_stream()
                    measured, observed, finite = [], [], True
                    for i, samples in enumerate(probes):
                        if cancelled is not None and cancelled():
                            raise InterruptedError('calibration_cancelled')
                        if time.perf_counter()-started >= budget_seconds:
                            raise TimeoutError('confirmation_time_budget_exhausted')
                        tick = time.perf_counter()
                        audio = kernel.process(samples)
                        duration = (time.perf_counter()-tick)*1000
                        finite = finite and audio.shape == (frames, kernel.gui_config.channels) and bool(np.isfinite(audio).all())
                        if i >= 2:
                            measured.append(duration)
                            observed.append((rvc.cache_pitch.detach().cpu().numpy().copy(),
                                             rvc.cache_pitchf.detach().cpu().numpy().copy()))
                    confirmation = assess_f0_trial(candidate, measured, block_ms=frames/48,
                        finite_output=finite, f0_consistent=_f0_matches(np, reference, observed),
                        execution_verified=str(getattr(predictor, 'device', 'unknown')) == 'cpu')
                    confirmation['completed_kernel_ms'] = measured
                    confirmations.append(confirmation)
                report['confirmation_trials'] = confirmations
                baseline_check, winner_check = confirmations
                repeat_gain = (baseline_check['timings'] is not None and winner_check['timings'] is not None
                    and winner_check['timings']['p95_ms'] < baseline_check['timings']['p95_ms']*.95)
                if not (winner_check['accepted'] and baseline_check['f0_consistent']
                        and baseline_check['finite_output'] and repeat_gain):
                    selected_threads = baseline_threads
                    report.update(status='baseline_retained', reason='gain_not_reproduced_in_confirmation')
                    return report
                report['selection_approved_by_repeat'] = True
            report.update(status='calibrated_pending_normal_warmup', selected_id=selected_id,
                selected_threads=selected_threads)
            _cache[key] = dict(report)
            while len(_cache) > 8:
                _cache.popitem(last=False)
        except ValueError:
            report.update(status='baseline_retained', reason='no_candidate_passed_all_gates')
    except Exception as exc:
        report.update(status='baseline_retained', reason=type(exc).__name__ + ': ' + str(exc))
        selected_threads = baseline_threads
    finally:
        torch.set_num_threads(selected_threads)
        kernel.reset_stream()
    return report
