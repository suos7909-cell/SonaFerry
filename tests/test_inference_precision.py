"""Worker precision policy without model loading, GPU jobs or audio devices."""
from dataclasses import asdict, replace
import io
import json
from pathlib import Path
import queue
import sys
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch, sentinel

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "engine"))

from voice_studio import worker
from voice_studio.domain import AudioSettings


class InferencePrecisionTests(unittest.TestCase):
    def select(self, precision, backend, *, modern=True, backend_half=True):
        session = worker.Session.__new__(worker.Session)
        session.settings = SimpleNamespace(component="auto", device_index=-1,
                                           inference_precision=precision)
        session.cancel = threading.Event()
        session._prepare_backend = Mock()
        device = SimpleNamespace(type=backend, index=0)
        backend_dtype = sentinel.float16 if backend == "cuda" and backend_half else sentinel.float32
        torch = SimpleNamespace(float16=sentinel.float16, float32=sentinel.float32)
        if modern:
            torch.backends = SimpleNamespace(
                cuda=SimpleNamespace(matmul=SimpleNamespace(fp32_precision="tf32")),
                cudnn=SimpleNamespace(fp32_precision="tf32",
                    conv=SimpleNamespace(fp32_precision="tf32"),
                    rnn=SimpleNamespace(fp32_precision="tf32")),
            )
        else:
            torch.backends = SimpleNamespace(
                cuda=SimpleNamespace(matmul=SimpleNamespace(allow_tf32=True)),
                cudnn=SimpleNamespace(allow_tf32=True),
            )
        with patch.object(worker, "select_backend", return_value=(device, backend_dtype, backend)), \
                patch.object(worker, "emit"):
            result = session._select_and_prepare_backend(None, torch)
        return session, result, torch

    def test_cuda_float32_reaches_preparation_and_returned_backend_identity(self):
        session, result, torch = self.select("float32", "cuda")
        self.assertIs(result[1], sentinel.float32)
        self.assertIs(session._prepare_backend.call_args.args[3], sentinel.float32)
        self.assertEqual(torch.backends.cuda.matmul.fp32_precision, "ieee")
        self.assertEqual(torch.backends.cudnn.conv.fp32_precision, "ieee")
        self.assertEqual(torch.backends.cudnn.rnn.fp32_precision, "ieee")

    def test_older_supported_torch_disables_tf32_without_mixing_precision_apis(self):
        _, _, torch = self.select("float32", "cuda", modern=False)
        self.assertFalse(torch.backends.cuda.matmul.allow_tf32)
        self.assertFalse(torch.backends.cudnn.allow_tf32)
        self.assertFalse(hasattr(torch.backends.cuda.matmul, "fp32_precision"))

    def test_cuda_float16_is_an_explicit_reversible_choice(self):
        session, result, torch = self.select("float16", "cuda")
        self.assertIs(result[1], sentinel.float16)
        self.assertIs(session._prepare_backend.call_args.args[3], sentinel.float16)
        self.assertEqual(torch.backends.cuda.matmul.fp32_precision, "tf32")

    def test_half_request_never_forces_unsupported_cpu_or_directml_half_path(self):
        for backend in ("cpu", "privateuseone"):
            with self.subTest(backend=backend):
                session, result, _ = self.select("float16", backend)
                self.assertIs(result[1], sentinel.float32)
                self.assertIs(session._prepare_backend.call_args.args[3], sentinel.float32)

    def test_half_request_respects_cuda_backend_float32_restriction(self):
        session, result, torch = self.select("float16", "cuda", backend_half=False)
        self.assertIs(result[1], sentinel.float32)
        self.assertIs(session._prepare_backend.call_args.args[3], sentinel.float32)
        self.assertEqual(torch.backends.cuda.matmul.fp32_precision, "ieee")

    def test_precision_change_requires_stop_before_touching_live_model(self):
        session = worker.Session.__new__(worker.Session)
        session.settings = AudioSettings(inference_precision="float32")
        session.commands = queue.Queue()
        session.commands.put(dict(command="parameters", settings=asdict(
            replace(session.settings, inference_precision="float16"))))
        session.model = SimpleNamespace(index=None)
        session.kernel = SimpleNamespace(rvc=Mock(), gui_config=SimpleNamespace(), noise_rack=None)
        session.output_levels = None
        with patch.object(worker, "entitlement", return_value=None), \
                patch.object(worker, "emit") as emitted:
            session._parameters()
        self.assertEqual(session.settings.inference_precision, "float32")
        session.kernel.rvc.change_key.assert_not_called()
        self.assertTrue(any(call.args[0] == "error" and "停止" in call.kwargs["message"]
                            for call in emitted.call_args_list))


