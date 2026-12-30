from pathlib import Path
from unittest.mock import MagicMock, Mock, patch
import sys
import unittest

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]/'src'))


def microphone():
    return dict(index=2, key='physical', hostapi_name='Windows WASAPI',
        classification='physical', identity_status='resolved', endpoint_flow=1,
        endpoint_state=1, endpoint_id='known', endpoint_loopback=False)


class EnrollmentTests(unittest.TestCase):
    def test_exact_active_physical_capture_only(self):
        from voice_studio.speaker_enroll_entry import checked_microphone
        selected = microphone()
        self.assertEqual(checked_microphone(selected,'physical'), selected)
        for k,v in [('index',-1),('key','changed'),('endpoint_flow',0),('endpoint_flow',True),
                    ('classification','virtual'),('identity_status','unknown'),('endpoint_state',2),
                    ('endpoint_loopback',True),('hostapi_name','MME'),('endpoint_id','')]:
            with self.assertRaises(ValueError):
                checked_microphone({**selected,k:v},'physical')

    def test_nine_seconds_stereo_downmix_no_audio_events(self):
        from voice_studio.speaker_enroll_entry import capture
        sd = MagicMock()
        stream = sd.InputStream.return_value.__enter__.return_value
        stereo = np.tile(np.array([.02,.06],np.float32),(960,1))
        stream.read.return_value = (stereo,False)
        events = []
        with patch('voice_studio.worker.capture_channels',return_value=2):
            result = capture(sd,microphone(),lambda event,**data:events.append((event,data)))
        np.testing.assert_allclose(result,np.full(432000,.04),atol=1e-8)
        self.assertEqual(stream.read.call_count,450)
        sd.InputStream.return_value.__exit__.assert_called_once()
        self.assertEqual(sd.InputStream.call_args.kwargs['device'],2)
        self.assertFalse(sd.OutputStream.called)
        self.assertTrue(all(event=='progress' and set(data)=={'phase','progress','level'}
                            for event,data in events))
        self.assertEqual(events[-1][1]['progress'],100)

    def test_capture_gaps_and_nonfinite_abort_and_release_device(self):
        from voice_studio.speaker_enroll_entry import capture
        for value in [(np.zeros((960,1),np.float32),True),
                      (np.full((960,1),np.nan,np.float32),False),
                      (np.zeros((600,1),np.float32),False)]:
            sd = MagicMock()
            sd.InputStream.return_value.__enter__.return_value.read.return_value = value
            with self.assertRaises(ValueError):
                capture(sd,microphone(),Mock())
            sd.InputStream.return_value.__exit__.assert_called_once()

    def test_silent_or_truncated_capture_cannot_be_saved(self):
        from voice_studio.speaker_enroll_entry import enroll_audio
        graph, encoder = Mock(), Mock()
        for x in (np.zeros(432000,np.float32), np.ones(360000,np.float32)*.04):
            with self.assertRaises(ValueError):
                enroll_audio(x,graph,encoder)
        self.assertFalse(graph.run.called)
        self.assertFalse(encoder.encode.called)
