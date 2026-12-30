from collections import deque
import math
import statistics


def calibrated_budget(requested_ms, timings):
    """Retain the selected floor and account for recurring warm-up jitter.

    A single slow initialization sample must not force excessive buffering,
    but a median alone can hide several slow samples in the short warm-up.
    The upper quartile adds headroom for that recurring tail without treating
    the maximum as a permanent real-time requirement.
    """
    if not timings:
        return requested_ms
    ordered = sorted(timings)
    rank = (len(ordered) - 1) * .75
    lower, upper = math.floor(rank), math.ceil(rank)
    upper_quartile = ordered[lower] + (ordered[upper] - ordered[lower]) * (rank - lower)
    measured = max(statistics.median(ordered) * 1.35, upper_quartile * 1.25)
    return min(480, max(requested_ms, math.ceil(measured / 40) * 40))


class PerformanceGuard:
    """Bound overload latency and cautiously reclaim a raised audio block.

    Recovery is opt-in: callers must supply a monotonic ``now`` and all three
    cumulative audio-health counters. A missing counter cannot establish a
    clean recovery window. ``recovery_allowed`` delays a ready downshift until
    a suitable pause without discarding health evidence or blocking overload
    protection. Call ``reconfigure`` after reopening the streams.
    """

    RECOVERY_SECONDS = 25.0
    ADJUSTMENT_COOLDOWN_SECONDS = 30.0
    MIN_RECOVERY_SAMPLES = 64

    def __init__(self, budget_ms: float, requested_ms: float | None = None):
        self.budget_ms = budget_ms
        self.requested_ms = budget_ms if requested_ms is None else requested_ms
        self.timings = RollingTimings()
        self.recent = deque(maxlen=8)
        self.audio_recent = deque(maxlen=8)
        self.severe = 0
        self.last_reason = None
        self._recovery_timings = RollingTimings()
        self._healthy_since = None
        self._last_observed_at = None
        self._last_adjusted_at = None
        self._health_counters = None
        self._audio_unhealthy_since = None

    def reconfigure(self, budget_ms: float, *, now: float):
        """Record a completed stream adjustment; retain the user floor/cooldown."""
        self.budget_ms = budget_ms
        self.recent.clear()
        self.audio_recent.clear()
        self.severe = 0
        self.timings.clear()
        self._reset_recovery()
        self._health_counters = None
        self._audio_unhealthy_since = None
        self._last_observed_at = now
        self._last_adjusted_at = now

    def observe(self, elapsed_ms: float, *, now: float | None = None,
                underruns: int | None = None, dropped: int | None = None,
                callback_errors: int | None = None,
                recovery_allowed: bool = True):
        valid_timing = self.timings.append(elapsed_ms)
        self.recent.append(elapsed_ms > self.budget_ms * 1.1)
        self.severe = self.severe + 1 if elapsed_ms > self.budget_ms * 2 else 0
        counters = (underruns, dropped, callback_errors)
        health_known = (valid_timing and now is not None and math.isfinite(now)
                        and all(value is not None and value >= 0 and math.isfinite(value)
                                for value in counters))
        clock_advanced = False
        counters_changed = False
        if not health_known:
            self.audio_recent.clear()
            self._audio_unhealthy_since = None
            self._health_counters = None
            self._last_observed_at = None
        else:
            previous = self._health_counters
            clock_advanced = self._last_observed_at is None or now > self._last_observed_at
            counters_changed = previous is not None and counters != previous
            counters_reset = previous is not None and any(current < old
                                                         for current, old in zip(counters, previous))
            self._last_observed_at = now
            self._health_counters = counters
            if not clock_advanced or counters_reset:
                # Counter resets and discontinuous clocks do not provide a
                # trustworthy delta. Start a fresh rolling health window.
                self.audio_recent.clear()
                self._audio_unhealthy_since = None
            else:
                # Count affected observations, not the number of lost samples:
                # one brief callback hiccup must not immediately raise latency.
                self.audio_recent.append(counters_changed)
                if counters_changed and self._audio_unhealthy_since is None:
                    self._audio_unhealthy_since = now
                elif not any(self.audio_recent):
                    self._audio_unhealthy_since = None

        elapsed_overload = self.severe >= 3 or (len(self.recent) == 8 and sum(self.recent) >= 6)
        # A handful of ten-ms writer gaps is not sustained compute overload.
        # Require recurring faults across a real time interval, then add only
        # one 40-ms step. The old synthetic budget*1.25 calibration jumped
        # 120 -> 240 -> 440 despite an inference time below the original block.
        audio_instability = (sum(self.audio_recent) >= 3
                             and self._audio_unhealthy_since is not None
                             and now - self._audio_unhealthy_since >= 1.)
        if elapsed_overload or audio_instability:
            self._reset_recovery()
            self.last_reason = "overload" if elapsed_overload else "audio_instability"
            if self.budget_ms < 480:
                if now is not None and math.isfinite(now):
                    self._last_adjusted_at = now
                if not elapsed_overload:
                    return min(480, self.budget_ms + 40)
                return min(480, max(self.budget_ms + 80, calibrated_budget(self.budget_ms, [self.budget_ms * 1.25])))
            if audio_instability and not elapsed_overload:
                raise RuntimeError("音频收发仍持续欠载或丢帧，自动调整稳定缓冲后已停止变声。请降低其他程序的负载或检查音频设备后重试。")
            raise RuntimeError("当前计算负载仍超过实时处理能力，自动调整稳定缓冲后已停止变声。请降低其他程序的负载或切换推理设备后重试。")

        if not health_known or not clock_advanced or counters_changed:
            self._reset_recovery()
            return None

        candidate_ms = max(self.requested_ms, self.budget_ms - 40)
        if candidate_ms >= self.budget_ms:
            self._reset_recovery()
            return None

        self._recovery_timings.append(elapsed_ms)
        # Require 35% spare time at the *smaller* block, so a downshift does not
        # immediately trigger the overload threshold at 110% of the budget.
        if self._recovery_timings.snapshot()["p95_ms"] > candidate_ms * 0.65:
            self._reset_recovery()
            return None
        if self._healthy_since is None:
            self._healthy_since = now
        cooldown_elapsed = (self._last_adjusted_at is None
                            or now - self._last_adjusted_at >= self.ADJUSTMENT_COOLDOWN_SECONDS)
        if (len(self._recovery_timings) >= self.MIN_RECOVERY_SAMPLES
                and now - self._healthy_since >= self.RECOVERY_SECONDS
                and cooldown_elapsed and recovery_allowed):
            self.last_reason = "recovered"
            self._last_adjusted_at = now
            self._reset_recovery()
            return candidate_ms
        return None

    def _reset_recovery(self):
        self._healthy_since = None
        self._recovery_timings.clear()


