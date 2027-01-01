"""API routes blueprint for rooms and scenes."""
from flask import Blueprint, jsonify, request
from controllers.bridge_controller import BridgeController
from services.hue_service import hue_service
from services.hue_state_manager import hue_state_manager
from network.network_server import network_server
from network.device_manager import device_manager
from network.pairing_manager import pairing_manager
from services.plugin_manager import plugin_manager
from services.automation_service import automation_service
import logging

try:
    import psutil  # type: ignore
except Exception:
    psutil = None

logger = logging.getLogger(__name__)

api_bp = Blueprint('api', __name__, url_prefix='/api')

# Initialize bridge controller
bridge_controller = BridgeController()


def _get_cpu_temperature_c():
    """Best-effort CPU temperature in Celsius. Returns None if unavailable."""
    if not psutil:
        return None

    try:
        temps = psutil.sensors_temperatures(fahrenheit=False)
        if not temps:
            return None

        for key in ("coretemp", "cpu-thermal", "soc_thermal", "k10temp"):
            entries = temps.get(key)
            if entries:
                current = getattr(entries[0], "current", None)
                if current is not None:
                    return round(float(current), 1)

        for entries in temps.values():
            if entries:
                current = getattr(entries[0], "current", None)
                if current is not None:
                    return round(float(current), 1)
    except Exception:
        return None

    return None


@api_bp.route('/rooms', methods=['GET'])
def get_rooms():
    """Get all rooms from state manager with their scenes."""
    config = bridge_controller.load_config()
    
    if not config or not config.get('ip'):
        return jsonify({
            "success": False,
            "error": "Hue Bridge not configured",
            "needs_config": True,
            "rooms": []
        }), 200
    
    try:
        # Get rooms from state manager
        all_rooms = hue_state_manager.get_all_rooms()
        
        # Get all scenes from Hue Bridge
        hue = hue_service.get_controller()
        all_scenes = hue.get_scenes() if hue else []
        
        # Format rooms for frontend
        rooms = []
        for room_id, room_state in all_rooms.items():
            light_count = len(room_state.get('lights', []))
            
            # Get scenes for this room
            room_scenes = [
                {
                    "id": scene["id"],
                    "name": scene["metadata"]["name"]
                }
                for scene in all_scenes
                if scene.get("group", {}).get("rid") == room_id
            ]
            room_scenes.sort(key=lambda x: (x.get('name') or '').lower())
            
            rooms.append({
                "id": room_id,
                "name": room_state.get('name', 'Unknown'),
                "light_count": light_count,
                "is_on": room_state.get('is_on', False),
                "scenes": room_scenes
            })
        
        # Sort by name
        rooms.sort(key=lambda x: x['name'].lower())
        
        return jsonify({
            "success": True,
            "rooms": rooms
        })
    
    except Exception as e:
        return jsonify({
            "success": False,
            "error": f"Failed to fetch rooms: {str(e)}",
            "rooms": []
        }), 200


@api_bp.route('/rooms/<room_id>/scenes', methods=['GET'])
def get_room_scenes(room_id):
    """Get scenes for a specific room from Hue Bridge."""
    hue = hue_service.get_controller()
    
    if not hue:
        return jsonify({
            "success": False,
            "error": "Hue Bridge not configured",
            "needs_config": True,
            "scenes": []
        }), 200
    
    try:
        all_scenes = hue.get_scenes()
        
        # Filter scenes for this room
        room_scenes = [
            {
                "id": scene["id"],
                "name": scene["metadata"]["name"],
                "room_id": room_id
            }
            for scene in all_scenes
            if scene.get("group", {}).get("rid") == room_id
        ]
        room_scenes.sort(key=lambda x: (x.get('name') or '').lower())
        
        return jsonify({"success": True, "scenes": room_scenes})
    
    except Exception as e:
        return jsonify({
            "success": False,
            "error": f"Failed to fetch scenes: {str(e)}",
            "needs_config": True,
            "scenes": []
        }), 200


