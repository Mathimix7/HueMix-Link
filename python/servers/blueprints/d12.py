"""D12 dice routes blueprint."""
from flask import Blueprint, render_template, request, jsonify
from services import data_manager, config_notifier
from constants import FILE_D12_DEVICES
import logging

logger = logging.getLogger(__name__)

d12_bp = Blueprint('d12', __name__, url_prefix='/d12')

# Simple per-face palette (matches automation_engine.handle_d12_event)
ALLOWED_FACE_ACTIONS = {'nothing', 'scene', 'on', 'off'}


def get_d12_devices():
    """Get all D12 dice from JSON file."""
    return data_manager.read_json(FILE_D12_DEVICES, default=[])


def save_d12_devices(devices):
    """Save all D12 dice to JSON file."""
    data_manager.write_json(FILE_D12_DEVICES, devices)


def get_d12_states():
    """Return compact state payload for all D12 dice (for polling)."""
    devices = get_d12_devices()
    result = {}
    for device in devices:
        result[device['id']] = {
            'last_face': device.get('last_face'),
            'last_face_at': device.get('last_face_at'),
            'last_roll': device.get('last_roll'),
            'last_confidence': device.get('last_confidence'),
            'last_seen': device.get('last_seen'),
            'battery_type': device.get('battery_type'),
            'battery_percent': device.get('battery_percent'),
            'battery_mv': device.get('battery_mv'),
            'battery_last_updated': device.get('battery_last_updated'),
        }
    return result


def _normalize_face_actions(raw_face_actions):
    """Validate and normalize the per-face action configuration.

    Each face has its own simple action and its own room/zone target.
    Returns a dict with keys '1'..'12'; each value is a dict:
    { 'action_type': str, 'target_id': str, 'target_type': str, 'target_name': str,
      'scene_id': str, 'scene_name': str }
    """
    if not isinstance(raw_face_actions, dict):
        raise ValueError('face_actions must be an object')

    normalized = {}
    for face in range(1, 13):
        key = str(face)
        entry = raw_face_actions.get(key) or {}
        if not isinstance(entry, dict):
            raise ValueError(f'face_actions[{key}] must be an object')

        action_type = (entry.get('action_type') or 'nothing').strip()
        if action_type not in ALLOWED_FACE_ACTIONS:
            raise ValueError(f'Invalid action for face {key}: {action_type}')

        face_entry = {'action_type': action_type}

        if action_type == 'nothing':
            normalized[key] = face_entry
            continue

        # scene / on / off all act on a room or zone
        target_id = (entry.get('target_id') or '').strip()
        target_type = (entry.get('target_type') or 'room').strip()
        if target_type not in ('room', 'zone'):
            target_type = 'room'

        if not target_id:
            raise ValueError(f'Face {key}: select a room or zone for this action')

        face_entry['target_id'] = target_id
        face_entry['target_type'] = target_type
        face_entry['target_name'] = (entry.get('target_name') or '').strip()

        if action_type == 'scene':
            scene_id = (entry.get('scene_id') or '').strip()
            if not scene_id:
                raise ValueError(f'Face {key}: scene action requires a scene')
            face_entry['scene_id'] = scene_id
            face_entry['scene_name'] = (entry.get('scene_name') or '').strip()

        normalized[key] = face_entry

    return normalized


def _normalize_retrigger_ms(raw_value):
    """Validate re-trigger threshold (0-60000 milliseconds)."""
    try:
        value = int(raw_value)
    except (TypeError, ValueError):
        raise ValueError('retrigger_ms must be an integer between 0 and 60000')

    if value < 0 or value > 60000:
        raise ValueError('retrigger_ms must be between 0 and 60000')

    return value


@d12_bp.route('/')
def d12_page():
    """Render the D12 dice configuration page."""
    return render_template('d12.html')


@d12_bp.route('/api/devices', methods=['GET'])
def get_devices_route():
    """Get all D12 dice."""
    devices = sorted(get_d12_devices(), key=lambda d: (d.get('name') or '').lower())
    return jsonify({'success': True, 'devices': devices})


@d12_bp.route('/api/devices/<device_id>', methods=['GET'])
def get_device_route(device_id):
    """Get one D12 by ID."""
    devices = get_d12_devices()
    for device in devices:
        if device['id'] == device_id:
            return jsonify({'success': True, 'device': device})
    return jsonify({'success': False, 'error': 'Device not found'}), 404


@d12_bp.route('/api/states', methods=['GET'])
def get_states_route():
    """Get current state for all D12 dice."""
    return jsonify({'success': True, 'd12_states': get_d12_states()})


