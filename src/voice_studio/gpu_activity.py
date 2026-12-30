"""Optional Windows per-worker GPU Engine evidence, away from audio threads.

Source contracts: PdhAddEnglishCounterW localizes counter names;
PdhGetFormattedCounterArrayW reads wildcard instances; PDH rate counters need
two collections separated by at least one second. Every CStatus is checked.
No rows, unsupported counters and stale samples are unknown, never 0% or CPU.
"""
from __future__ import annotations

import ctypes as C
import math
import os
import re
import threading
import time

DWORD = C.c_uint32  # Windows DWORD/LONG stay 32-bit, including Win64.
HANDLE = C.c_void_p
MORE_DATA = 0x800007D2
NO_DATA = 0x800007D5
TRANSIENT_DATA_ERRORS = {NO_DATA, 0x800007D1, 0xC0000BC6, 0xC0000BBA}
VALID_STATUSES = {0, 1}  # PDH_CSTATUS_VALID_DATA / PDH_CSTATUS_NEW_DATA.
MAX_BUFFER = 8 * 1024 * 1024
_QUERY_SLOT = threading.BoundedSemaphore(1)


class _ValueUnion(C.Union):
    _fields_ = [('longValue', C.c_int32), ('doubleValue', C.c_double),
                ('largeValue', C.c_int64), ('pointerValue', C.c_void_p)]


class _FormattedValue(C.Structure):
    _fields_ = [('CStatus', DWORD), ('value', _ValueUnion)]


class _FormattedItem(C.Structure):
    _fields_ = [('szName', C.c_void_p), ('FmtValue', _FormattedValue)]


class CounterUnavailable(RuntimeError):
    def __init__(self, operation, code=None):
        self.operation, self.code = operation, code
        super().__init__(operation + (f' (0x{code:08x})' if code is not None else ''))