@api_bp.route('/groups', methods=['GET'])
def get_groups():
    """Get all rooms and zones from state manager with their scenes.

    Used by device configuration pages to let devices target either a room or a zone.
    """
    config = bridge_controller.load_config()
    
    if not config or not config.get('ip'):
        return jsonify({
            "success": False,
            "error": "Hue Bridge not configured",
            "needs_config": True,
            "groups": []
        }), 200
    
    try:
        # Get rooms and zones from state manager
        all_rooms = hue_state_manager.get_all_rooms()
        all_zones = hue_state_manager.get_all_zones()
        
        # Get all scenes from Hue Bridge
        hue = hue_service.get_controller()
        all_scenes = hue.get_scenes() if hue else []
        
        # Format groups for frontend
        groups = []
        for group_type, group_states in (('room', all_rooms), ('zone', all_zones)):
            for group_id, group_state in group_states.items():
                light_count = len(group_state.get('lights', []))
                
                # Get scenes for this group
                group_scenes = [
                    {
                        "id": scene["id"],
                        "name": scene["metadata"]["name"]
                    }
                    for scene in all_scenes
                    if scene.get("group", {}).get("rid") == group_id
                ]
                group_scenes.sort(key=lambda x: (x.get('name') or '').lower())
                
                groups.append({
                    "id": group_id,
                    "name": group_state.get('name', 'Unknown'),
                    "type": group_type,
                    "light_count": light_count,
                    "is_on": group_state.get('is_on', False),
                    "scenes": group_scenes
                })
        
        # Sort by type, then name
        groups.sort(key=lambda x: (x['type'], x['name'].lower()))
        
        return jsonify({
            "success": True,
            "groups": groups
        })
    
    except Exception as e:
        return jsonify({
            "success": False,
            "error": f"Failed to fetch groups: {str(e)}",
            "groups": []
        }), 200


@api_bp.route('/groups/<group_id>/scenes', methods=['GET'])
def get_group_scenes(group_id):
    """Get scenes for a specific room or zone from Hue Bridge."""
    hue = hue_service.get_controller()
    
    if not hue:
        return jsonify({
            "success": False,
            "error": "Hue Bridge not configured",
            "needs_config": True,
            "scenes": []
        }), 200
    
    try:
        all_scenes = hue.get_scenes()
        
        # Filter scenes for this group (works identically for rooms and zones)
        group_scenes = [
            {
                "id": scene["id"],
                "name": scene["metadata"]["name"],
                "group_id": group_id
            }
            for scene in all_scenes
            if scene.get("group", {}).get("rid") == group_id
        ]
        group_scenes.sort(key=lambda x: (x.get('name') or '').lower())
        
        return jsonify({"success": True, "scenes": group_scenes})
    
    except Exception as e:
        return jsonify({
            "success": False,
            "error": f"Failed to fetch scenes: {str(e)}",
            "needs_config": True,
            "scenes": []
        }), 200


@api_bp.route('/scenes/all', methods=['GET'])
def get_all_scenes():
    """Get all scenes from state manager with room names."""
    config = bridge_controller.load_config()
    
    if not config or not config.get('ip'):
        return jsonify({
            "success": False,
            "error": "Hue Bridge not configured",
            "needs_config": True,
            "scenes": []
        }), 200
    
    try:
        # Get scenes and rooms from state manager
        all_scenes = hue_state_manager._scenes  # Access scenes dict directly
        all_rooms = hue_state_manager.get_all_rooms()
        
        # Create a map of room IDs to names
        room_map = {rid: room.get('name', 'Unknown') for rid, room in all_rooms.items()}
        
        # Format scenes with room names
        scenes = []
        for scene_id, scene_data in all_scenes.items():
            # Only surface room scenes here; zone-targeted scenes are handled
            # by device configuration flows (zones are not part of the overview UI).
            if scene_data.get('group_type', 'room') != 'room':
                continue
            room_id = scene_data.get('room_id')
            scenes.append({
                "id": scene_id,
                "name": scene_data.get('name', f'Scene {scene_id[:8]}'),
                "room_id": room_id,
                "room_name": room_map.get(room_id, "Unknown Room")
            })
        
        # Sort by room name, then scene name
        scenes.sort(key=lambda x: (x['room_name'].lower(), x['name'].lower()))
        
        return jsonify({"success": True, "scenes": scenes})
    
    except Exception as e:
        return jsonify({
            "success": False,
            "error": f"Failed to fetch scenes: {str(e)}",
            "needs_config": True,
            "scenes": []
        }), 200


@api_bp.route('/lights/all', methods=['GET'])
def get_all_lights():
    """Get all lights from state manager with room information."""
    config = bridge_controller.load_config()
    
    if not config or not config.get('ip'):
        return jsonify({
            "success": False,
            "error": "Hue Bridge not configured",
            "needs_config": True,
            "lights": []
        }), 200
    
    try:
        # Get lights and rooms from state manager
        all_lights = hue_state_manager.get_all_lights()
        all_rooms = hue_state_manager.get_all_rooms()
        
        # Create a map of room IDs to room names
        room_names = {rid: room.get('name', 'Unknown') for rid, room in all_rooms.items()}
        
        # Format lights for frontend
        lights = []
        for light_id, light_state in all_lights.items():
            room_id = light_state.get('room_id')
            room_name = room_names.get(room_id, 'Unassigned') if room_id else 'Unassigned'
            
            lights.append({
                "id": light_id,
                "name": light_state.get('name', f'Light {light_id[:8]}'),
                "on": light_state.get('on', False),
                "brightness": light_state.get('brightness'),
                "room_id": room_id,
                "room_name": room_name,
                "model_id": light_state.get('model_id', 'LCT001')
            })
        
        # Sort by room name, then light name
        lights.sort(key=lambda x: (x['room_name'].lower(), x['name'].lower()))
        
        return jsonify({"success": True, "lights": lights})
    
    except Exception as e:
        return jsonify({
            "success": False,
            "error": f"Failed to fetch lights: {str(e)}",
            "needs_config": True,
            "lights": []
        }), 200