@d12_bp.route('/api/devices/<device_id>/rename', methods=['POST'])
def rename_device(device_id):
    """Rename a D12 dice."""
    data = request.get_json(silent=True) or {}
    new_name = (data.get('name') or '').strip()

    if not new_name:
        return jsonify({'success': False, 'error': 'Device name is required'}), 400

    devices = get_d12_devices()
    for device in devices:
        if device['id'] == device_id:
            old_name = device.get('name', 'Unnamed D12')
            device['name'] = new_name
            save_d12_devices(devices)

            config_notifier.notify_change('d12_rename', {
                'device_id': device_id,
                'old_name': old_name,
                'new_name': new_name,
                'device': device,
            })

            return jsonify({'success': True, 'device': device})

    return jsonify({'success': False, 'error': 'Device not found'}), 404


@d12_bp.route('/api/configure', methods=['POST'])
def configure_d12():
    """Configure a D12 dice: per-face actions/targets, mirror mode, re-trigger."""
    data = request.get_json(silent=True) or {}
    device_id = data.get('device_id')

    if not device_id:
        return jsonify({'success': False, 'error': 'Device ID is required'}), 400

    devices = get_d12_devices()
    device = None
    for item in devices:
        if item['id'] == device_id:
            device = item
            break
    if device is None:
        return jsonify({'success': False, 'error': 'Device not found'}), 404

    # Capture the previous threshold BEFORE mutating, so we can detect changes.
    # New key is milliseconds; fall back to the legacy seconds key.
    stored_config = device.get('config') or {}
    previous_retrigger = stored_config.get('retrigger_ms')
    if previous_retrigger is None:
        previous_retrigger = stored_config.get('retrigger_seconds', 2) * 1000

    try:
        face_actions = _normalize_face_actions(data.get('face_actions'))
    except ValueError as exc:
        return jsonify({'success': False, 'error': str(exc)}), 400

    try:
        retrigger_ms = _normalize_retrigger_ms(data.get('retrigger_ms', 2000))
    except ValueError as exc:
        return jsonify({'success': False, 'error': str(exc)}), 400

    enabled = bool(data.get('enabled', stored_config.get('enabled', True)))
    mirror_mode = bool(data.get('mirror_mode', False))

    config = device.get('config') or {}
    config.update({
        'enabled': enabled,
        'mirror_mode': mirror_mode,
        'retrigger_ms': retrigger_ms,
        'face_actions': face_actions,
    })
    device['config'] = config

    # A dice counts as configured once any face has an action assigned
    device['configured'] = any(
        entry['action_type'] != 'nothing' for entry in face_actions.values()
    )

    if retrigger_ms != previous_retrigger:
        # Flag the device so the network server pushes the new threshold
        # the next time it checks in (the device is usually asleep).
        device['pending_retrigger_update'] = True

    save_d12_devices(devices)

    config_notifier.notify_change('d12_config', {
        'device_id': device_id,
        'mac_address': device.get('mac_address'),
        'config': config,
    })

    return jsonify({'success': True, 'config': config, 'device': device})


@d12_bp.route('/api/<device_id>/toggle', methods=['POST'])
def toggle_enabled(device_id):
    """Enable or disable a D12 dice."""
    data = request.get_json(silent=True) or {}
    enabled = bool(data.get('enabled', True))

    devices = get_d12_devices()
    for device in devices:
        if device['id'] == device_id:
            config = device.get('config') or {}
            config['enabled'] = enabled
            device['config'] = config
            save_d12_devices(devices)

            config_notifier.notify_change('d12_toggle', {
                'device_id': device_id,
                'enabled': enabled,
            })

            return jsonify({'success': True, 'enabled': enabled})

    return jsonify({'success': False, 'error': 'Device not found'}), 404


@d12_bp.route('/api/devices/<device_id>', methods=['DELETE'])
def delete_device(device_id):
    """Delete a D12 dice from configuration and revoke its Security v2 radio trust (keeping its saved PIN)."""
    devices = get_d12_devices()
    deleted_device = next((d for d in devices if d['id'] == device_id), None)
    original_length = len(devices)
    devices = [device for device in devices if device['id'] != device_id]

    if len(devices) == original_length:
        return jsonify({'success': False, 'error': 'Device not found'}), 404

    save_d12_devices(devices)

    if deleted_device and deleted_device.get('mac_address'):
        try:
            from network.network_server import network_server
            network_server.revoke_device(
                deleted_device['mac_address'],
                keep_pin=True,
                last_name=deleted_device.get('name'),
            )
        except Exception as e:
            logger.warning(f"Failed to revoke Security v2 access for D12 {deleted_device.get('mac_address')}: {e}")

    config_notifier.notify_change('d12_delete', {
        'device_id': device_id,
    })

    return jsonify({'success': True, 'message': 'Device deleted successfully'})
