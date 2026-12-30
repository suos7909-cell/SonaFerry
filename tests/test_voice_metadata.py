"""Voice editorial metadata must never cross a checkpoint identity boundary."""
import importlib
import importlib.util
import contextlib
import io
import hashlib
import json
from pathlib import Path
import pickle
import sys
import tempfile
from types import SimpleNamespace
import unittest
import wave
import zipfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))


class VoiceMetadataTests(unittest.TestCase):
    def module(self):
        self.assertIsNotNone(importlib.util.find_spec("voice_studio.voice_metadata"),
                             "A checkpoint-bound metadata reader is required")
        return importlib.import_module("voice_studio.voice_metadata")

    def model(self, **changes):
        values = dict(id="voice_a", sha256="a" * 64, name="Original voice",
                      subtitle="Original description", gender="male", category="女声",
                      aliases=("Legacy name",), preview=None)
        return SimpleNamespace(**(values | changes))

    def write_metadata(self, root, **changes):
        row = dict(id="voice_a", sha256="a" * 64, source_name="archive_label",
                   source_url="", author="", license="未记录", aliases=["Source alias"],
                   traits=["基频中位数 125 Hz"], review_status="acoustic_analysis_only",
                   artwork="voice-art/voice_a.svg") | changes
        (root / "voice-metadata.json").write_text(
            json.dumps(dict(schema_version=1, voices=[row])), encoding="utf-8")
        (root / "voice-art").mkdir(exist_ok=True)
        (root / "voice-art/voice_a.svg").write_text("<svg/>", encoding="utf-8")

    def test_overlay_matches_both_id_and_checkpoint(self):
        metadata = self.module()
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            self.write_metadata(root)
            known = metadata.voice_details(self.model(), data_root=root)
            self.assertEqual(known["source_name"], "archive_label")
            self.assertIn("Source alias", known["aliases"])
            changed = metadata.voice_details(self.model(sha256="b" * 64), data_root=root)
            self.assertEqual(changed["source_name"], "")
            self.assertEqual(changed["traits"], [])
            self.assertEqual(changed["review_status"], "awaiting_review")
            self.assertEqual(changed["artwork"], "")

    def test_category_normalizes_by_voice_type_without_changing_identity(self):
        metadata = self.module()
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            self.assertEqual(metadata.voice_details(self.model(), data_root=root)["category"], "男声")
            self.assertEqual(metadata.voice_details(self.model(gender="female"), data_root=root)["category"], "女声")
            self.assertEqual(metadata.voice_details(self.model(gender="cute", category="角色"), data_root=root)["category"], "角色")
            self.assertEqual(metadata.voice_details(self.model(gender="other"), data_root=root)["category"], "特色")

    def test_preview_uses_actual_model_path_and_actual_wav_duration(self):
        metadata = self.module()
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            self.write_metadata(root)
            missing = metadata.voice_details(self.model(preview="missing.wav"), data_root=root)
            self.assertFalse(missing["preview_available"])
            self.assertEqual(missing["preview_duration"], 0)
            (root / "previews").mkdir()
            with wave.open(str(root / "previews/test.wav"), "wb") as wav:
                wav.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
                wav.writeframes(b"\x00\x00" * 8000)
            available = metadata.voice_details(self.model(preview="test.wav"), data_root=root)
            self.assertTrue(available["preview_available"])
            self.assertEqual(available["preview_duration"], .5)

    def test_unsafe_paths_and_malformed_sidecar_cannot_attach_media(self):
        metadata = self.module()
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            self.write_metadata(root, artwork="../secret.svg")
            details = metadata.voice_details(self.model(preview="../secret.wav"), data_root=root)
            self.assertEqual(details["artwork"], "")
            self.assertFalse(details["preview_available"])
            (root / "voice-metadata.json").write_text("invalid", encoding="utf-8")
            self.assertEqual(metadata.voice_details(self.model(), data_root=root)["source_name"], "")

    def test_cached_catalog_preview_cannot_inherit_another_clips_statistics(self):
        metadata = self.module()
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            self.write_metadata(root, preview="canonical-local-review.wav",
                                acoustic_analysis=dict(median_f0_hz=220, checkpoint_correspondence_verified=True),
                                preview_origin="local_synthetic_reference_conversion")
            details = metadata.voice_details(self.model(preview="legacy-preview.wav"), data_root=root)
            self.assertEqual(details["acoustic_analysis"], {})
            self.assertEqual(details["traits"], [])
            self.assertNotEqual(details["preview_origin"], "local_synthetic_reference_conversion")

    def test_shipped_inventory_and_artwork_cover_exact_current_catalog(self):
        metadata = self.module()
        catalog = json.loads((ROOT / "data/catalog.json").read_text(encoding="utf-8"))["models"]
        starters = json.loads((ROOT / 'data/starter-voices.json').read_text(encoding='utf-8'))['models']
        catalog += starters
        sidecar = json.loads((ROOT / "data/voice-metadata.json").read_text(encoding="utf-8"))
        self.assertEqual({(m["id"], m["sha256"]) for m in catalog},
                         {(m["id"], m["sha256"]) for m in sidecar["voices"]})
        self.assertEqual(len(list((ROOT / "data/voice-art").glob("*.svg"))), len(catalog))
        for row in catalog:
            details = metadata.voice_details(SimpleNamespace(**row), data_root=ROOT / "data")
            self.assertTrue(details["artwork"].startswith("../voice-art/"))
            self.assertEqual(details["license"], "MIT" if row in starters else "未记录")
            self.assertIn(details["category"], ("男声", "女声", "角色", "特色"))

    def script(self, name):
        spec = importlib.util.spec_from_file_location(name, ROOT / "scripts" / (name + ".py"))
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module

    def test_regeneration_preserves_catalog_correction_evidence(self):
        generator = self.script("prepare_voice_assets")
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            for directory in ("data/models", "data/previews", "data/avatars"):
                (root / directory).mkdir(parents=True)
            model = dict(id="voice_a", sha256="a" * 64, filename="test.pth", name="Original voice", subtitle="Original voice",
                         aliases=[], gender="male", category="女声", version="v1", sample_rate=40000,
                         preview=None, avatar=None)
            (root / "data/catalog.json").write_text(json.dumps(dict(models=[model])), encoding="utf-8")
            with zipfile.ZipFile(root / "data/models/test.pth", "w") as archive:
                archive.writestr("source_label/data.pkl", pickle.dumps(dict(sr="48k", version="v2"), protocol=2))
            with contextlib.redirect_stdout(io.StringIO()):
                generator.prepare(root, correct_catalog=True)
            first = json.loads((root / "data/voice-metadata.json").read_text(encoding="utf-8"))
            self.assertEqual(len(first["inventory"]["catalog_corrections"]), 3)
            with contextlib.redirect_stdout(io.StringIO()):
                generator.prepare(root, correct_catalog=True)
            second = json.loads((root / "data/voice-metadata.json").read_text(encoding="utf-8"))
            self.assertEqual(second["inventory"]["catalog_corrections"], first["inventory"]["catalog_corrections"])

    def test_supplied_reference_does_not_invent_tts_provenance(self):
        generator = self.script("generate_voice_previews")
        self.assertTrue(hasattr(generator, "reference_provenance"), "Reference origin must be explicit")
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "reference.wav"
            path.write_bytes(b"local source")
            details = generator.reference_provenance(path, Path(folder), 2, synthetic=False)
            self.assertEqual(details["source"], "User-supplied local WAV")
            self.assertEqual(details["voice"], "")
            self.assertEqual(details["text"], "")

    def test_sample_naming_keeps_identity_and_original_role_name(self):
        generator = self.script("prepare_voice_assets")
        self.assertTrue(hasattr(generator, "sample_naming"), "Neutral sample names need explicit measured rationale")
        model = dict(id="stable_id", sha256="a" * 64, name="角色音色-01", subtitle="角色音色-01",
                     gender="cute", category="角色", aliases=["uma-Copano_Rickey"])
        identity = (model["id"], model["sha256"])
        rationale = generator.sample_naming(model, dict(median_f0_hz=220), enabled=True)
        self.assertEqual((model["id"], model["sha256"]), identity)
        self.assertEqual(model["name"], "样本中音区-青弦")
        self.assertIn("角色音色-01", model["aliases"])
        self.assertIn("uma-Copano_Rickey", model["aliases"])
        self.assertEqual(rationale["median_f0_hz"], 220)
        self.assertFalse(rationale["listening_review_completed"])
        self.assertTrue(rationale["nickname_is_editorial_alias"])

    def test_standardizing_existing_previews_preserves_completed_conversions(self):
        generator = self.script("generate_voice_previews")
        self.assertTrue(hasattr(generator, "select_preview_models"), "Existing auditions need explicit safe selection")
        missing = self.model(id="missing", preview=None)
        legacy = self.model(id="legacy", preview="legacy-preview4.wav")
        complete = self.model(id="complete", preview="complete-local-review.wav")
        self.assertEqual(generator.select_preview_models([missing, legacy, complete], 65), [missing])
        self.assertEqual(generator.select_preview_models([missing, legacy, complete], 65, include_existing=True), [missing, legacy])

    def test_reference_changes_cannot_overwrite_an_existing_generation_report(self):
        generator = self.script("generate_voice_previews")
        self.assertTrue(hasattr(generator, "validate_reference_report"), "Generation provenance must survive reruns")
        previous = dict(reference=dict(sha256="old", source="Windows SAPI offline synthesis"), rows=[dict(id="kept")])
        with self.assertRaises(ValueError):
            generator.validate_reference_report(dict(sha256="changed"), previous)
        with self.assertRaises(ValueError):
            generator.validate_reference_report(dict(sha256="unknown"), {}, synthetic_requested=True)
        generator.validate_reference_report(dict(sha256="old"), previous, synthetic_requested=True)

    def test_unreviewed_synthetic_conversions_are_withdrawn_from_auditions(self):
        catalog = json.loads((ROOT / "data/catalog.json").read_text(encoding="utf-8"))["models"]
        self.assertEqual(sum(bool(m.get("preview")) for m in catalog), 20)
        by_id = {m["id"]: m for m in catalog}
        self.assertEqual(by_id["free_male"]["preview"], "free_male-preview4.wav")
        self.assertEqual(by_id["rvc_1e06a35d8669464f72e4"]["preview"],
                         "rvc_1e06a35d8669464f72e4-preview4.wav")
        for model in catalog:
            self.assertNotIn("-local-review.wav", model.get("preview") or "")
            self.assertFalse(model["name"].startswith("样本"),
                             "Synthetic-input pitch cannot establish a model's voice name")

    @unittest.skipUnless((ROOT / 'data/previews/free_male-preview4.wav').is_file(), 'Optional local audition archive')
    def test_original_default_audition_bytes_are_preserved(self):
        originals = {
            'free_male-preview4.wav': '515f7b064c16a9d9b28c3c4bc66060b99ffcf198c3f4b5111b6634174bbb0618',
            'rvc_1e06a35d8669464f72e4-preview4.wav': '5833ef08f93f9db0746715e7cb0a9a2fa106cf25af85d75d49414435c862fa86',
        }
        for filename, original_digest in originals.items():
            actual = hashlib.sha256((ROOT / 'data/previews' / filename).read_bytes()).hexdigest()
            self.assertEqual(actual, original_digest, 'Original default auditions must never be regenerated in place')

    @unittest.skipUnless((ROOT / 'docs/voice-inventory-generated-previews.json').is_file(), 'Optional local audition archive')
    def test_archived_conversions_retain_evidence_without_becoming_product_auditions(self):
        catalog = json.loads((ROOT / "data/catalog.json").read_text(encoding="utf-8"))["models"]
        report = json.loads((ROOT / "docs/voice-inventory-generated-previews.json").read_text(encoding="utf-8"))
        self.assertEqual(len(report["rows"]), len(catalog))
        proof = {(row["id"], row["sha256"]): row for row in report["rows"]}
        for model in catalog:
            row = proof[(model["id"], model["sha256"])]
            self.assertEqual(row["status"], "rendered")
            self.assertNotEqual(row["preview"], model.get("preview"))
            self.assertFalse(row["listening_review_completed"])
            self.assertEqual(hashlib.sha256((ROOT / "data/previews" / row["preview"]).read_bytes()).hexdigest(), row["output_sha256"])


if __name__ == "__main__":
    unittest.main()