@api_bp.route('/rooms/<room_id>', methods=['GET'])
def get_room_detail(room_id):
    """Get detailed information about a specific room."""
    hue = hue_service.get_controller()
    
    if not hue:
        return jsonify({
            "success": False,
            "error": "Hue Bridge not configured",
            "needs_config": True
        }), 200
    
    try:
        room = hue.get_room(room_id)
        all_lights = hue.get_lights()  # Fetch all lights at once
        all_devices = hue.get_devices()  # Fetch all devices at once
        
        # Create a map of light IDs to light data
        light_map = {light['id']: light for light in all_lights}
        
        # Create a map of device IDs to light IDs
        device_to_light = {}
        for device in all_devices:
            device_id = device['id']
            for service in device.get('services', []):
                if service.get('rtype') == 'light':
                    light_id = service.get('rid')
                    if light_id:
                        device_to_light[device_id] = light_id
        
        # Get lights in this room
        lights = []
        for child in room.get('children', []):
            if child.get('rtype') == 'device':
                device_id = child.get('rid')
                if device_id and device_id in device_to_light:
                    light_id = device_to_light[device_id]
                    if light_id in light_map:
                        light = light_map[light_id]
                        lights.append({
                            'id': light_id,
                            'name': light['metadata']['name'],
                            'on': light.get('on', {}).get('on', False),
                            'brightness': light.get('dimming', {}).get('brightness')
                        })
        lights.sort(key=lambda x: (x.get('name') or '').lower())
        
        # Get room on/off status
        is_on = False
        try:
            is_on = hue.is_room_on(room_id)
        except Exception:
            pass
        
        # Get scenes for this room
        all_scenes = hue.get_scenes()
        room_scenes = [
            {
                "id": scene["id"],
                "name": scene["metadata"]["name"]
            }
            for scene in all_scenes
            if scene.get("group", {}).get("rid") == room_id
        ]
        room_scenes.sort(key=lambda x: (x.get('name') or '').lower())
        
        return jsonify({
            "success": True,
            "room": {
                "id": room_id,
                "name": room['metadata']['name'],
                "is_on": is_on,
                "lights": lights,
                "scenes": room_scenes
            }
        })
    
    except Exception as e:
        return jsonify({
            "success": False,
            "error": f"Failed to fetch room details: {str(e)}"
        }), 200


@api_bp.route('/rooms/<room_id>/toggle', methods=['POST'])
def toggle_room(room_id):
    """Toggle a room on or off."""
    hue = hue_service.get_controller()
    
    if not hue:
        return jsonify({
            "success": False,
            "error": "Hue Bridge not configured"
        }), 200
    
    try:
        # Get current room status
        is_on = hue.is_room_on(room_id)
        
        # Get the grouped_light service for the room
        room = hue.get_room(room_id)
        services = room.get('services', [])
        grouped_light_id = None
        
        for service in services:
            if service.get('rtype') == 'grouped_light':
                grouped_light_id = service.get('rid')
                break
        
        if not grouped_light_id:
            return jsonify({
                "success": False,
                "error": "Room has no grouped light service"
            }), 200
        
        # Toggle the room
        new_state = not is_on
        hue._put_resource('grouped_light', grouped_light_id, {"on": {"on": new_state}})
        
        
        return jsonify({
            "success": True,
            "is_on": new_state
        })
    
    except Exception as e:
        return jsonify({
            "success": False,
            "error": f"Failed to toggle room: {str(e)}"
        }), 200


@api_bp.route('/lights/<light_id>/toggle', methods=['POST'])
def toggle_light(light_id):
    """Toggle a light on or off."""
    hue = hue_service.get_controller()
    
    if not hue:
        return jsonify({
            "success": False,
            "error": "Hue Bridge not configured"
        }), 200
    
    try:
        light = hue.get_light(light_id)
        is_on = light.get('on', {}).get('on', False)
        
        # Toggle the light
        new_state = not is_on
        hue.set_light(light_id, {"on": {"on": new_state}})
        
        
        return jsonify({
            "success": True,
            "is_on": new_state
        })
    
    except Exception as e:
        return jsonify({
            "success": False,
            "error": f"Failed to toggle light: {str(e)}"
        }), 200


