"""Shared battery helpers used across device views and services."""
from __future__ import annotations

from statistics import median
from typing import Any, Dict, Optional, Tuple


DEFAULT_CR123A_MEDIAN_WINDOW = 7
DEFAULT_CR123A_SWAP_DELTA_MV = 150
CR123A_CURVE_VERSION = 2


def calculate_battery_percent(voltage_mv: int, battery_type: str = 'li_ion') -> Optional[int]:
    """Estimate battery percentage from voltage using chemistry-specific curves."""
    if voltage_mv < 500:  # voltage too low, pin floating
        return None

    normalized_type = (battery_type or 'li_ion').strip().lower()
    if normalized_type == 'cr123a':
        # Calibrated for ESP32 CR123A (Li-MnO2) discharge:
        # tolerant upper plateau (3000-3085 mV) for cell/ADC variance and 24h settling,
        # smooth mid-range, and calibrated low knee down to ~2590 mV ESP32 brownout.
        curve = [
            (2590, 0),
            (2640, 2),
            (2680, 5),
            (2750, 12),
            (2805, 20),
            (2860, 30),
            (2900, 40),
            (2935, 50),
            (2965, 60),
            (2990, 70),
            (3015, 80),
            (3040, 90),
            (3065, 96),
            (3085, 100),
        ]
    else:
        curve = [
            (3000, 0),
            (3300, 5),
            (3400, 10),
            (3500, 20),
            (3600, 35),
            (3700, 50),
            (3800, 70),
            (3900, 80),
            (4000, 90),
            (4100, 95),
            (4200, 100),
        ]

    if voltage_mv <= curve[0][0]:
        return 0
    if voltage_mv >= curve[-1][0]:
        return 100

    lower_v, lower_p = curve[0]
    for upper_v, upper_p in curve[1:]:
        if voltage_mv <= upper_v:
            if upper_v == lower_v:
                return int(upper_p)
            fraction = (voltage_mv - lower_v) / (upper_v - lower_v)
            percent = lower_p + fraction * (upper_p - lower_p)
            return max(0, min(100, int(round(percent))))
        lower_v, lower_p = upper_v, upper_p

    return 0


def update_battery_reading(
    voltage_mv: int,
    battery_type: str = 'li_ion',
    filter_state: Optional[Dict[str, Any]] = None,
    *,
    window_size: int = DEFAULT_CR123A_MEDIAN_WINDOW,
    swap_delta_mv: int = DEFAULT_CR123A_SWAP_DELTA_MV,
) -> Tuple[Optional[int], Optional[Dict[str, Any]], bool]:
    """Compute battery percentage with rolling-median + monotonic latch for CR123A.

    For rechargeable batteries (e.g. ``li_ion``), maps voltage directly and clears
    any primary-cell latch state so charging increases percentage normally.

    For primary ``cr123a`` cells:
      1. Detects a fresh battery swap when ``voltage_mv - prev_filtered_mv >= swap_delta_mv``
         and resets the rolling window + latch immediately.
      2. Applies a causal rolling median over the last ``window_size`` readings to
         reject transient RF TX / ADC sag spikes before mapping to percentage.
      3. Latches percentage monotonically downward so flat-plateau noise never ticks
         the displayed percentage back up.

    Returns:
        ``(battery_percent, new_filter_state, battery_swapped)`` where
        ``new_filter_state`` is a JSON-serializable dict (or ``None`` for non-CR123A).
    """
    if voltage_mv < 500:  # voltage too low, pin floating / USB powered
        return None, filter_state, False

    normalized_type = (battery_type or 'li_ion').strip().lower()
    if normalized_type != 'cr123a':
        return calculate_battery_percent(voltage_mv, normalized_type), None, False

    state = filter_state if isinstance(filter_state, dict) else {}
    raw_samples = state.get('samples')
    samples = [int(v) for v in raw_samples if isinstance(v, (int, float))] if isinstance(raw_samples, list) else []
    prev_filtered_mv = state.get('filtered_mv')
    prev_percent = state.get('percent')
    if state.get('curve_version') != CR123A_CURVE_VERSION:
        # Reset latched percentage when the CR123A curve changes so existing
        # devices recalculate cleanly while keeping their rolling voltage window.
        prev_percent = None

    swapped = False
    if isinstance(prev_filtered_mv, (int, float)) and (voltage_mv - prev_filtered_mv) >= swap_delta_mv:
        swapped = True
        samples = [int(voltage_mv)]
        prev_percent = None
    else:
        samples.append(int(voltage_mv))
        if len(samples) > max(1, window_size):
            samples = samples[-max(1, window_size):]

    filtered_mv = int(round(median(samples)))
    candidate_percent = calculate_battery_percent(filtered_mv, 'cr123a')

    if candidate_percent is not None and isinstance(prev_percent, (int, float)):
        percent = min(int(prev_percent), candidate_percent)
    else:
        percent = candidate_percent

    new_state: Dict[str, Any] = {
        'samples': samples,
        'filtered_mv': filtered_mv,
        'percent': percent,
        'curve_version': CR123A_CURVE_VERSION,
    }
    return percent, new_state, swapped