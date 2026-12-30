"""Per-writer Windows audio scheduling; no global timer or priority changes.

MMCSS and waitable timers are optional aids. Failed/unavailable APIs fall back
to a cancellable Event wait and remain visible in diagnostics. Driver identity,
protocol ownership and acknowledgement checks belong to the caller.
"""
from __future__ import annotations

import ctypes as ct
import math
import os
import threading
import time


class WindowsAudioSchedule:
    def __init__(self, cancellation, *, clock=time.perf_counter, dll_loader=None):
        self.cancellation, self.clock = cancellation, clock
        self.dll_loader = dll_loader
        self.lock = threading.RLock()
        self.owner = None
        self.kernel = self.avrt = None
        self.mmcss_handle = self.timer = self.cancel_handle = None
        self.mmcss_applied = self.high_resolution_applied = False
        self.native_wait_enabled = False
        self.fallback_waits = self.wait_failures = 0
        self.errors = []

    def _error(self, operation):
        code = operation + ':' + str(ct.get_last_error() if os.name == 'nt' else 0)
        with self.lock:
            if code not in self.errors:
                self.errors.append(code)

    @staticmethod
    def _bind(library, name, arguments, result):
        function = getattr(library, name)
        function.argtypes, function.restype = arguments, result
        return function

    def open(self):
        with self.lock:
            if self.owner is not None:
                raise RuntimeError('Audio scheduling is already owned by a writer')
            self.owner = threading.get_ident()
        if os.name != 'nt' and self.dll_loader is None:
            self._error('windows_scheduling_unavailable')
            return
        loader = self.dll_loader or ct.WinDLL
        try:
            self.avrt = loader('avrt.dll', use_last_error=True, winmode=0x800)
            register = self._bind(self.avrt, 'AvSetMmThreadCharacteristicsW',
                                 [ct.c_wchar_p, ct.POINTER(ct.c_uint32)], ct.c_void_p)
            priority = self._bind(self.avrt, 'AvSetMmThreadPriority',
                                 [ct.c_void_p, ct.c_int32], ct.c_int32)
            self._bind(self.avrt, 'AvRevertMmThreadCharacteristics', [ct.c_void_p], ct.c_int32)
            task_index = ct.c_uint32()
            self.mmcss_handle = register('Audio', ct.byref(task_index))
            if self.mmcss_handle:
                self.mmcss_applied = True
                if not priority(self.mmcss_handle, 1):  # AVRT_PRIORITY_HIGH, not realtime.
                    self._error('mmcss_priority_failed')
            else:
                self._error('mmcss_registration_failed')
        except (OSError, AttributeError):
            self._error('mmcss_unavailable')
        try:
            self.kernel = loader('kernel32.dll', use_last_error=True, winmode=0x800)
            handle, pointer, u32, boolean = ct.c_void_p, ct.c_void_p, ct.c_uint32, ct.c_int32
            definitions = {
                'CreateWaitableTimerExW': ([pointer, ct.c_wchar_p, u32, u32], handle),
                'CreateEventW': ([pointer, boolean, boolean, ct.c_wchar_p], handle),
                'SetEvent': ([handle], boolean),
                'SetWaitableTimerEx': ([handle, ct.POINTER(ct.c_int64), ct.c_int32,
                                        pointer, pointer, pointer, u32], boolean),
                'CancelWaitableTimer': ([handle], boolean),
                'WaitForMultipleObjects': ([u32, ct.POINTER(handle), boolean, u32], u32),
                'CloseHandle': ([handle], boolean),
            }
            for name, (arguments, result) in definitions.items():
                self._bind(self.kernel, name, arguments, result)
            # TIMER_MODIFY_STATE | SYNCHRONIZE. Never request a named timer.
            self.timer = self.kernel.CreateWaitableTimerExW(None, None, 2, 0x100002)
            if self.timer:
                self.high_resolution_applied = True
            else:
                self._error('high_resolution_timer_unavailable')
                self.timer = self.kernel.CreateWaitableTimerExW(None, None, 0, 0x100002)
            self.cancel_handle = self.kernel.CreateEventW(None, True, False, None)
            self.native_wait_enabled = bool(self.timer and self.cancel_handle)
            if not self.native_wait_enabled:
                self._error('audio_wait_handles_unavailable')
        except (OSError, AttributeError):
            self._error('waitable_timer_unavailable')

    def wait_until(self, deadline):
        if self.owner != threading.get_ident():
            raise RuntimeError('Audio scheduling must remain on its writer thread')
        if self.cancellation.is_set():
            return True
        remaining = deadline - self.clock()
        if remaining <= 0:
            return False
        if self.native_wait_enabled:
            # Relative due times are negative 100 ns ticks. A bounded wait also
            # prevents a broken timer from indefinitely holding the writer.
            due = ct.c_int64(-max(1, math.ceil(remaining * 10_000_000)))
            if self.kernel.SetWaitableTimerEx(self.timer, ct.byref(due), 0, None, None, None, 0):
                handles = (ct.c_void_p * 2)(self.cancel_handle, self.timer)
                result = self.kernel.WaitForMultipleObjects(
                    2, handles, False, min(0xfffffffe, math.ceil(remaining * 1000) + 50))
                if result == 0:
                    return True
                if result == 1:
                    return self.cancellation.is_set()
                self._error('audio_timer_wait_failed')
            else:
                self._error('audio_timer_arm_failed')
            self.native_wait_enabled = False
            self.wait_failures += 1
        self.fallback_waits += 1
        return self.cancellation.wait(max(0., deadline - self.clock()))

    def cancel(self):
        # The writer owns creation/close. Serialize the only cross-thread API
        # with cleanup so a concurrently closed handle is never signalled.
        with self.lock:
            if self.cancel_handle and not self.kernel.SetEvent(self.cancel_handle):
                self._error('audio_wait_cancel_failed')

    def close(self):
        if self.owner is not None and self.owner != threading.get_ident():
            raise RuntimeError('Audio scheduling must be restored by its writer thread')
        with self.lock:
            if self.timer:
                if not self.kernel.CancelWaitableTimer(self.timer):
                    self._error('audio_timer_cancel_failed')
                if not self.kernel.CloseHandle(self.timer):
                    self._error('audio_timer_close_failed')
                self.timer = None
            if self.cancel_handle:
                if not self.kernel.CloseHandle(self.cancel_handle):
                    self._error('audio_cancel_handle_close_failed')
                self.cancel_handle = None
            if self.mmcss_handle:
                if not self.avrt.AvRevertMmThreadCharacteristics(self.mmcss_handle):
                    self._error('mmcss_restore_failed')
                self.mmcss_handle = None
            self.native_wait_enabled = False

    def snapshot(self):
        with self.lock:
            return dict(mmcss=self.mmcss_applied, mmcss_active=bool(self.mmcss_handle),
                        high_resolution_timer=self.high_resolution_applied,
                        native_wait_active=self.native_wait_enabled,
                        fallback_waits=self.fallback_waits, wait_failures=self.wait_failures,
                        errors=list(self.errors))