@api_bp.route('/scenes/<scene_id>/activate', methods=['POST'])
def activate_scene(scene_id):
    """Activate a scene."""
    hue = hue_service.get_controller()
    
    if not hue:
        return jsonify({
            "success": False,
            "error": "Hue Bridge not configured"
        }), 200
    
    try:
        # Get scene info to find the room
        scene = hue.get_scene(scene_id)
        group_info = scene.get('group', {})
        
        # Activate the scene by setting recall action
        hue._put_resource('scene', scene_id, {"recall": {"action": "active"}})
        
        
        return jsonify({
            "success": True,
            "message": "Scene activated"
        })
    
    except Exception as e:
        return jsonify({
            "success": False,
            "error": f"Failed to activate scene: {str(e)}"
        }), 200


@api_bp.route('/overview/counts', methods=['GET'])
def get_overview_counts():
    """Get counts of rooms, lights, and scenes from state manager."""
    config = bridge_controller.load_config()
    
    if not config or not config.get('ip'):
        return jsonify({
            "success": False,
            "error": "Hue Bridge not configured",
            "needs_config": True
        }), 200
    
    try:
        summary = hue_state_manager.get_current_state_summary()
        
        return jsonify({
            "success": True,
            "counts": {
                "rooms": summary.get('total_rooms', 0),
                "lights": summary.get('total_lights', 0),
                "scenes": summary.get('total_scenes', 0)
            }
        })
    
    except Exception as e:
        return jsonify({
            "success": False,
            "error": f"Failed to fetch counts: {str(e)}"
        }), 200


@api_bp.route('/sun/status', methods=['GET'])
def get_sun_status():
    """Return Hue Bridge geolocation / sunset availability and today's sunset time."""
    config = bridge_controller.load_config()
    if not config or not config.get('ip'):
        return jsonify({
            "success": True,
            "configured": False,
            "available": False,
            "sunset_time": None,
            "day_type": None,
            "reason": "Hue Bridge is not configured",
        })

    hue = hue_service.get_controller()
    force_refresh = request.args.get('refresh', '').strip().lower() in ('1', 'true', 'yes')
    state = hue_state_manager.get_sunset_info(
        hue_controller=hue,
        force_refresh=force_refresh,
        max_age_seconds=15,
    )

    configured = bool(state.get('is_configured'))
    available = bool(state.get('available'))
    day_type = state.get('day_type')
    sunset_time = state.get('sunset_time')

    reason = None
    if not hue:
        reason = "Hue Bridge is not connected"
    elif not configured:
        reason = "Home Location is not configured on your Hue Bridge (set it in the Philips Hue app)"
    elif not available:
        if day_type in ('polar_day', 'polar_night'):
            reason = f"No sunset today ({day_type.replace('_', ' ')})"
        else:
            reason = "Sunset time is currently unavailable from Hue Bridge"

    return jsonify({
        "success": True,
        "configured": configured,
        "available": available,
        "sunset_time": sunset_time,
        "day_type": day_type,
        "reason": reason,
    })


@api_bp.route('/status/bridge', methods=['GET'])
def get_bridge_status():
    """Get Hue Bridge connection status."""
    config = bridge_controller.load_config()
    
    if not config:
        return jsonify({
            "configured": False,
            "connected": False
        })
    
    # Test connection using hue_service
    hue = hue_service.get_controller()
    if not hue:
        return jsonify({
            "configured": True,
            "connected": False,
            "ip": config['ip']
        })
    
    try:
        bridge_data = hue.get_bridge()[0]
        
        return jsonify({
            "configured": True,
            "connected": True,
            "ip": config['ip'],
            "name": bridge_data.get('metadata', {}).get('name', 'Hue Bridge'),
            "bridgeid": bridge_data.get('id', 'N/A')
        })
    except Exception:
        return jsonify({
            "configured": True,
            "connected": False,
            "ip": config['ip']
        })


@api_bp.route('/status/udp', methods=['GET'])
def get_udp_status():
    """Get UDP Network status."""
    try:        
        running = network_server.running
        port = network_server.udp_port
        
        gateways = device_manager.get_all_gateways()
        
        return jsonify({
            "running": running,
            "port": port,
            "gateways": len(gateways)
        })
    except Exception as e:
        return jsonify({
            "running": False,
            "port": 7777,
            "gateways": 0
        })


@api_bp.route('/status/automation', methods=['GET'])
def get_automation_status():
    """Get Automation Engine status."""
    try:
        initialized = automation_service.is_initialized()
        engine = automation_service.get_engine()
        running = bool(engine.running) if engine else False

        info = None
        if initialized and running:
            info = 'Engine initialized and running'
        elif initialized and not running:
            info = 'Engine initialized but stopped'
        else:
            info = 'Engine not initialized'

        return jsonify({
            "initialized": initialized,
            "running": running,
            "info": info
        })

    except Exception as e:
        return jsonify({
            "initialized": False,
            "running": False,
            "info": str(e)
        }), 500