class RollingTimings:
    """Bounded real durations with cached, linearly interpolated percentiles.

    Appending never sorts. A snapshot sorts at most ``max_samples`` floats,
    once per changed sample window; repeated UI reads reuse the same result.
    Invalid timings are rejected instead of reporting misleading headroom.
    """

    def __init__(self, max_samples: int = 128):
        if max_samples < 1:
            raise ValueError("max_samples must be positive")
        self._samples = deque(maxlen=max_samples)
        self._snapshot = None

    def __len__(self):
        return len(self._samples)

    def append(self, elapsed_ms: float):
        if not math.isfinite(elapsed_ms) or elapsed_ms < 0:
            return False
        self._samples.append(float(elapsed_ms))
        self._snapshot = None
        return True

    def clear(self):
        self._samples.clear()
        self._snapshot = None

    def snapshot(self):
        if self._snapshot is None:
            ordered = sorted(self._samples)

            def percentile(fraction):
                if not ordered:
                    return None
                rank = (len(ordered) - 1) * fraction
                lower = math.floor(rank)
                upper = math.ceil(rank)
                return ordered[lower] + (ordered[upper] - ordered[lower]) * (rank - lower)

            self._snapshot = {"samples": len(ordered), "p50_ms": percentile(.5),
                              "p95_ms": percentile(.95), "p99_ms": percentile(.99)}
        # A caller formatting telemetry must not mutate the cached values.
        return self._snapshot.copy()
