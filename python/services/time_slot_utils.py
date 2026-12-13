"""Shared helpers for time-slot validation, sorting, and sunset resolution."""
from datetime import datetime
from typing import Dict, List, Optional, Tuple
import logging

logger = logging.getLogger(__name__)

SLOT_START_TYPES = {'fixed', 'sunset'}
MIN_SUNSET_OFFSET_MINUTES = -180
MAX_SUNSET_OFFSET_MINUTES = 180


def is_valid_hhmm(time_str) -> bool:
    """Validate 24-hour HH:MM time format."""
    if not isinstance(time_str, str):
        return False
    try:
        datetime.strptime(time_str, '%H:%M')
        return True
    except (TypeError, ValueError):
        return False


def hhmm_to_minutes(time_str: Optional[str]) -> Optional[int]:
    """Convert 'HH:MM' to minutes since midnight (0..1439)."""
    if not is_valid_hhmm(time_str):
        return None
    hour_str, minute_str = time_str.split(':')
    return int(hour_str) * 60 + int(minute_str)


def minutes_to_hhmm(total_minutes: int) -> str:
    """Convert minutes since midnight (wrapped modulo 1440) into 'HH:MM'."""
    wrapped = int(total_minutes) % 1440
    return f"{wrapped // 60:02d}:{wrapped % 60:02d}"


def normalize_slot_start(slot: Dict, index: int, allow_sunset: bool) -> Dict:
    """Validate and normalize start-time fields for a motion/door time slot.

    Supports backward-compatible fixed HH:MM slots as well as Hue Bridge sunset
    slots with a signed offset in minutes.
    """
    raw_start_type = slot.get('start_type')
    start_type = (raw_start_type or 'fixed').strip().lower() if isinstance(raw_start_type, str) or raw_start_type is None else ''

    if start_type not in SLOT_START_TYPES:
        raise ValueError(f"time_slots[{index}] start_type must be 'fixed' or 'sunset'")

    if start_type == 'sunset':
        if not allow_sunset:
            raise ValueError(
                'Sunset start time is unavailable because Home Location is not configured on your Hue Bridge'
            )

        raw_offset = slot.get('start_offset_minutes', 0)
        if raw_offset in (None, ''):
            offset_minutes = 0
        else:
            try:
                offset_minutes = int(raw_offset)
            except (TypeError, ValueError):
                raise ValueError(
                    f'time_slots[{index}] start_offset_minutes must be an integer between '
                    f'{MIN_SUNSET_OFFSET_MINUTES} and {MAX_SUNSET_OFFSET_MINUTES}'
                )

        if offset_minutes < MIN_SUNSET_OFFSET_MINUTES or offset_minutes > MAX_SUNSET_OFFSET_MINUTES:
            raise ValueError(
                f'time_slots[{index}] start_offset_minutes must be between '
                f'{MIN_SUNSET_OFFSET_MINUTES} and {MAX_SUNSET_OFFSET_MINUTES}'
            )

        return {
            'start_type': 'sunset',
            'start_time': '',
            'start_offset_minutes': offset_minutes,
        }

    start_time = (slot.get('start_time') or '').strip() if isinstance(slot.get('start_time'), str) else ''
    if not is_valid_hhmm(start_time):
        raise ValueError(f'time_slots[{index}] start_time must be HH:MM')

    return {
        'start_type': 'fixed',
        'start_time': start_time,
        'start_offset_minutes': 0,
    }


def resolve_slot_start_minutes(slot: Dict, sunset_minutes: Optional[int]) -> Optional[int]:
    """Resolve a time slot's effective start time in minutes since midnight (0..1439)."""
    if not isinstance(slot, dict):
        return None

    start_type = (slot.get('start_type') or 'fixed').strip().lower()
    if start_type == 'sunset':
        if sunset_minutes is None:
            return None
        try:
            offset = int(slot.get('start_offset_minutes', 0) or 0)
        except (TypeError, ValueError):
            offset = 0
        return (int(sunset_minutes) + offset) % 1440

    return hhmm_to_minutes(slot.get('start_time', '00:00'))


def sort_time_slots(slots: List[Dict], sunset_minutes: Optional[int] = None) -> List[Dict]:
    """Sort time slots chronologically by resolved start time."""
    def sort_key(item: Tuple[int, Dict]):
        idx, slot = item
        resolved = resolve_slot_start_minutes(slot, sunset_minutes)
        if resolved is not None:
            return (0, resolved, idx)
        # Keep unresolved sunset slots deterministically ordered after fixed slots
        try:
            offset = int(slot.get('start_offset_minutes', 0) or 0)
        except (TypeError, ValueError):
            offset = 0
        return (1, offset, idx)

    return [slot for _, slot in sorted(enumerate(slots), key=sort_key)]


def find_active_time_slot(
    time_slots: List[Dict],
    now_minutes: int,
    sunset_minutes: Optional[int] = None,
) -> Optional[Dict]:
    """Find the active time slot for ``now_minutes`` (0..1439) with midnight wrap-around."""
    if not time_slots:
        return None

    resolved_entries: List[Tuple[int, int, Dict]] = []
    skipped_sunset = 0

    for idx, slot in enumerate(time_slots):
        minutes = resolve_slot_start_minutes(slot, sunset_minutes)
        if minutes is None:
            if isinstance(slot, dict) and (slot.get('start_type') or 'fixed').strip().lower() == 'sunset':
                skipped_sunset += 1
            continue
        resolved_entries.append((minutes, idx, slot))

    if skipped_sunset:
        logger.warning(
            f"Skipped {skipped_sunset} sunset time slot(s): sunset time unavailable from Hue Bridge"
        )

    if not resolved_entries:
        return None

    resolved_entries.sort(key=lambda entry: (entry[0], entry[1]))

    active_slot = None
    for start_min, _, slot in resolved_entries:
        if start_min <= now_minutes:
            active_slot = slot
        else:
            break

    if active_slot is not None:
        return active_slot

    # Current time is before the first slot of the day: wrap around to the last slot
    return resolved_entries[-1][2]