@api_bp.route('/status/system', methods=['GET'])
def get_system_status():
    """Get host system metrics (CPU, RAM, temperature)."""
    if not psutil:
        return jsonify({
            "success": False,
            "error": "psutil is not available",
            "cpu_percent": None,
            "ram_percent": None,
            "temperature_c": None
        }), 200

    try:
        cpu_percent = round(float(psutil.cpu_percent(interval=0.1)), 1)
        ram_percent = round(float(psutil.virtual_memory().percent), 1)
        temperature_c = _get_cpu_temperature_c()

        return jsonify({
            "success": True,
            "cpu_percent": cpu_percent,
            "ram_percent": ram_percent,
            "temperature_c": temperature_c
        })
    except Exception as e:
        return jsonify({
            "success": False,
            "error": str(e),
            "cpu_percent": None,
            "ram_percent": None,
            "temperature_c": None
        }), 200


# ===== Pairing Mode Endpoints =====

def _parse_version_major(version_str) -> int:
    try:
        return int(str(version_str or "0").strip().lstrip("v").split(".")[0])
    except (ValueError, IndexError):
        return 0


def _get_security_v2_readiness() -> dict:
    """Check whether all gateways are >= 4.0.0 and list v1 vs v2 devices."""
    from network.security_store import security_store

    outdated_gateways = []
    v1_devices = []
    v2_devices = []

    def _record_device(name: str, mac: str, dev_type: str):
        entry = {"name": name, "mac": mac, "type": dev_type}
        if security_store.is_v2_device(mac):
            v2_devices.append(entry)
        else:
            v1_devices.append(entry)

    gateways = device_manager.get_all_gateways()
    gateway_wifi_macs = set()

    for gw in gateways:
        gw_name = gw.get("name") or gw.get("mac_address") or "Gateway"
        wifi_mac = gw.get("mac_address")
        radio_mac = gw.get("radio_mac")
        endpoint = gw.get("transport_endpoint") or gw.get("ip_address") or ""
        is_serial = (gw.get("transport") == "usb_serial") or (
            isinstance(endpoint, str) and endpoint.startswith("serial://")
        )

        if wifi_mac:
            gateway_wifi_macs.add(wifi_mac.upper())
            if not is_serial:
                ver_net = gw.get("version_net") or "0.0.0"
                if _parse_version_major(ver_net) < 4:
                    outdated_gateways.append({
                        "name": gw_name,
                        "mac": wifi_mac,
                        "role": "net",
                        "version": ver_net,
                    })
                _record_device(f"{gw_name} (Net)", wifi_mac, "gateway_net")

        if radio_mac:
            ver_radio = gw.get("version_radio") or "0.0.0"
            if _parse_version_major(ver_radio) < 4:
                outdated_gateways.append({
                    "name": gw_name,
                    "mac": radio_mac,
                    "role": "radio",
                    "version": ver_radio,
                })
            _record_device(f"{gw_name} (Radio)", radio_mac, "gateway_radio")

    for light in device_manager.get_all_lights():
        mac = light.get("mac_address")
        if mac:
            _record_device(light.get("name") or f"Light {mac[-8:]}", mac, "lightstrip")

    for btn in device_manager.get_all_buttons():
        mac = btn.get("mac_address")
        if not mac or mac.upper() in gateway_wifi_macs:
            continue
        _record_device(
            btn.get("name") or f"Button {mac[-8:]}",
            mac,
            "remote" if btn.get("device_type") == 4 else "button",
        )

    for sensor in device_manager.get_all_motion_sensors():
        mac = sensor.get("mac_address")
        if mac:
            _record_device(sensor.get("name") or f"Motion {mac[-8:]}", mac, "motion_sensor")

    for sensor in device_manager.get_all_door_sensors():
        mac = sensor.get("mac_address")
        if mac:
            _record_device(sensor.get("name") or f"Door {mac[-8:]}", mac, "door_sensor")

    for dice in device_manager.get_all_d12_devices():
        mac = dice.get("mac_address")
        if mac:
            _record_device(dice.get("name") or f"D12 {mac[-8:]}", mac, "d12_dice")

    try:
        from services.plugin_manager import plugin_manager
        for pd in plugin_manager.collect_plugin_ota_devices():
            mac = pd.get("mac_address")
            if mac:
                _record_device(pd.get("name") or f"Plugin {mac[-8:]}", mac, "plugin")
    except Exception:
        pass

    return {
        "all_gateways_v2_ready": len(outdated_gateways) == 0,
        "outdated_gateways": outdated_gateways,
        "v1_devices": v1_devices,
        "v1_device_count": len(v1_devices),
        "v2_devices": v2_devices,
        "v2_device_count": len(v2_devices),
    }


