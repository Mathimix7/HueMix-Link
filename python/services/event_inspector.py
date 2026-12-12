"""Live Event & Automation Inspector service.

Provides a lightweight, thread-safe in-memory ring buffer, causal trace
correlation via thread-local context, and non-blocking pub/sub queues for
Server-Sent Events (SSE) streaming to the web UI.
"""
from collections import deque
from contextlib import contextmanager
from datetime import datetime, timezone
import logging
import queue
import threading
import time
import uuid
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)

DEFAULT_MAX_EVENTS = 1000
MAX_SSE_SUBSCRIBERS = 4
SUBSCRIBER_QUEUE_SIZE = 256

VALID_CATEGORIES = {
    'device',
    'automation',
    'hue',
    'lightstrip',
    'security',
    'system',
    'plugin',
}

VALID_OUTCOMES = {
    'info',
    'executed',
    'skipped',
    'warning',
    'error',
}


class EventInspector:
    """Thread-safe event collector and broadcaster for live diagnostics."""

    def __init__(self, max_events: int = DEFAULT_MAX_EVENTS):
        self._max_events = max_events
        self._events: deque = deque(maxlen=max_events)
        self._lock = threading.Lock()
        self._next_id = 1
        self._total_emitted = 0
        self._category_counts: Dict[str, int] = {cat: 0 for cat in VALID_CATEGORIES}
        self._outcome_counts: Dict[str, int] = {out: 0 for out in VALID_OUTCOMES}

        # SSE subscribers: sub_id -> Queue
        self._subscribers: Dict[str, queue.Queue] = {}
        self._sub_lock = threading.Lock()

        # Thread-local trace context: stack of (trace_id, start_monotonic)
        self._trace_local = threading.local()

        # Short-lived correlation caches for cross-thread async hops:
        # group_id -> list of recent trace dicts (newest last) for value-aware SSE echo correlation
        # msg_id   -> (trace_id, trace_start_mono, recorded_mono)
        self._corr_lock = threading.Lock()
        self._group_traces: Dict[str, List[Dict[str, Any]]] = {}
        self._group_sse_scene_traces: Dict[str, Tuple[str, float, float]] = {}
        self._msg_traces: Dict[int, Tuple[str, float, float]] = {}

    def _get_trace_stack(self) -> List[Tuple[str, float]]:
        stack = getattr(self._trace_local, 'stack', None)
        if stack is None:
            stack = []
            self._trace_local.stack = stack
        return stack

    def current_trace_id(self) -> Optional[str]:
        """Return the active trace_id for the current thread, if any."""
        stack = self._get_trace_stack()
        return stack[-1][0] if stack else None

    def current_trace_start(self) -> Optional[float]:
        """Return the monotonic start time of the active trace, if any."""
        stack = self._get_trace_stack()
        return stack[-1][1] if stack else None

    def remember_group_trace(
        self,
        group_id: Optional[str],
        *,
        expected_scene_id: Optional[str] = None,
        expected_is_on: Optional[bool] = None,
        expected_brightness: Optional[float] = None,
    ) -> None:
        """Associate a Hue room/zone ID with the current thread's active trace for SSE echo correlation."""
        if not group_id:
            return
        tid = self.current_trace_id()
        tstart = self.current_trace_start()
        if not tid or tstart is None:
            return
        now = time.monotonic()
        entry: Dict[str, Any] = {
            'tid': tid,
            'tstart': tstart,
            'recorded': now,
            'scene_id': expected_scene_id,
            'is_on': expected_is_on,
            'brightness': float(expected_brightness) if expected_brightness is not None else None,
        }
        with self._corr_lock:
            entries = self._group_traces.get(group_id, [])
            # Keep only recent entries (10s cap) and at most 8 per group
            entries = [e for e in entries if (now - e['recorded']) <= 10.0][-7:]
            entries.append(entry)
            self._group_traces[group_id] = entries

    def mark_group_sse_scene_trace(
        self,
        group_id: Optional[str],
        trace_id: Optional[str],
        trace_start: Optional[float],
    ) -> None:
        """Record the trace of the most recent scene SSE echo for a group so its paired brightness SSE follows it."""
        if not group_id or not trace_id or trace_start is None:
            return
        with self._corr_lock:
            self._group_sse_scene_traces[group_id] = (trace_id, trace_start, time.monotonic())

    def get_recent_group_trace(
        self,
        group_id: Optional[str],
        max_age_s: float = 5.0,
        *,
        scene_id: Optional[str] = None,
        is_on: Optional[bool] = None,
        brightness: Optional[float] = None,
    ) -> Tuple[Optional[str], Optional[float]]:
        """Return (trace_id, trace_start) for a recently commanded Hue group, preferring value matches."""
        if not group_id:
            return None, None
        now = time.monotonic()
        with self._corr_lock:
            entries = self._group_traces.get(group_id)
            if not entries:
                return None, None
            fresh = [e for e in entries if (now - e['recorded']) <= max_age_s]
            if not fresh:
                self._group_traces.pop(group_id, None)
                self._group_sse_scene_traces.pop(group_id, None)
                return None, None
            self._group_traces[group_id] = fresh

            # Prefer value-aware match (newest first) so delayed SSE echoes attach to the right command
            if scene_id is not None:
                for e in reversed(fresh):
                    if e['scene_id'] == scene_id:
                        return e['tid'], e['tstart']

            if is_on is not None:
                for e in reversed(fresh):
                    if e['is_on'] is is_on:
                        return e['tid'], e['tstart']

            if brightness is not None:
                bval = float(brightness)
                for e in reversed(fresh):
                    if e['brightness'] is not None and abs(e['brightness'] - bval) <= 2.5:
                        return e['tid'], e['tstart']

            # If a scene SSE echo just arrived for this group (within 1.5s), its paired
            # grouped_light brightness SSE and lightstrip sync belong to that scene's trace.
            if scene_id is None:
                sse_scene = self._group_sse_scene_traces.get(group_id)
                if sse_scene is not None:
                    stid, ststart, srecorded = sse_scene
                    if (now - srecorded) <= 1.5:
                        return stid, ststart
                    self._group_sse_scene_traces.pop(group_id, None)

            # Fallback to most recent command on this group
            latest = fresh[-1]
            return latest['tid'], latest['tstart']

    def remember_msg_trace(self, msg_id: Optional[int]) -> None:
        """Associate an outbound ESP-NOW msg_id with the current trace for delivery report correlation."""
        if msg_id is None:
            return
        tid = self.current_trace_id()
        tstart = self.current_trace_start()
        if not tid or tstart is None:
            return
        now = time.monotonic()
        with self._corr_lock:
            self._msg_traces[int(msg_id)] = (tid, tstart, now)

    def pop_msg_trace(self, msg_id: Optional[int], max_age_s: float = 10.0) -> Tuple[Optional[str], Optional[float]]:
        """Pop and return (trace_id, trace_start) for a recent outbound msg_id."""
        if msg_id is None:
            return None, None
        now = time.monotonic()
        with self._corr_lock:
            entry = self._msg_traces.pop(int(msg_id), None)
        if not entry:
            return None, None
        tid, tstart, recorded = entry
        if (now - recorded) > max_age_s:
            return None, None
        return tid, tstart

    @contextmanager
    def trace(self, trace_id: Optional[str] = None, start_monotonic: Optional[float] = None):
        """Context manager that correlates all emitted events in this thread under one trace_id."""
        tid = trace_id or f"tr_{uuid.uuid4().hex[:8]}"
        start_ts = start_monotonic if start_monotonic is not None else time.monotonic()
        stack = self._get_trace_stack()
        stack.append((tid, start_ts))
        try:
            yield tid
        finally:
            if stack:
                stack.pop()

    def emit(
        self,
        category: str,
        event_type: str,
        summary: str,
        *,
        outcome: str = 'info',
        device_name: Optional[str] = None,
        device_mac: Optional[str] = None,
        device_type: Optional[str] = None,
        target_name: Optional[str] = None,
        target_id: Optional[str] = None,
        target_type: Optional[str] = None,
        gateway: Optional[str] = None,
        protocol: Optional[str] = None,
        metrics: Optional[Dict[str, Any]] = None,
        reason: Optional[str] = None,
        details: Optional[Dict[str, Any]] = None,
        trace_id: Optional[str] = None,
        trace_start: Optional[float] = None,
    ) -> Dict[str, Any]:
        """Record an event into the ring buffer and fan out to SSE subscribers."""
        cat = category if category in VALID_CATEGORIES else 'system'
        out = outcome if outcome in VALID_OUTCOMES else 'info'

        now_dt = datetime.now(timezone.utc)
        now_mono = time.monotonic()

        active_trace_id = trace_id or self.current_trace_id()
        active_start = trace_start if trace_start is not None else self.current_trace_start()
        elapsed_ms = None
        if active_trace_id and active_start is not None:
            elapsed_ms = round(max(0.0, (now_mono - active_start) * 1000.0), 1)

        event: Dict[str, Any] = {
            'id': 0,  # filled under lock
            'ts': now_dt.isoformat(timespec='milliseconds').replace('+00:00', 'Z'),
            'epoch_ms': int(now_dt.timestamp() * 1000),
            'trace_id': active_trace_id,
            'elapsed_ms': elapsed_ms,
            'category': cat,
            'event_type': event_type,
            'outcome': out,
            'summary': summary,
        }

        if device_name is not None:
            event['device_name'] = device_name
        if device_mac is not None:
            event['device_mac'] = device_mac
        if device_type is not None:
            event['device_type'] = device_type
        if target_name is not None:
            event['target_name'] = target_name
        if target_id is not None:
            event['target_id'] = target_id
        if target_type is not None:
            event['target_type'] = target_type
        if gateway is not None:
            event['gateway'] = gateway
        if protocol is not None:
            event['protocol'] = protocol
        if metrics:
            # Strip None values to keep payloads compact
            clean_metrics = {k: v for k, v in metrics.items() if v is not None}
            if clean_metrics:
                event['metrics'] = clean_metrics
        if reason is not None:
            event['reason'] = reason
        if details:
            event['details'] = details

        with self._lock:
            event['id'] = self._next_id
            self._next_id += 1
            self._total_emitted += 1
            self._category_counts[cat] = self._category_counts.get(cat, 0) + 1
            self._outcome_counts[out] = self._outcome_counts.get(out, 0) + 1
            self._events.append(event)

        self._broadcast(event)
        return event

    def _broadcast(self, event: Dict[str, Any]) -> None:
        with self._sub_lock:
            queues = list(self._subscribers.values())
        for q in queues:
            try:
                q.put_nowait(event)
            except queue.Full:
                try:
                    q.get_nowait()
                except queue.Empty:
                    pass
                try:
                    q.put_nowait(event)
                except queue.Full:
                    pass

    def subscribe(self, client_id: Optional[str] = None) -> Optional[Tuple[str, queue.Queue]]:
        """Register an SSE subscriber. Returns None if max client cap is reached."""
        with self._sub_lock:
            # If the same client_id reconnects, immediately signal and replace its old stream
            if client_id and client_id in self._subscribers:
                old_q = self._subscribers.pop(client_id)
                self._signal_stop(old_q)

            if len(self._subscribers) >= MAX_SSE_SUBSCRIBERS:
                return None
            sub_id = client_id or uuid.uuid4().hex
            q: queue.Queue = queue.Queue(maxsize=SUBSCRIBER_QUEUE_SIZE)
            self._subscribers[sub_id] = q
            return sub_id, q

    @staticmethod
    def _signal_stop(q: queue.Queue) -> None:
        """Push a None sentinel to wake a blocked SSE generator immediately."""
        try:
            q.put_nowait(None)
        except queue.Full:
            try:
                q.get_nowait()
            except queue.Empty:
                pass
            try:
                q.put_nowait(None)
            except queue.Full:
                pass

    def unsubscribe(self, sub_id: str) -> bool:
        """Remove an SSE subscriber and wake its generator so Waitress frees the thread immediately."""
        with self._sub_lock:
            q = self._subscribers.pop(sub_id, None)
        if q is not None:
            self._signal_stop(q)
            return True
        return False

    def get_events(
        self,
        after_id: int = 0,
        limit: int = 200,
        category: Optional[str] = None,
        outcome: Optional[str] = None,
        search: Optional[str] = None,
    ) -> Tuple[List[Dict[str, Any]], int]:
        """Return matching events (oldest-to-newest) and the latest event ID."""
        limit = max(1, min(int(limit or 200), self._max_events))
        cat_filter = category.strip().lower() if category else None
        out_filter = outcome.strip().lower() if outcome else None
        search_lower = search.strip().lower() if search else None

        with self._lock:
            latest_id = self._next_id - 1
            snapshot = list(self._events)

        results: List[Dict[str, Any]] = []
        for ev in snapshot:
            if ev['id'] <= after_id:
                continue
            if cat_filter and cat_filter != 'all' and ev['category'] != cat_filter:
                continue
            if out_filter and out_filter != 'all':
                if out_filter == 'issues':
                    if ev['outcome'] not in ('warning', 'error'):
                        continue
                elif ev['outcome'] != out_filter:
                    continue
            if search_lower:
                haystack = ' '.join(
                    str(v) for v in (
                        ev.get('summary', ''),
                        ev.get('device_name', ''),
                        ev.get('device_mac', ''),
                        ev.get('target_name', ''),
                        ev.get('reason', ''),
                        ev.get('event_type', ''),
                        ev.get('trace_id', ''),
                        ev.get('gateway', ''),
                    ) if v
                ).lower()
                if search_lower not in haystack:
                    continue
            results.append(ev)

        if len(results) > limit:
            results = results[-limit:]

        return results, latest_id

    def get_stats(self) -> Dict[str, Any]:
        with self._lock:
            buffered = len(self._events)
            latest_id = self._next_id - 1
            total = self._total_emitted
            cats = dict(self._category_counts)
            outs = dict(self._outcome_counts)
        with self._sub_lock:
            sse_clients = len(self._subscribers)
        return {
            'total_emitted': total,
            'buffered': buffered,
            'max_events': self._max_events,
            'latest_id': latest_id,
            'sse_clients': sse_clients,
            'max_sse_clients': MAX_SSE_SUBSCRIBERS,
            'by_category': cats,
            'by_outcome': outs,
        }

    def clear(self) -> None:
        with self._lock:
            self._events.clear()
            self._category_counts = {cat: 0 for cat in VALID_CATEGORIES}
            self._outcome_counts = {out: 0 for out in VALID_OUTCOMES}


# Global singleton instance
event_inspector = EventInspector()
