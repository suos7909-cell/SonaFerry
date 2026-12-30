"""Independent compatibility worker; optionally launched by a prepared runtime."""
import argparse
import json
import os
from pathlib import Path
import sys

if not getattr(sys, 'frozen', False):
    sys.path[:0] = [str(Path(__file__).resolve().parent/'src'),
                   str(Path(__file__).resolve().parent/'engine')]


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--app-root', required=True, type=Path)
    parser.add_argument('--import-check', action='store_true')
    parser.add_argument('--offline-model-check', action='store_true')
    parser.add_argument('--model-acceptance', action='store_true')
    parser.add_argument('--acceptance-output', type=Path)
    parser.add_argument('--input-wav', type=Path)
    parser.add_argument('--stress-seconds', type=float, default=30)
    parser.add_argument('--past-context-seconds', type=float, default=.5)
    parser.add_argument('--block-ms', type=int, choices=(80,100,120,160,200,240,320,400,480), default=200)
    parser.add_argument('--f0-method', choices=('rmvpe','fcpe','pm'), default='rmvpe')
    parser.add_argument('--voice-id', choices=('both','free_male','rvc_1e06a35d8669464f72e4'), default='both')
    parser.add_argument('--directml-import-check', action='store_true')
    parser.add_argument('--backend', choices=('auto', 'cpu', 'directml', 'cuda11', 'cuda12'), default='cpu')
    parser.add_argument('--device-index', type=int, default=-1)
    args = parser.parse_args()
    root = args.app_root.resolve(strict=True)
    if not (root / 'data/compat-test.json').is_file():
        raise ValueError('Compatibility test resources required')
    os.environ.update(HF_HUB_OFFLINE='1', TRANSFORMERS_OFFLINE='1', HF_HUB_DISABLE_TELEMETRY='1',
                      OPENBLAS_NUM_THREADS='1', OMP_NUM_THREADS='1', MKL_NUM_THREADS='1')
    os.environ['VOICE_STUDIO_ASSETS'] = str(root.parent / 'assets')
    # Explicitly scoped to this test executable; production integrity checks
    # and production launchers do not use this resource-root adapter.
    from voice_studio import domain
    domain.app_root = lambda: root
    for stream in (sys.stdin, sys.stdout, sys.stderr):
        if hasattr(stream, 'reconfigure'):
            stream.reconfigure(encoding='utf-8', errors='replace')
    from voice_studio.worker import main as run
    if args.model_acceptance:
        if args.acceptance_output is None:
            parser.error('--model-acceptance requires --acceptance-output')
        from voice_studio.model_acceptance import run as check
        protocol = sys.stdout
        sys.stdout = sys.stderr
        result = check(root, args.acceptance_output, backend=args.backend, index=args.device_index,
            f0method=args.f0_method, seconds=args.stress_seconds, voice=args.voice_id, input_wav=args.input_wav,
            past_context_seconds=args.past_context_seconds, block_ms=args.block_ms)
        print(json.dumps(result,ensure_ascii=False),file=protocol,flush=True)
        if not result['passed']: raise SystemExit(1)
        return
    if args.directml_import_check:
        import torch, torch_directml
        adapter_error = None
        try:
            count = torch_directml.device_count()
        except Exception as error:
            count, adapter_error = 0, type(error).__name__
        print(json.dumps(dict(directml_imports_ready=True,torch=torch.__version__,
            directml_devices=count,adapter_probe_error=adapter_error,
            audio_opened=False,gpu_inference_tested=False)),flush=True)
        return
    if args.import_check:
        from voice_studio.kernel import RealtimeKernel
        from voice_studio.audio_device_ids import _WasapiApi
        import sounddevice
        import ctypes
        import numpy as np
        from voice_studio.voice_quality import OutputLevelProcessor, StreamingLoudnessMatcher
        checked = OutputLevelProcessor().process(np.zeros((480, 2), dtype=np.float32))
        StreamingLoudnessMatcher().process(np.zeros(480, np.float32), checked[:, 0], .5)
        ctypes.CDLL(str(root / 'data/native/rnnoise.dll'))
        _WasapiApi(sounddevice)
        print(json.dumps(dict(imports_ready=True, wasapi_api_ready=True, audio_opened=False)), flush=True)
        return
    if args.offline_model_check:
        # Exercise the shipped models and native DSP using generated samples.
        # No PortAudio device enumeration, stream, microphone or speaker is used.
        from types import SimpleNamespace
        import numpy as np
        import torch
        from voice_studio.compat_offline import verify_resources
        from voice_studio.worker import prepare_engine, select_backend
        verify_resources(root)
        RealtimeKernel = prepare_engine(root.parent / 'assets')
        torch.set_num_threads(2)
        kernel = RealtimeKernel()
        device, dtype, device_name = select_backend(args.backend, args.device_index)
        if args.backend == 'directml' and device.type != 'privateuseone':
            raise RuntimeError('DirectML validation requires an actual GPU; CPU fallback is forbidden')
        kernel.config = SimpleNamespace(device=device, is_half=False, directml_cpu_pitch=True)
        kernel.function = 'vc'
        kernel.get_device_samplerate = lambda: 48000
        kernel.get_device_channels = lambda: 2
        checked = []
        models = [model for model in domain.read_catalog() if model.free]
        if {model.id for model in models} != domain.FREE_MODELS:
            raise ValueError('Bundled free voices do not match the catalog')
        for model in models:
            kernel.gui_config = SimpleNamespace(pth_path=model.weights, index_path='', pitch=0,
                formant=0, index_rate=0, rms_mix_rate=1, block_time=.2, crossfade_time=.04,
                content_profile=domain.content_profile(model.sha256),
                extra_time=1.5 if model.id == domain.NUOMI_ID else .5, threhold=-55, I_noise_reduce=True, O_noise_reduce=False,
                denoise_strength=.75, f0method='rmvpe')
            for mode in ('off', 'soft_gate', 'jing', 'gtcrn'):
                expected_mode = 'soft_gate' if mode == 'off' else mode
                kernel.gui_config.noise_rack = dict(enabled=mode != 'off', threshold_db=-48,
                    mode=expected_mode,
                    noise_profile=[1e-5]*16 if mode == 'jing' else None, profile_version=2,
                    strength=85 if mode == 'gtcrn' else 25)
                kernel.setup()
                if kernel.noise_rack.config.mode != expected_mode:
                    raise ValueError('Offline check did not activate the requested processor')
                samples = (.05 * np.sin(2 * np.pi * 220 * np.arange(kernel.block_frame) / 48000)).astype(np.float32)[:, None]
                peak = 0.0
                with torch.no_grad():
                    for _ in range(3):
                        output = kernel.process(samples)
                        if output.shape != (kernel.block_frame, 2) or not np.isfinite(output).all():
                            raise ValueError('Invalid offline inference output')
                        peak = max(peak, float(np.max(np.abs(output))))
                if peak <= 1e-8:
                    raise ValueError('Offline inference produced only silence')
                snapshot = kernel.noise_rack.snapshot()
                if mode == 'gtcrn' and not snapshot.get('neural_ready'):
                    raise ValueError('GTCRN graph was not exercised by the offline check')
                checked.append(dict(model=model.id, blocks=3, peak=peak, noise_rack=mode != 'off',
                    noise_rack_mode=mode, actual_processor=snapshot.get('active_processor'),
                    neural_graph_loaded=snapshot.get('neural_ready', False), synthetic_profile=mode == 'jing'))
        # Warmup is followed by reset and reused by live startup. Verify that
        # persistent buffers did not become inference-only tensors as well.
        kernel.reset_stream()
        if torch.is_inference(kernel.input_wav_res) or torch.is_inference(kernel.pitch_audio):
            raise RuntimeError('Persistent streaming tensors cannot be inference-only')
        print(json.dumps(dict(offline_model_check=checked, backend=args.backend,
            device=str(device), device_name=device_name, gpu_inference_tested=device.type in {'privateuseone','cuda'},
            audio_opened=False, network_required=False)), flush=True)
        return
    run()


if __name__ == '__main__':
    main()