def _build_active_device_name_map() -> dict:
    """Return uppercased MAC -> display name for all currently registered devices."""
    names = {}
    for gw in device_manager.get_all_gateways():
        gw_name = gw.get("name") or gw.get("mac_address") or "Gateway"
        if gw.get("mac_address"):
            names[gw["mac_address"].upper()] = f"{gw_name} (Net)"
        if gw.get("radio_mac"):
            names[gw["radio_mac"].upper()] = f"{gw_name} (Radio)"
    for light in device_manager.get_all_lights():
        if light.get("mac_address"):
            names[light["mac_address"].upper()] = light.get("name") or f"Light {light['mac_address'][-8:]}"
    for btn in device_manager.get_all_buttons():
        if btn.get("mac_address"):
            names.setdefault(btn["mac_address"].upper(), btn.get("name") or f"Button {btn['mac_address'][-8:]}")
    for sensor in device_manager.get_all_motion_sensors():
        if sensor.get("mac_address"):
            names[sensor["mac_address"].upper()] = sensor.get("name") or f"Motion {sensor['mac_address'][-8:]}"
    for sensor in device_manager.get_all_door_sensors():
        if sensor.get("mac_address"):
            names[sensor["mac_address"].upper()] = sensor.get("name") or f"Door {sensor['mac_address'][-8:]}"
    for dice in device_manager.get_all_d12_devices():
        if dice.get("mac_address"):
            names[dice["mac_address"].upper()] = dice.get("name") or f"D12 {dice['mac_address'][-8:]}"
    try:
        from services.plugin_manager import plugin_manager
        for pd in plugin_manager.collect_plugin_ota_devices():
            if pd.get("mac_address"):
                names[pd["mac_address"].upper()] = pd.get("name") or f"Plugin {pd['mac_address'][-8:]}"
    except Exception:
        pass
    return names


@api_bp.route('/security/pins', methods=['GET'])
def list_security_pins():
    """List saved device pairing PINs (both active and revoked/removed devices)."""
    from network.security_store import security_store
    try:
        active_names = _build_active_device_name_map()
        pins = []
        for entry in security_store.list_saved_pins():
            mac_up = entry["mac"].upper()
            is_active = (not entry["revoked"]) and (mac_up in active_names)
            pins.append({
                "mac": entry["mac"],
                "pin": entry["pin"],
                "revoked": entry["revoked"] or (not is_active),
                "active": is_active,
                "name": active_names.get(mac_up) or entry.get("last_name") or entry["mac"],
            })
        pins.sort(key=lambda p: ((p.get("name") or "").lower(), (p.get("mac") or "").lower()))
        return jsonify({"success": True, "pins": pins})
    except Exception as e:
        return jsonify({"success": False, "error": str(e)}), 500


@api_bp.route('/security/pins/<device_mac>', methods=['DELETE'])
def delete_security_pin(device_mac):
    """Permanently delete a saved device PIN (and remove its revoked security record)."""
    from network.security_store import security_store
    try:
        deleted = security_store.forget_device_pin(device_mac)
        if not deleted:
            return jsonify({"success": False, "error": "Saved PIN not found"}), 404
        return jsonify({"success": True, "mac": device_mac})
    except ValueError as ve:
        return jsonify({"success": False, "error": str(ve)}), 400
    except Exception as e:
        return jsonify({"success": False, "error": str(e)}), 500