class PdhGpuEngineProvider:
    """Owned local query. All DLL access belongs to the sampler thread only.

The English wildcard handle is read as an array; it is not mistaken for one
expanded instance. No registry edits, provider installation or elevation.
"""
    def __init__(self):
        self.query, self.counter, self.dll = HANDLE(), HANDLE(), None

    def open(self, pid):
        if type(pid) is not int or pid <= 0:
            raise ValueError('Invalid worker PID')
        if os.name != 'nt':
            raise CounterUnavailable('not_windows')
        self.dll = C.WinDLL('pdh.dll')
        declarations = {
            'PdhOpenQueryW': [C.c_wchar_p, C.c_size_t, C.POINTER(HANDLE)],
            'PdhAddEnglishCounterW': [HANDLE, C.c_wchar_p, C.c_size_t, C.POINTER(HANDLE)],
            'PdhCollectQueryData': [HANDLE],
            'PdhGetFormattedCounterArrayW': [HANDLE, DWORD, C.POINTER(DWORD), C.POINTER(DWORD), C.c_void_p],
            'PdhCloseQuery': [HANDLE],
        }
        for name, args in declarations.items():
            function = getattr(self.dll, name)
            function.argtypes, function.restype = args, DWORD
        self._check(self.dll.PdhOpenQueryW(None, 0, C.byref(self.query)), 'PdhOpenQueryW')
        # Narrow the query before reading; still verify PID for each returned
        # instance instead of substring-matching e.g. PID 12 against PID 123.
        path = rf'\GPU Engine(pid_{pid}_*)\Utilization Percentage'
        self._check(self.dll.PdhAddEnglishCounterW(self.query, path, 0, C.byref(self.counter)),
                    'PdhAddEnglishCounterW')

    @staticmethod
    def _check(status, operation):
        status = int(status) & 0xffffffff
        if status:
            raise CounterUnavailable(operation, status)

    def collect(self):
        self._check(self.dll.PdhCollectQueryData(self.query), 'PdhCollectQueryData')

    def read(self):
        for _ in range(3):
            size, count = DWORD(), DWORD()
            status = int(self.dll.PdhGetFormattedCounterArrayW(
                self.counter, 0x200, C.byref(size), C.byref(count), None)) & 0xffffffff
            if status == 0 and size.value == 0:
                return []
            if status != MORE_DATA:
                self._check(status, 'PdhGetFormattedCounterArrayW(size)')
            if not 0 < size.value <= MAX_BUFFER:
                raise CounterUnavailable('counter_buffer_size_invalid')
            buffer = C.create_string_buffer(size.value)
            capacity = size.value
            status = int(self.dll.PdhGetFormattedCounterArrayW(
                self.counter, 0x200, C.byref(size), C.byref(count), buffer)) & 0xffffffff
            if status == MORE_DATA:
                # Instances can appear between calls. Re-query size from zero;
                # do not trust an insufficient-buffer size on older PDH builds.
                continue
            self._check(status, 'PdhGetFormattedCounterArrayW(data)')
            if size.value > capacity or count.value * C.sizeof(_FormattedItem) > size.value:
                raise CounterUnavailable('counter_array_size_invalid')
            items = C.cast(buffer, C.POINTER(_FormattedItem))
            start, end = C.addressof(buffer), C.addressof(buffer) + size.value
            rows = []
            for index in range(count.value):
                item = items[index]
                pointer = item.szName
                width = C.sizeof(C.c_wchar)
                if pointer is None or not start <= pointer < end or pointer % width:
                    raise CounterUnavailable('counter_instance_pointer_invalid')
                name = C.wstring_at(pointer, (end - pointer) // width)
                if '\0' not in name:
                    raise CounterUnavailable('counter_instance_not_terminated')
                rows.append(dict(instance=name.split('\0', 1)[0],
                                 value=item.FmtValue.value.doubleValue,
                                 status=int(item.FmtValue.CStatus)))
            return rows
        raise CounterUnavailable('counter_instances_changed_repeatedly')

    def close(self):
        if self.dll is not None and self.query.value:
            self._check(self.dll.PdhCloseQuery(self.query), 'PdhCloseQuery')
            self.query, self.counter = HANDLE(), HANDLE()


def unknown_snapshot(pid, status, reason=None):
    return dict(schema='voxmod-process-gpu-engine-v1', source='Windows PDH GPU Engine',
                pid=pid, status=status, reason=reason, sample_window_seconds=None,
                sampled_at_unix=None, sample_age_seconds=None,
                engine_percent={name: None for name in ('Compute', '3D', 'Copy', 'Other')},
                activity_observed=None, compute_or_3d_activity_observed=None,
                copy_only_activity_observed=None, valid_instances=0, invalid_instances=0,
                aggregation='maximum_per_engine_category_not_sum',
                window_source='host_monotonic_between_successful_collections',
                inference_operator_attribution_verified=False, adapter_matching_verified=False)


def summarize_window(rows, pid, seconds, sampled_at):
    result = unknown_snapshot(pid, 'unknown', 'no_matching_valid_instances')
    result.update(sample_window_seconds=seconds, sampled_at_unix=sampled_at)
    if not math.isfinite(seconds) or seconds < 1:
        result['reason'] = 'two_samples_at_least_one_second_apart_required'
        return result
    values = {name: [] for name in ('Compute', '3D', 'Copy', 'Other')}
    instances = []
    for row in rows:
        instance = row.get('instance', '')
        matched = re.match(r'^pid_(\d+)_', instance) if isinstance(instance, str) else None
        if not matched or int(matched.group(1)) != pid:
            continue
        kind = re.search(r'(?:^|_)engtype_([^#]+)(?:#\d+)?$', instance)
        if not kind:
            result['invalid_instances'] += 1
            continue
        value = row.get('value')
        if (row.get('status') not in VALID_STATUSES or isinstance(value, bool)
                or not isinstance(value, (int, float)) or not math.isfinite(value) or not 0 <= value <= 100):
            result['invalid_instances'] += 1
            continue
        raw_kind = kind.group(1).lower()
        # AMD exposes names such as "Compute 0". Keep matching anchored:
        # unknown/video/security engines must not become compute evidence.
        category = ('Compute' if re.fullmatch(r'compute(?:[ _]\d+)?', raw_kind) else
                    '3D' if re.fullmatch(r'3d(?:[ _]\d+)?', raw_kind) else
                    'Copy' if re.fullmatch(r'copy(?:[ _]\d+)?', raw_kind) else 'Other')
        values[category].append(float(value))
        instances.append(dict(instance=instance, category=category, percent=float(value)))
    result['valid_instances'] = len(instances)
    if not instances:
        return result
    percent = {name: max(v) if v else None for name, v in values.items()}
    def activity(names):
        observed = [percent[name] for name in names if percent[name] is not None]
        if any(value > 0 for value in observed):
            return True
        return False if observed and not result['invalid_instances'] else None
    compute = activity(('Compute', '3D'))
    copy = activity(('Copy',))
    result.update(status='partial' if result['invalid_instances'] else 'sampled', reason=None,
                  engine_percent=percent, activity_observed=activity(tuple(values)),
                  compute_or_3d_activity_observed=compute,
                  copy_activity_observed=copy,
                  copy_only_activity_observed=(copy and not compute) if compute is not None and copy is not None else None,
                  instances=instances)
    return result


class GpuActivitySampler:
    """Opt-in background diagnostics. snapshot()/stop() never call PDH or wait."""
    def __init__(self, *, enabled=False, pid=None, interval=1.0,
                 provider_factory=PdhGpuEngineProvider, monotonic=time.monotonic, wall_time=time.time):
        if not math.isfinite(interval) or not 1 <= interval <= 10:
            raise ValueError('GPU counter sampling interval must be 1..10 seconds')
        self.pid = os.getpid() if pid is None else pid
        if type(self.pid) is not int or self.pid <= 0:
            raise ValueError('Invalid worker PID')
        self.enabled, self.interval = bool(enabled), interval
        self.provider_factory, self.monotonic, self.wall_time = provider_factory, monotonic, wall_time
        self._lock, self._stop = threading.Lock(), threading.Event()
        self._thread = None
        self._last = unknown_snapshot(self.pid, 'starting' if enabled else 'disabled')
        self._published = monotonic()

    def start(self):
        if self.enabled and self._thread is None:
            self._thread = threading.Thread(target=self._run, name='VoxModGpuDiagnostics', daemon=True)
            self._thread.start()
        return self

    def _publish(self, value):
        with self._lock:
            self._last, self._published = value, self.monotonic()

    def _run(self):
        provider = None
        previous = None
        acquired = False
        cleanup_complete = True
        try:
            acquired = _QUERY_SLOT.acquire(blocking=False)
            if not acquired:
                self._publish(unknown_snapshot(self.pid, 'unavailable', 'previous_gpu_query_cleanup_pending'))
                return
            provider = self.provider_factory()
            provider.open(self.pid)
            while not self._stop.is_set():
                try:
                    provider.collect()
                    if self._stop.is_set():
                        break
                    current = self.monotonic()
                    if previous is None:
                        self._publish(unknown_snapshot(self.pid, 'warming', 'waiting_for_second_sample'))
                    else:
                        self._publish(summarize_window(provider.read(), self.pid, current - previous, self.wall_time()))
                    previous = current
                except CounterUnavailable as error:
                    previous = None
                    self._publish(unknown_snapshot(self.pid, 'unavailable', str(error)))
                    if error.code not in TRANSIENT_DATA_ERRORS:
                        break
                if self._stop.wait(self.interval):
                    break
        except Exception as error:
            self._publish(unknown_snapshot(self.pid, 'unavailable', type(error).__name__ + ': ' + str(error)))
        finally:
            if provider is not None:
                try:
                    provider.close()
                except Exception as error:
                    cleanup_complete = False
                    self._publish(unknown_snapshot(self.pid, 'unavailable', 'query_cleanup_failed: ' + str(error)))
            if acquired and cleanup_complete:
                _QUERY_SLOT.release()

    def snapshot(self):
        with self._lock:
            result, published = dict(self._last), self._published
        age = max(0, self.monotonic() - published)
        if result['status'] in {'sampled', 'partial'}:
            if age > max(3.0, self.interval * 3):
                stale = unknown_snapshot(self.pid, 'stale', 'counter_window_expired')
                stale.update(sample_age_seconds=age, last_sampled_at_unix=result.get('sampled_at_unix'))
                return stale
            result['sample_age_seconds'] = age
        return result

    def stop(self):
        # A native provider can block. Do not close its handles concurrently or
        # join it from the audio thread. The daemon owns eventual handle cleanup.
        self._stop.set()


def activity_detail(snapshot):
    if not isinstance(snapshot, dict):
        return 'GPU 活动诊断未上报；不据此判断是否使用 CPU。'
    state = snapshot.get('status')
    if state == 'disabled':
        return '本进程 GPU 活动诊断未开启。'
    if state not in {'sampled', 'partial'}:
        names = {'starting': '正在启动', 'warming': '等待第二次采样',
                 'unavailable': '计数器不可用', 'unknown': '没有有效样本', 'stale': '样本已过期'}
        return '本进程 GPU 活动：' + names.get(state, '状态未知') + '；不代表 0% 或已使用 CPU。'
    values = snapshot.get('engine_percent', {})
    labels = []
    for category in ('Compute', '3D', 'Copy'):
        value = values.get(category)
        valid = isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) and 0 <= value <= 100
        labels.append(category + (' ' + f'{value:.1f}%' if valid else ' 未取得样本'))
    seconds = snapshot.get('sample_window_seconds')
    window = f'{seconds:.1f} 秒窗口' if isinstance(seconds, (int, float)) and math.isfinite(seconds) else '采样窗口未知'
    partial = ' · 部分数据' if state == 'partial' else ''
    return (f'本进程 PID {snapshot.get("pid", "未知")} GPU 活动 · {window}{partial}\n'
            + '；'.join(labels) + '\n各类取最忙引擎，不相加；活动仅归属本进程，不能证明全部推理算子都在 GPU。')
