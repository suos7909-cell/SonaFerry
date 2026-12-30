"""Bounded F0 candidates and evidence gates; no model loading or device mutation.

Calibration belongs outside the audio callback and measures the complete chain.
Changing an estimator or its neural-network device needs separate quality review;
CPU thread-count trials alone may be admitted after numerical F0 comparison.
"""
from dataclasses import dataclass
import math


@dataclass(frozen=True)
class F0Candidate:
    id: str
    method: str
    device: str
    cpu_threads: int
    requires_quality_review: bool = False
    available: bool = True
    unavailable_reason: str | None = None


def enumerate_f0_candidates(model_device, *, method="rmvpe",
                            directml_cpu_pitch=False, cpu_threads=1,
                            rmvpe_onnx_available=False, fcpe_available=False):
    """Return the unchanged baseline first, then explicitly gated alternatives.

    This describes capabilities, not proof that an available GPU really executes
    the network. The caller must keep each rejected trial and its real evidence.
    Missing optional assets do not trigger downloads or estimator substitution.
    """
    if method not in {"rmvpe", "fcpe", "pm"}:
        raise ValueError("Unsupported F0 method")
    if type(cpu_threads) is not int or not 1 <= cpu_threads <= 64:
        raise ValueError("Invalid CPU thread count")
    device = str(model_device)
    kind = device.split(":", 1)[0]
    if kind not in {"cpu", "cuda", "mps", "privateuseone"}:
        raise ValueError("Unsupported model device")
    baseline_device = ("cpu" if method == "pm" or
        (method == "rmvpe" and (kind == "mps" or
         (kind == "privateuseone" and directml_cpu_pitch))) else device)
    entries = []
    seen = set()

    def append(f0_method, f0_device, threads, *, available=True, reason=None):
        key = (f0_method, f0_device, threads)
        if key in seen:
            return
        seen.add(key)
        changed = f0_method != method or f0_device != baseline_device
        entries.append(F0Candidate(
            id=f"{f0_method}:{f0_device}:t{threads}", method=f0_method,
            device=f0_device, cpu_threads=threads,
            requires_quality_review=changed, available=available,
            unavailable_reason=reason))

    append(method, baseline_device, cpu_threads)
    for threads in (1, 2, 4):
        append(method, "cpu", threads)
    if kind == "privateuseone":
        append("rmvpe", device, cpu_threads,
               available=bool(rmvpe_onnx_available),
               reason=None if rmvpe_onnx_available else "missing_rmvpe_onnx")
        append("fcpe", device, cpu_threads,
               available=bool(fcpe_available),
               reason=None if fcpe_available else "missing_fcpe_runtime_or_weights")
    return tuple(entries)


def _percentile(values, fraction):
    position = (len(values) - 1) * fraction
    lower = int(position)
    upper = min(lower + 1, len(values) - 1)
    return values[lower] + (values[upper] - values[lower]) * (position - lower)


def assess_f0_trial(candidate, timings_ms, *, block_ms, finite_output,
                    f0_consistent, quality_approved=False,
                    execution_verified=True, minimum_samples=6,
                    budget_ratio=.8):
    """Keep *all* rejection reasons, including quality and deadline failures.

    Timings must include completed output/readback, not GPU dispatch alone.
    ``f0_consistent`` and ``quality_approved`` are caller-supplied evidence; this
    function never manufactures a pass from a device name or synthetic sine.
    """
    if not isinstance(candidate, F0Candidate):
        raise TypeError("Expected an F0Candidate")
    if (type(block_ms) not in (int, float) or not math.isfinite(block_ms)
            or block_ms <= 0 or type(minimum_samples) is not int
            or minimum_samples < 1 or type(budget_ratio) not in (int, float)
            or not math.isfinite(budget_ratio) or not 0 < budget_ratio <= 1):
        raise ValueError("Invalid F0 trial budget")
    values = tuple(timings_ms)
    valid = bool(values) and all(type(v) in (int, float) and
        math.isfinite(v) and v > 0 for v in values)
    reasons = []
    if not candidate.available:
        reasons.append(candidate.unavailable_reason or "candidate_unavailable")
    if execution_verified is not True:
        reasons.append("execution_not_verified")
    if finite_output is not True:
        reasons.append("invalid_audio_output")
    if f0_consistent is not True:
        reasons.append("f0_consistency_not_verified")
    if candidate.requires_quality_review and quality_approved is not True:
        reasons.append("quality_review_required")
    if len(values) < minimum_samples:
        reasons.append("insufficient_completed_samples")
    stats = None
    if not valid:
        reasons.append("invalid_completed_timings")
    else:
        ordered = sorted(values)
        stats = dict(p50_ms=_percentile(ordered, .5),
                     p95_ms=_percentile(ordered, .95),
                     p99_ms=_percentile(ordered, .99), max_ms=ordered[-1],
                     sample_count=len(ordered),
                     over_budget_count=sum(v > block_ms for v in ordered))
        if stats["over_budget_count"]:
            reasons.append("block_deadline_exceeded")
        if stats["p99_ms"] > block_ms * budget_ratio:
            reasons.append("insufficient_deadline_margin")
    return dict(candidate_id=candidate.id, method=candidate.method,
                device=candidate.device, cpu_threads=candidate.cpu_threads,
                requires_quality_review=candidate.requires_quality_review,
                available=candidate.available, quality_approved=quality_approved is True,
                execution_verified=execution_verified is True,
                f0_consistent=f0_consistent is True, finite_output=finite_output is True,
                block_ms=block_ms, budget_ratio=budget_ratio,
                timing_scope="completed_chain_including_readback",
                timings=stats, accepted=not reasons, rejection_reasons=reasons)


def choose_f0_candidate(assessments, *, baseline_id, min_relative_improvement=.05):
    """Select a passed candidate only when its gain beats the baseline margin."""
    if (type(min_relative_improvement) not in (int, float) or
            not math.isfinite(min_relative_improvement) or
            not 0 <= min_relative_improvement < 1):
        raise ValueError("Invalid improvement margin")
    trials = list(assessments)
    if len({t["candidate_id"] for t in trials}) != len(trials):
        raise ValueError("Duplicate F0 trial identity")
    baseline = next((t for t in trials if t["candidate_id"] == baseline_id), None)
    if baseline is None:
        raise ValueError("F0 baseline trial is missing")
    accepted = [t for t in trials if t["accepted"]]
    if not accepted:
        raise ValueError("No F0 candidate passed the evidence gates")
    best = min(accepted, key=lambda t: t["timings"]["p95_ms"])
    if baseline["accepted"] and best["candidate_id"] != baseline_id:
        if best["timings"]["p95_ms"] >= (
                baseline["timings"]["p95_ms"] * (1-min_relative_improvement)):
            return baseline_id
    return best["candidate_id"]