@api_bp.route('/security/flags', methods=['GET', 'POST'])
def security_flags():
    """Get or update Security v2 runtime safety flags."""
    from services.config_manager import config_manager
    try:
        readiness = _get_security_v2_readiness()
        if request.method == 'GET':
            return jsonify({
                "success": True,
                "flags": config_manager.get_security_flags(),
                "readiness": readiness,
            })

        data = request.get_json() or {}
        allowed = {'security_v2_decode', 'security_v2_pair', 'security_v2_send', 'require_v2', 'allow_v1'}
        for key in data:
            if key not in allowed:
                return jsonify({"success": False, "error": f"Unknown flag: {key}"}), 400

        # Block enabling Security v2 until all registered gateways are running >= 4.0.0
        enabling_v2 = any(
            bool(data.get(k)) for k in ('security_v2_pair', 'security_v2_send', 'require_v2')
        )
        if enabling_v2 and not readiness["all_gateways_v2_ready"]:
            outdated_desc = ", ".join(
                f"{g['name']} ({g['role']} v{g['version']})"
                for g in readiness["outdated_gateways"]
            )
            return jsonify({
                "success": False,
                "error": f"All gateways must be updated to firmware 4.0.0 or higher before enabling Security v2. Outdated: {outdated_desc}",
                "readiness": readiness,
            }), 400

        # Prevent locking out all devices (both Security v2 disabled AND allow_v1 disabled)
        current_flags = config_manager.get_security_flags()
        projected_flags = dict(current_flags)
        for key, val in data.items():
            projected_flags[key] = bool(val)
        v2_active = bool(projected_flags.get('security_v2_pair') and projected_flags.get('security_v2_send'))
        if not v2_active and not projected_flags.get('allow_v1', True):
            return jsonify({
                "success": False,
                "error": "Cannot disable both Security v2 and Legacy v1 at the same time (at least one protocol must remain enabled).",
                "readiness": readiness,
            }), 400

        for key, val in data.items():
            config_manager.set_security_flag(key, bool(val))

        if data.get('security_v2_pair'):
            try:
                from network.network_server import network_server
                network_server.auto_upgrade_v2_gateways()
            except Exception as upgrade_err:
                logger.warning(f"Auto gateway v2 upgrade check failed: {upgrade_err}")

        return jsonify({
            "success": True,
            "flags": config_manager.get_security_flags(),
            "readiness": _get_security_v2_readiness(),
        })
    except Exception as e:
        return jsonify({"success": False, "error": str(e)}), 500


@api_bp.route('/pairing/start', methods=['POST'])
def start_pairing():
    """Start device pairing mode.
    
    Request body:
        {
            "duration": 60,  # seconds, optional, default 60
            "types": ["button", "light"]  # optional, default all
        }
    """
    try:        
        data = request.get_json() or {}
        duration = data.get('duration', 60)
        device_types = data.get('types')  # None = all types
        pin = data.get('pin')
        if pin is not None:
            pin = str(pin).strip()
            if pin == '':
                pin = None
            elif not (len(pin) == 6 and pin.isdigit()):
                return jsonify({
                    "success": False,
                    "error": "PIN must be exactly 6 digits"
                }), 400
        
        # Validate duration
        if not isinstance(duration, int) or duration < 10 or duration > 300:
            return jsonify({
                "success": False,
                "error": "Duration must be between 10 and 300 seconds"
            }), 400
        
        # Validate device types
        if device_types is not None:
            if not isinstance(device_types, list):
                return jsonify({
                    "success": False,
                    "error": "Types must be an array"
                }), 400
            
            valid_types = ['gateway', 'button', 'light', 'motion', 'door', 'd12', 'plugin']
            for t in device_types:
                if t not in valid_types:
                    return jsonify({
                        "success": False,
                        "error": f"Invalid device type: {t}. Must be one of {valid_types}"
                    }), 400
        
        # Start pairing
        pairing_manager.start_pairing(duration, device_types, pin=pin)
        
        return jsonify({
            "success": True,
            "duration": duration,
            "types": device_types if device_types else ['all'],
            "pin_active": bool(pin),
        })
    
    except Exception as e:
        return jsonify({
            "success": False,
            "error": str(e)
        }), 500


@api_bp.route('/pairing/stop', methods=['POST'])
def stop_pairing():
    """Stop device pairing mode."""
    try:        
        pairing_manager.stop_pairing()
        
        return jsonify({
            "success": True
        })
    
    except Exception as e:
        return jsonify({
            "success": False,
            "error": str(e)
        }), 500


@api_bp.route('/pairing/status', methods=['GET'])
def get_pairing_status():
    """Get current pairing mode status."""
    try:        
        status = pairing_manager.get_status()
        from services.config_manager import config_manager
        from network.security_store import security_store
        sec_flags = config_manager.get_security_flags()
        readiness = _get_security_v2_readiness()
        legacy_gateways = [
            {
                'name': f"{g['name']} ({g['role']})",
                'mac': g['mac'],
                'version_radio': g['version'],
            }
            for g in readiness.get('outdated_gateways', [])
        ]
        
        return jsonify({
            "success": True,
            **status,
            "allow_rssi_auto_pair": config_manager.get_allow_rssi_auto_pair(),
            "security_flags": sec_flags,
            "legacy_gateways": legacy_gateways,
        })
    
    except Exception as e:
        return jsonify({
            "success": False,
            "error": str(e)
        }), 500


@api_bp.route('/pairing/short-range', methods=['POST'])
def set_short_range_pairing():
    """Enable or disable secure short-range (v2 Known-PIN, > -50 dBm) auto-pairing."""
    try:
        from services.config_manager import config_manager
        data = request.get_json(silent=True) or {}
        enabled = bool(data.get('enabled', False))
        if enabled and not config_manager.get_security_flags().get('security_v2_pair', False):
            return jsonify({
                "success": False,
                "error": "Enable Security v2 in Settings before turning on Short-Range PIN Auto-Pairing."
            }), 400
        config_manager.set_allow_rssi_auto_pair(enabled)
        return jsonify({
            "success": True,
            "allow_rssi_auto_pair": enabled,
        })
    except Exception as e:
        return jsonify({
            "success": False,
            "error": str(e)
        }), 500


