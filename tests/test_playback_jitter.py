"""Replay late model blocks, without opening an audio device or installing a driver."""
from pathlib import Path
import sys
import unittest
import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
from voice_studio import audio_pool, voxmod_audio_protocol as wire
from voice_studio.voxmod_audio_descriptor import SINK_KIND, DESCRIPTOR_ID
from voice_studio.voxmod_audio_sink import VoxModAudioSink


def sink(reserve):
    config = dict(kind=SINK_KIND, descriptor_id=DESCRIPTOR_ID,
                  capture_endpoint_id='offline-only', hardware_group='sha256:'+'0'*64)
    output = VoxModAudioSink(config, block_frames=9600, playback_reserve_frames=reserve)
    output.driver_flags = 4
    return output


class PlaybackJitterTests(unittest.TestCase):
    def test_rvc_reserve_keeps_small_blocks_fast_and_is_bounded(self):
        reserve = audio_pool.rvc_playback_reserve
        self.assertEqual(reserve(5760), 1920)
        self.assertEqual(reserve(7680), 2880)
        self.assertEqual(reserve(9600), 3840)
        self.assertEqual(reserve(24000), 3840)
        for frames in range(3840,24001,480):
            self.assertLessEqual(reserve(frames), frames//2)
            self.assertEqual(reserve(frames)%960,0)
        for bad in (0, True, 1.5, -1):
            with self.assertRaises(ValueError):
                reserve(bad)

    def test_feed_survives_70_ms_of_arrival_jitter_with_exact_pcm(self):
        output = sink(3840)
        pcm = np.random.default_rng(24).uniform(-.12,.12,(4,9600,2)).astype('float32')
        packets = []
        arrival = (0,27,40,66)
        for step in range(88):
            if step in arrival:
                self.assertTrue(output.produce(pcm[arrival.index(step)]))
            packet, count = output._next_packet()
            self.assertEqual(count, 0 if step < 8 else 480)
            packets.append(packet)
        self.assertEqual(output.health_underruns, 0)
        self.assertEqual(output.dropped, 0)
        self.assertEqual(b''.join(packets[8:]), b''.join(wire.encode_pcm16le(b) for b in pcm))
        self.assertEqual(output.snapshot()['reserve_silence_ms'], 80)

    def test_feed_short_starvation_is_not_extended_by_a_second_full_reserve(self):
        output = sink(1920)
        block = np.full((9600,2),.09,np.float32)
        output.produce(block)
        for _ in range(25):
            output._next_packet()
        self.assertEqual(output.health_underrun_frames, 480)
        output.produce(-block)
        self.assertEqual(output._next_packet()[0],wire.encode_pcm16le(-block[:480]))
        self.assertEqual(output.reserve_silence_frames, 1920)
        for _ in range(25):
            output._next_packet()
        output.produce(block)
        for _ in range(4):
            self.assertEqual(output._next_packet()[1],0)
        self.assertEqual(output._next_packet()[1],480)
        self.assertEqual(output.health_underruns,2)

    def test_monitor_reports_short_gap_and_resumes_without_inserting_extra_silence(self):
        output = audio_pool.BlockPool(9600,2,count=2,playback_reserve_frames=3840)
        block = np.full((9600,2),.08,np.float32)
        packet = np.empty((960,2),np.float32)
        output.produce(block)
        for _ in range(15):
            output.render_chunk(packet)
        self.assertEqual(output.underruns,1)
        self.assertEqual(output.startup_underruns,0)
        output.produce(-block)
        output.render_chunk(packet)
        np.testing.assert_array_equal(packet,-block[:960])
        for _ in range(15):
            output.render_chunk(packet)
        output.produce(block)
        for _ in range(4):
            output.render_chunk(packet)
            self.assertFalse(packet.any())
        output.render_chunk(packet)
        np.testing.assert_array_equal(packet,block[:960])

    def test_feed_reserve_rejects_fractional_packets_and_oversized_waits(self):
        for bad in (3841,4320,True,10,-480):
            with self.assertRaises(ValueError):
                sink(bad)
