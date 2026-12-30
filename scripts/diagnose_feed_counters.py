"""Reproduce native Feed counter semantics using only in-memory fakes.

This never calls start(), creates a thread, validates hardware, opens a device,
loads the Windows transport, captures audio, plays audio, or writes audio files.
"""
from __future__ import annotations

import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

import numpy as np

from voice_studio.voxmod_audio_descriptor import DESCRIPTOR_ID, SINK_KIND
from voice_studio.voxmod_audio_sink import VoxModAudioSink
from voice_studio import voxmod_audio_protocol as wire


def simulate(flags: int) -> dict:
    """Force 200 rejected 10 ms packets, supplying a block every 240 ms."""
    state = {"now": 0.0, "ticks": 0, "sink": None}
    block = np.zeros(11520, dtype=np.float32)

    class MemoryTransport:
        def __init__(self, _identity, *, descriptor):
            self.calls = 0

        def open(self):
            pass

        def submit(self, data):
            self.calls += 1
            return wire.WireSubmitResult(
                wire.Status.QUEUE_FULL, 1, self.calls, 0,
                wire.WIRE_QUEUE_FRAMES, self.calls + 1,
            )

        def stats(self):
            return wire.WireStats(
                flags=flags, generation=1, next_sequence=self.calls + 1,
                accepted_frames=0, consumed_frames=0, silence_frames=0,
                rejected_overflow_frames=self.calls * 480,
                queued_frames=wire.WIRE_QUEUE_FRAMES,
                capacity_frames=wire.WIRE_QUEUE_FRAMES,
                qpc_frequency=1000, qpc_now=round(state["now"] * 1000),
                dropped_stale_frames=0, late_dpc_count=0,
            )

        def close(self):
            pass

    class MemorySchedule:
        def __init__(self, cancellation, *, clock):
            self.cancellation = cancellation

        def open(self):
            pass

        def wait_until(self, deadline):
            state["now"] = deadline
            state["ticks"] += 1
            if state["ticks"] == 200:
                self.cancellation.set()
            elif state["ticks"] % 24 == 0:
                state["sink"].produce(block)

        def close(self):
            pass

        def snapshot(self):
            return dict(mmcss=False, high_resolution_timer=False,
                        memory_fake=True)

    spec = dict(kind=SINK_KIND, descriptor_id=DESCRIPTOR_ID,
                capture_endpoint_id="memory-only-not-a-device",
                hardware_group="sha256:" + "0" * 64)
    sink = VoxModAudioSink(
        spec, block_frames=11520, transport_factory=MemoryTransport,
        identity_validator=lambda *_: "memory-only",
        clock=lambda: state["now"], scheduling_factory=MemorySchedule,
    )
    state["sink"] = sink
    sink.produce(block)
    sink._run()  # Synchronous: start() and its hardware/thread path are unused.
    result = dict(
        simulated_driver_flags=flags, simulated_seconds=state["now"],
        error=str(sink.error) if sink.error else None,
        health_counters=sink.health_counters(), snapshot=sink.snapshot(),
    )
    assert sink.error is None
    assert result["snapshot"]["dropped"] == 200
    assert result["snapshot"]["underruns"] == 0
    assert result["health_counters"]["dropped"] == (196 if flags & 4 else 0)
    return result


def main():
    report = dict(
        schema_version=1,
        method="actual VoxModAudioSink._run with fake clock, transport and scheduler",
        physical_devices_opened=False, threads_started=False,
        audio_files_written=False, network_used=False,
        interpretation=(
            "Raw dropped counts rejected 10 ms packets, including waiting-state "
            "packets. health_dropped requires source frames and an active capture "
            "flag. This reproduction cannot establish the flags or audible "
            "delivery of a separate physical run."
        ),
        cases=[simulate(3), simulate(7)],
    )
    target = ROOT / "docs/verification/startup-correction/feed-counter-memory.json"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n",
                      encoding="utf-8")
    print(json.dumps(report, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