@api_bp.route('/pairing/devices', methods=['GET'])
def get_pairing_devices():
    """Get last 5 paired devices with plugin metadata enrichment."""
    try:        
        paired_devices = pairing_manager.get_paired_devices()
        
        # Add type names for display
        type_names = {
            1: 'Gateway',
            2: 'Button',
            3: 'Light',
            4: 'Remote',
            5: 'Motion Sensor',
            6: 'Door Sensor',
            7: 'D12 Dice'
        }
        
        for device in paired_devices:
            device_type = device.get('type')
            
            # If device_type is a string like "0:plugin_id", it's a plugin device
            if isinstance(device_type, str) and ':' in str(device_type):
                try:
                    parts = str(device_type).split(':')
                    plugin_device_type = int(parts[0])
                    plugin_id = ':'.join(parts[1:])
                    
                    # Look up manifest for this plugin
                    plugin_manifest = None
                    for raw_entry in plugin_manager.list_registered_plugins():
                        manifest_plugin_id = raw_entry.get('plugin_id') or raw_entry.get('id')
                        if manifest_plugin_id == plugin_id:
                            plugin_manifest = raw_entry
                            # Find device in manifest by plugin_device_type
                            for manifest_device in (raw_entry.get('devices') or []):
                                if int(manifest_device.get('device_type', -1)) == plugin_device_type:
                                    device['icon'] = manifest_device.get('icon', '🔌')
                                    device['type_name'] = manifest_device.get('name', 'Plugin Device')
                                    break
                            # Add plugin capabilities for this plugin
                            device['device_capabilities'] = raw_entry.get('device_capabilities', {})
                            break
                    
                    # Try to look up device ID from plugin data
                    if plugin_manifest and not device.get('id'):
                        device_id, device_name = _lookup_plugin_device_id(plugin_manifest, device.get('mac'))
                        if device_id:
                            device['id'] = device_id
                            if device_name:
                                device['name'] = device_name
                    
                except Exception as e:
                    logger.debug(f"Error enriching plugin device {device.get('mac')}: {e}")
                    device['type_name'] = 'Plugin Device'
                    device['icon'] = '🔌'
            else:
                device['type_name'] = type_names.get(device_type, 'Unknown')
                # Add icon for core devices
                icons = {1: '🌐', 2: '🔘', 3: '💡', 4: '🎮', 5: '🏃', 6: '🚪'}
                device['icon'] = icons.get(device_type, '📱')
        
        return jsonify({
            "success": True,
            "devices": paired_devices
        })
    
    except Exception as e:
        return jsonify({
            "success": False,
            "error": str(e),
            "devices": []
        }), 500


def _lookup_plugin_device_id(plugin_manifest: dict, device_mac: str) -> tuple[str | None, str | None]:
    """Look up a device ID from a plugin's stored data.
    
    Args:
        plugin_manifest: Plugin manifest entry from plugins.json
        device_mac: MAC address of device to look up
        
    Returns:
        Tuple of (device_id, device_name) if found, (None, None) otherwise
    """
    try:
        # Try to find loaded plugin instance
        loaded_plugins = plugin_manager._loaded_plugins
        plugin_uuid = plugin_manifest.get('plugin_id') or plugin_manifest.get('id')
        
        for runtime in loaded_plugins:
            if hasattr(runtime.definition, 'plugin_id') and str(runtime.definition.plugin_id) == plugin_uuid:
                # Found the plugin instance
                plugin_instance = runtime.instance
                # Call plugin's method to find device by MAC
                if hasattr(plugin_instance, '_find_sensor_by_id'):
                    # For temperature plugin - try looking up by MAC address
                    sensor = plugin_instance._find_sensor_by_id(device_mac)
                    name = sensor.get('name', '') if sensor else ''
                    if sensor:
                        return sensor.get('id'), name
                
                break
    except Exception as e:
        logger.debug(f"Error looking up plugin device ID for {device_mac}: {e}")
    
    return None, None


@api_bp.route('/pairing/devices/<mac_address>', methods=['DELETE'])
def delete_paired_device(mac_address: str):
    """Remove a device from paired devices history."""
    try:        
        success = pairing_manager.remove_paired_device(mac_address)
        
        return jsonify({
            "success": success,
            "message": "Device removed from history" if success else "Device not found"
        })
    
    except Exception as e:
        return jsonify({
            "success": False,
            "error": str(e)
        }), 500