class RmvpePrecisionTests(unittest.TestCase):
    """Exercise the real constructor and real parameter dtypes without CUDA I/O."""
    def create(self, requested_half, selected_dtype, *, selected_type="cuda"):
        import torch
        from infer import rmvpe
        from configs import config

        model = torch.nn.Linear(2, 2)
        checkpoint = model.state_dict()
        selected = torch.device("cuda:0" if selected_type == "cuda" else "cpu")
        mel = Mock()
        mel.to.return_value = mel
        with patch.object(rmvpe, "_resolve_rmvpe_path", return_value="memory-only.pt"), \
                patch.object(config, "get_device_dtype_sm", return_value=(selected, selected_dtype, 8.9, 16)) as validate, \
                patch.object(rmvpe, "MelSpectrogram", return_value=mel), \
                patch.object(rmvpe, "E2E", return_value=model), \
                patch.object(torch, "load", return_value=checkpoint), \
                patch.object(model, "to", return_value=model):
            result = rmvpe.RMVPE("memory-only.pt", requested_half, device="cuda:0")
        validate.assert_called_once_with(0)
        return result

    def test_explicit_float32_is_not_overwritten_by_half_capable_cuda(self):
        import torch
        result = self.create(False, torch.float16)
        self.assertFalse(result.is_half)
        self.assertEqual(next(result.model.parameters()).dtype, torch.float32)

    def test_requested_half_remains_supported_on_half_capable_cuda(self):
        import torch
        result = self.create(True, torch.float16)
        self.assertTrue(result.is_half)
        self.assertEqual(next(result.model.parameters()).dtype, torch.float16)

    def test_backend_precision_restriction_and_cpu_fallback_still_win(self):
        import torch
        for selected_type in ("cuda", "cpu"):
            with self.subTest(selected_type=selected_type):
                result = self.create(True, torch.float32, selected_type=selected_type)
                self.assertFalse(result.is_half)
                self.assertEqual(next(result.model.parameters()).dtype, torch.float32)
                self.assertEqual(str(result.device), "cuda:0" if selected_type == "cuda" else "cpu")


class Cuda13WorkerTests(unittest.TestCase):
    def test_cuda13_explicit_selection_uses_cuda_and_does_not_fall_back_silently(self):
        import torch
        from configs import config
        device = torch.device("cuda:0")
        arithmetic = torch.ones(8)
        with patch.object(torch.cuda, "is_available", return_value=True), \
                patch.object(config, "get_device_dtype_sm", return_value=(device, torch.float16, 8.9, 16)), \
                patch.object(torch.cuda, "get_device_name", return_value="memory-only-cuda"), \
                patch.object(torch, "ones", return_value=arithmetic):
            actual, dtype, _ = worker.select_backend("cuda13", 0)
        self.assertEqual(str(actual), "cuda:0")
        self.assertEqual(dtype, torch.float16)
        with patch.object(torch.cuda, "is_available", return_value=False):
            with self.assertRaisesRegex(RuntimeError, "CUDA"):
                worker.select_backend("cuda13", -1)

    def test_start_protocol_preserves_cuda13_runtime_identity(self):
        session = SimpleNamespace(cancel=threading.Event(), active=False, asset_root="memory-only",
            settings=SimpleNamespace(index_rate=0),
            thread=SimpleNamespace(ident=None, start=Mock(), is_alive=lambda: False))
        request = dict(command="start", settings={}, asset_root="memory-only", runtime_component="cuda13")
        stream = io.StringIO(json.dumps(request) + "\n" + json.dumps(dict(command="exit")) + "\n")
        with patch.object(worker, "Session", return_value=session), \
                patch.object(worker, "prepare_engine"), patch.object(worker, "emit"), \
                patch.object(sys, "stdin", stream), patch.object(sys, "stdout", io.StringIO()):
            worker.main()
        self.assertEqual(session.runtime_component_id, "cuda13")
        session.thread.start.assert_called_once()

    def test_auto_retry_keeps_cuda13_runtime_family(self):
        session = worker.Session.__new__(worker.Session)
        session.settings = SimpleNamespace(component="auto", device_index=-1,
                                           inference_precision="float32")
        session.runtime_component_id = "cuda13"
        session.cancel = threading.Event()
        session._prepare_backend = Mock(side_effect=[RuntimeError("bounded fake warmup failure"), None])
        device0, device1 = (SimpleNamespace(type="cuda", index=n) for n in (0, 1))
        torch = SimpleNamespace(float16=sentinel.float16, float32=sentinel.float32,
            cuda=SimpleNamespace(empty_cache=Mock()),
            backends=SimpleNamespace(
                cuda=SimpleNamespace(matmul=SimpleNamespace(allow_tf32=True)),
                cudnn=SimpleNamespace(allow_tf32=True)))
        choices = [(device0, sentinel.float16, "fake-cuda-0"),
                   (device1, sentinel.float16, "fake-cuda-1")]
        with patch.object(worker, "select_backend", side_effect=choices) as select, \
                patch.object(worker, "inspect_accelerators", return_value=[
                    dict(backend="cuda", index=0), dict(backend="cuda", index=1)]), \
                patch.object(worker, "emit"), patch.object(worker, "_cached_kernel", None):
            session._select_and_prepare_backend(None, torch)
        self.assertEqual(select.call_args_list[1].args[:2], ("cuda13", 1))


if __name__ == "__main__":
    unittest.main()
