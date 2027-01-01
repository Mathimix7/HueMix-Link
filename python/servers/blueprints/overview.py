"""Overview routes blueprint for rooms, lights, and scenes."""
from flask import Blueprint, render_template, jsonify
from services.hue_state_manager import hue_state_manager
from controllers.color_controller import color_controller
from controllers.bridge_controller import BridgeController

overview_bp = Blueprint('overview', __name__)


@overview_bp.route('/rooms')
def rooms():
    """Render the rooms overview page."""
    return render_template('rooms.html')


@overview_bp.route('/lights')
def lights():
    """Render the lights overview page."""
    return render_template('lights.html')


@overview_bp.route('/scenes')
def scenes():
    """Render the scenes overview page."""
    return render_template('scenes.html')


@overview_bp.route('/rooms-overview')
def rooms_overview():
    """Render the comprehensive rooms overview page."""
    return render_template('rooms_overview.html')


def _build_group_overview(group_id, group_state, lights, group_type='room'):
    """
    Build one overview entry for a room or a zone.

    Rooms and zones share the same state-manager record shape (name, is_on,
    lights, current_scene_id), so the per-light color/brightness/scene logic
    is identical for both.
    """
    group_name = group_state.get('name', f'Unknown {group_type.capitalize()}')
    is_on = group_state.get('is_on', False)
    current_scene_id = group_state.get('current_scene_id')
    light_ids = group_state.get('lights', [])

    # Get scene name if available (zone scenes carry group_type 'zone')
    scene_name = None
    if current_scene_id:
        scene_info = hue_state_manager.get_scene_info(current_scene_id)
        if scene_info:
            scene_name = scene_info.get('name', 'Unknown Scene')
        else:
            # Scene not found in registry, use ID as fallback
            scene_name = f"Scene {current_scene_id[:8]}"

    # Process lights in this group
    group_lights = []
    total_brightness = 0
    on_count = 0
    colors = []

    for light_id in light_ids:
        light_state = lights.get(light_id, {})
        light_is_on = light_state.get('on', False)
        light_brightness = light_state.get('brightness', 0)
        light_name = light_state.get('name', f'Light {light_id[:8]}')
        model_id = light_state.get('model_id', 'LCT001')  # Default to gamut C

        # Get color information
        color_hex = None
        color_name = None
        color_mode = light_state.get('color_mode')

        # Check if light has xy color
        if color_mode == 'xy' and 'xy' in light_state:
            xy = light_state['xy']
            if isinstance(xy, dict) and 'x' in xy and 'y' in xy:
                x, y = xy['x'], xy['y']
                rgb = color_controller.xy_to_rgb(x, y, model_id)
                color_hex = color_controller.rgb_to_hex(rgb['r'], rgb['g'], rgb['b'])
                color_name = color_controller.get_color_name(rgb['r'], rgb['g'], rgb['b'])
        # Check if light has color temperature
        elif color_mode == 'ct' and 'ct' in light_state:
            ct = light_state['ct']
            r, g, b = color_controller.ct_to_rgb(ct)
            color_hex = color_controller.rgb_to_hex(r, g, b)
            kelvin = int(round(1e6/ct)) - 600
            color_name = f"{kelvin}K"

        # Default to warm white if no color info
        if not color_hex:
            color_hex = color_controller.rgb_to_hex(255, 216, 94)
            color_name = "White" if light_is_on else "Off"
            color_mode = 'white'

        if light_is_on:
            on_count += 1
            total_brightness += light_brightness

        group_lights.append({
            'id': light_id,
            'name': light_name,
            'is_on': light_is_on,
            'brightness': round(light_brightness, 1) if light_brightness else 0,
            'color_hex': color_hex,
            'color_name': color_name,
            'color_mode': color_mode
        })

    # Sort lights alphabetically by name (case-insensitive)
    group_lights.sort(key=lambda x: (x.get('name') or '').lower())
    colors = [l['color_hex'] for l in group_lights if l['is_on'] and l['color_hex']]

    # Calculate average brightness
    avg_brightness = round(total_brightness / on_count, 1) if on_count > 0 else 0

    entry = {
        'group_id': group_id,
        'group_type': group_type,
        'name': group_name,
        'is_on': is_on,
        'current_scene': scene_name,
        'current_scene_id': current_scene_id,
        'lights_count': len(light_ids),
        'lights_on': on_count,
        'avg_brightness': avg_brightness,
        'lights': group_lights,
        'colors': colors
    }
    # Keep the legacy key per group type ('room_id' / 'zone_id')
    entry[f'{group_type}_id'] = group_id
    return entry


@overview_bp.route('/api/rooms-overview/data')
def get_rooms_overview_data():
    """
    Get comprehensive overview data for all rooms and zones.

    Returns JSON with:
    - rooms: list of room entries (name, on/off state, lights with colors,
      brightness and on/off, current scene, average brightness)
    - zones: list of zone entries in the same shape
    """
    bridge_controller = BridgeController()
    config = bridge_controller.load_config()
    
    if not config or not config.get('ip'):
        return jsonify({
            "success": False,
            "error": "Hue Bridge not configured"
        }), 200
    
    try:
        rooms = hue_state_manager.get_all_rooms()
        zones = hue_state_manager.get_all_zones()
        lights = hue_state_manager.get_all_lights()

        overview_data = [
            _build_group_overview(room_id, room_state, lights, 'room')
            for room_id, room_state in rooms.items()
        ]
        # Sort by room name (case-insensitive)
        overview_data.sort(key=lambda x: (x.get('name') or '').lower())

        zone_data = [
            _build_group_overview(zone_id, zone_state, lights, 'zone')
            for zone_id, zone_state in zones.items()
        ]
        # Sort by zone name (case-insensitive)
        zone_data.sort(key=lambda x: (x.get('name') or '').lower())

        return jsonify({
            'success': True,
            'rooms': overview_data,
            'zones': zone_data
        })
    
    except Exception as e:
        return jsonify({
            'success': False,
            'error': str(e)
        }), 500
