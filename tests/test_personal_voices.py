"""End-to-end private library behavior. No supplied voices or network required."""
from dataclasses import asdict
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT/'engine'), str(ROOT/'src')]
from voice_studio.domain import AudioSettings, read_catalog

try:
    import soundfile as sf
except ImportError:
    sf = None


@unittest.skipIf(sf is None, 'audio dependencies unavailable')
class PersonalVoiceTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)/'私人库'
        self.enterContext(patch.dict(os.environ, VOICE_STUDIO_USER_DATA=str(self.root)))
        self.source = self.root.parent / '原音 上传.wav'
        self.make_sample()

    def make_sample(self, pitch=170, duration=5, level=.12):
        x = np.arange(int(44100*duration))/44100
        y = (np.sin(2*np.pi*pitch*x + 8*np.sin(9*x)) + .4*np.cos(2*np.pi*356*x))
        y = level*y*(.7 + .3*np.sin(19*x))
        sf.write(self.source, np.column_stack([y,y*.8]),44100)

    def create(self, **extras):
        from voice_studio.personal_voices import import_voice
        fields = dict(kind='reference',source=self.source, name='我的测试音色', gender='female', consent=True)
        return import_voice(**{**fields,**extras})

    def test_reference_is_normalized_locally_and_can_be_removed_without_deleting_original(self):
        from voice_studio.personal_voices import load_reference, remove_voice, personal_models
        m = self.create()
        self.assertEqual((m.gender,m.version,m.name,m.installed), ('female','xvc','我的测试音色', True))
        self.assertEqual(next(v for v in read_catalog() if v.id == m.id),m)
        self.assertNotIn(m.id, [v.id for v in read_catalog(ROOT/'data/catalog.json')])
        stored = load_reference(m.id)
        self.assertTrue(stored.is_relative_to(self.root))
        self.assertEqual((sf.info(stored).samplerate, sf.info(stored).channels),(16000,1))
        self.assertNotIn(self.source.name, (stored.parent/'voice.json').read_text(encoding='utf8'))
        with self.assertRaisesRegex(ValueError,'已导入'):
            self.create()
        remove_voice(m.id)
        self.assertTrue(self.source.is_file())
        self.assertFalse(stored.exists())
        self.assertEqual(personal_models(),[])

    def test_multiple_voices_are_independent_and_reference_cannot_go_to_rvc(self):
        from voice_studio.personal_voices import load_reference
        from voice_studio.worker import Session
        first = self.create()
        self.make_sample(105)
        second = self.create(gender='male',name='测试 2')
        self.assertNotEqual(first.id,second.id)
        self.assertNotEqual(load_reference(first.id),load_reference(second.id))
        with self.assertRaisesRegex(ValueError,'参考'):
            Session(asdict(AudioSettings(model_id=second.id)),str(ROOT/'assets'))

    def test_rejects_unapproved_unsupported_silent_clipped_or_too_short_and_rolls_back(self):
        from voice_studio.personal_voices import personal_models
        for opt in [dict(consent=False), dict(consent=1), dict(name=' '), dict(gender='other'),
                    dict(kind='rvc'), dict(index=self.source), dict(kind='file')]:
            with self.assertRaises(ValueError):
                self.create(**opt)
        for level,duration in [(.01,1),(.0,5),(5,4),(.1,32)]:
            self.make_sample(level=level, duration=duration)
            with self.assertRaises(ValueError):
                self.create()
        self.assertEqual(personal_models(),[])
        self.assertFalse(list(self.root.rglob('*.wav')))

    def test_no_path_traversal_or_tampered_reference_and_no_overbroad_removal(self):
        from voice_studio.personal_voices import load_reference, remove_voice, personal_models
        first = self.create()
        for invalid in ('', 'free_male', str(self.source), '../' + first.id, None):
            for function in [load_reference,remove_voice]:
                with self.assertRaises(ValueError):
                    function(invalid)
        original = load_reference(first.id)
        original.write_bytes(b'broken')
        with self.assertRaises(ValueError):
            load_reference(first.id)
        meta = original.parent/'voice.json'
        meta.write_text('{"id":"../private"}', encoding='utf8')
        self.assertEqual(personal_models(),[])
        extra = original.parent/'unrelated.txt'
        extra.write_text('keep')
        with self.assertRaises(ValueError):
            remove_voice(first.id)
        self.assertTrue(extra.is_file())
        self.assertTrue(self.source.is_file())

    @unittest.skipUnless(any((ROOT/'data/models').glob('0b26f*.pth')), 'starter not installed')
    def test_real_imported_rvc_with_index_requires_verified_feature_file(self):
        import faiss
        from voice_studio.model_store import verify_model
        from voice_studio.personal_voices import load_reference, remove_voice
        checkpoint = next((ROOT/'data/models').glob('0b26f*.pth'))
        index = self.root.parent/'added_voice.index'
        features = faiss.IndexFlatL2(768)
        features.add(np.random.default_rng(41).normal(size=(70,768)).astype('f'))
        index.write_bytes(faiss.serialize_index(features).tobytes())
        m = self.create(kind='rvc', source=checkpoint,index=index)
        self.assertTrue(m.installed)
        self.assertTrue(Path(m.index).is_file())
        self.assertEqual(m.version,'v2')
        self.assertEqual(m.sample_rate,40000)
        self.assertNotEqual(index,Path(m.index))
        verify_model(m)
        with self.assertRaises(ValueError):
            load_reference(m.id)
        Path(m.index).write_bytes(b'corrupt')
        with self.assertRaisesRegex(ValueError,'索引'):
            verify_model(m)
        remove_voice(m.id)
        self.assertTrue(index.is_file())
        self.assertTrue(checkpoint.is_file())
