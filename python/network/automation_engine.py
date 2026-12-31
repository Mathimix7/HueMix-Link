"""
Automation engine for button events and lightstrip synchronization.

Handles button→Hue scene mapping, brightness control, and Hue→lightstrip color sync.
"""
import logging
import threading
import time
from typing import Dict, List, Tuple, Optional
from constants import (
    ACT_CLICK,
    ACT_HOLDING,
    ACT_RELEASE,
    ACT_MOTION_DETECTED,
    ACT_DOOR_OPENED,
    ACT_DOOR_CLOSED,
    ACT_D12_FACE_UP,
    ACT_SYNC,
    TIMEOUT_SCENE_CYCLE,
    FILE_LIGHTSTRIPS,
    FILE_MOTION_SENSORS,
    FILE_DOOR_SENSORS,
    FILE_D12_DEVICES,
    REMOTE_ACTION_NORMAL,
    REMOTE_ACTION_TOGGLE,
    REMOTE_ACTION_BRIGHTNESS_UP,
    REMOTE_ACTION_BRIGHTNESS_DOWN,
    REMOTE_ACTION_SCENE_CYCLE,
    REMOTE_ACTION_ALL_OFF,
)
from controllers.hue_controller import Hue
from controllers.color_controller import color_controller
from services.hue_state_manager import hue_state_manager
from services.data_manager import data_manager
from services.event_inspector import event_inspector
from services.time_slot_utils import find_active_time_slot
from .device_manager import device_manager
from .network_server import NetworkServer
from datetime import datetime

logger = logging.getLogger(__name__)


class AutomationEngine:
    """Automation engine for button and lightstrip control."""
    
    def __init__(self, hue_controller: Hue):
        """Initialize automation engine.
        
        Args:
            hue_controller: Hue controller instance
        """
        self.hue = hue_controller
        self.network_server = None  # Set via set_network_server()
        
        # Button state tracking: mac -> {scene_index, last_press, brightness_direction}
        self._button_states: Dict[str, Dict] = {}
        self._button_lock = threading.RLock()
        
        # Motion sensor state tracking: mac -> {after_timer, room_id, expected_scene_id,
        # last_expected_scene_id, last_expected_clear_time, last_motion_activity_time}
        self._motion_states: Dict[str, Dict] = {}
        self._motion_lock = threading.RLock()
        self._motion_expected_cooldown_seconds = 4.0
        self._motion_room_change_grace_seconds = 3.0
        self._manual_brightness_cancel_threshold = 4.0
        # Sources that represent explicit non-motion manual/internal control changes.
        # Motion-origin scene changes are evaluated separately and should not auto-cancel.
        self._internal_timer_cancel_sources = {'button', 'web', 'remote', 'door'}

        # Previous room snapshot for classifying room change events.
        self._room_change_snapshots: Dict[str, Dict] = {}

        # Door sensor state tracking: mac -> {close_timer, close_timer_id}
        self._door_states: Dict[str, Dict] = {}
        self._door_lock = threading.RLock()
        
        # Group manual turn-off tracking: group_id -> timestamp (to prevent motion triggers after manual off)
        self._group_manual_off_times: Dict[str, float] = {}
        
        # Scene cycling timeout
        self.scene_timeout = TIMEOUT_SCENE_CYCLE
        
        # Lightstrip sync debounce: room_id -> {'scene': Timer, 'room': Timer}
        self._lightstrip_timers: Dict[str, Dict[str, threading.Timer]] = {}
        self._timer_lock = threading.RLock()
        
        # Preview mode tracking: set of lightstrip MAC addresses currently in preview mode
        self._preview_mode_lightstrips: set = set()
        self._preview_lock = threading.RLock()

        # Short-lived optimistic brightness target cache for rapid clicks/holds:
        # group_id -> (target_brightness, recorded_monotonic)
        self._brightness_targets: Dict[str, Tuple[float, float]] = {}
        self._brightness_lock = threading.Lock()
        self._brightness_cache_ttl = 1.5
        
        # Running state
        self.running = False
        
        logger.info("AutomationEngine initialized")
    
    def set_network_server(self, network_server: NetworkServer):
        """Set network server for sending lightstrip commands.
        
        Args:
            network_server: NetworkServer instance
        """
        self.network_server = network_server
    
    @staticmethod
    def _get_target(config: Dict) -> Tuple[str, str]:
        """Extract (target_id, target_type) from a device config.

        Supports the generic target format (target_id/target_type) with a legacy
        fallback to room_id/room_name (treated as a room target).

        Args:
            config: Device configuration dict

        Returns:
            Tuple of (target_id, target_type). target_type is 'room' or 'zone'.
        """
        target_id = config.get('target_id') or config.get('room_id')
        target_type = config.get('target_type', 'room')
        if target_type not in ('room', 'zone'):
            target_type = 'room'
        return target_id, target_type
    
    @staticmethod
    def _get_group_state(group_id: str, group_type: str) -> Optional[Dict]:
        """Get cached state for a room or zone."""
        if group_type == 'zone':
            return hue_state_manager.get_zone_state(group_id)
        return hue_state_manager.get_room_state(group_id)
    
    @staticmethod
    def _set_group_scene(group_id: str, group_type: str, scene_id: Optional[str],
                         old_scene_id: Optional[str] = None, source: str = 'button'):
        """Set the active scene on a room or zone."""
        if group_type == 'zone':
            hue_state_manager.set_zone_scene(group_id, scene_id, old_scene_id, source=source)
        else:
            hue_state_manager.set_room_scene(group_id, scene_id, old_scene_id, source=source)
    
    def start(self):
        """Start the automation engine."""
        if self.running:
            logger.warning("AutomationEngine already running")
            return
        
        self.running = True
        
        # Subscribe to Hue state changes
        hue_state_manager.subscribe_scene_changes(self._on_hue_scene_changed)
        hue_state_manager.subscribe_room_changes(self._on_hue_room_changed)
        hue_state_manager.subscribe_zone_changes(self._on_hue_zone_changed)
        
        logger.info("AutomationEngine started")
    
    def stop(self):
        """Stop the automation engine."""
        self.running = False
        
        # Unsubscribe from state changes
        hue_state_manager.unsubscribe_scene_changes(self._on_hue_scene_changed)
        hue_state_manager.unsubscribe_room_changes(self._on_hue_room_changed)
        hue_state_manager.unsubscribe_zone_changes(self._on_hue_zone_changed)

        # Cancel pending delayed door close actions
        with self._door_lock:
            for state in self._door_states.values():
                timer = state.get('close_timer')
                if timer and timer.is_alive():
                    timer.cancel()
            self._door_states.clear()
        
        logger.info("AutomationEngine stopped")
    
    # ===== Button Event Handling =====
    
    def handle_button_event(self, button_mac: str, action: int, rssi: int, button_index: Optional[int] = None):
        """Handle button event.
        
        Args:
            button_mac: Button/Remote MAC address
            action: ACT_CLICK/ACT_HOLDING/ACT_RELEASE
            rssi: Signal strength
            button_index: For remote buttons, index of which button was pressed (0-3)
        """
        # Get button/remote configuration
        button = device_manager.get_button_by_mac(button_mac)
        if not button:
            logger.warning(f"Unknown button: {button_mac}")
            event_inspector.emit(
                'automation',
                'button_skipped',
                f"Ignored button {button_mac}: unknown device",
                outcome='skipped',
                device_mac=button_mac,
                device_type='button',
                reason='Device not found in buttons config',
            )
            return
        
        btn_name = button.get('name', button_mac)
        if not button.get('configured', False):
            logger.info(f"Button {button_mac} not configured yet")
            event_inspector.emit(
                'automation',
                'button_skipped',
                f"Ignored {btn_name}: not configured",
                outcome='skipped',
                device_name=btn_name,
                device_mac=button_mac,
                device_type='remote' if (button_index is not None and button_index >= 0) else 'button',
                reason='Button has not been configured yet',
            )
            return
        
        config = button.get('config', {})
        
        # Handle remote button events (detected by presence of button_index)
        if button_index is not None and button_index >= 0:
            self._handle_remote_button_event(button_mac, button, button_index, action)
            return
        
        target_id, target_type = self._get_target(config)
        
        if not target_id:
            logger.warning(f"Button {button_mac} has no room or zone configured")
            event_inspector.emit(
                'automation',
                'button_skipped',
                f"Ignored {btn_name}: no room or zone assigned",
                outcome='skipped',
                device_name=btn_name,
                device_mac=button_mac,
                device_type='button',
                reason='No room or zone configured',
            )
            return
        
        # Handle by action type
        if action == ACT_CLICK:
            self._handle_button_click(button_mac, button, target_id, target_type)
        
        elif action == ACT_HOLDING:
            self._handle_button_hold(button_mac, button, target_id, target_type)
        
        elif action == ACT_RELEASE:
            self._handle_button_release(button_mac, button, target_id, target_type)
    
    def _handle_remote_button_event(self, remote_mac: str, remote: Dict, button_index: int, action: int):
        """Handle remote button press.
        
        Args:
            remote_mac: Remote MAC address
            remote: Remote configuration
            button_index: Index of pressed button (0-3)
            action: ACT_CLICK or ACT_HOLDING
        """
        config = remote.get('config', {})
        buttons_config = config.get('buttons', [])
        
        # Find config for this button
        button_config = None
        for btn in buttons_config:
            if btn.get('index') == button_index:
                button_config = btn
                break
        
        if not button_config:
            logger.warning(f"Remote {remote_mac} button {button_index} has no configuration")
            return
        
        action_type = button_config.get('action_type', None)
        target_id, target_type = self._get_target(button_config)
        
        action_str = {ACT_CLICK: "CLICK", ACT_HOLDING: "HOLDING", ACT_RELEASE: "RELEASE", ACT_SYNC: "SYNC"}.get(action, f"UNKNOWN({action})")
        logger.info(f"Remote {remote_mac} button {button_index}: {action_str} -> {action_type} action in {target_type} {target_id}")
        
        if not target_id and action_type != REMOTE_ACTION_ALL_OFF:
            logger.warning(f"Remote {remote_mac} button {button_index} has no room or zone configured")
            return
        
        # Handle different action types
        if action_type == REMOTE_ACTION_NORMAL:
            # CLICK = scene cycle, HOLDING = brightness adjust, RELEASE = toggle direction
            if action == ACT_CLICK:
                self._handle_remote_normal_action_click(remote_mac, button_config, target_id, target_type)
            elif action == ACT_HOLDING:
                self._handle_remote_normal_action_holding(remote_mac, button_config, target_id, target_type)
            elif action == ACT_RELEASE:
                self._handle_remote_normal_action_release(remote_mac, button_config)

        elif action_type == REMOTE_ACTION_SCENE_CYCLE:
            # Click cycles scenes but never turns the room off on timeout
            if action == ACT_CLICK:
                self._handle_remote_scene_cycle_click(remote_mac, button_config, target_id, target_type)
            elif action == ACT_HOLDING:
                # Preserve brightness hold behavior
                self._handle_remote_normal_action_holding(remote_mac, button_config, target_id, target_type)
            elif action == ACT_RELEASE:
                self._handle_remote_normal_action_release(remote_mac, button_config)
        
        elif action_type == REMOTE_ACTION_TOGGLE:
            # Only respond to CLICK, ignore HOLDING
            if action == ACT_CLICK:
                self._handle_remote_toggle_action(target_id, target_type)
        
        elif action_type == REMOTE_ACTION_BRIGHTNESS_UP:
            # Both CLICK and HOLDING do the same - increase brightness
            if action in (ACT_CLICK, ACT_HOLDING):
                try:
                    self._adjust_group_brightness(target_id, target_type, 1)
                except Exception as e:
                    logger.error(f"Failed to increase brightness: {e}")
        
        elif action_type == REMOTE_ACTION_BRIGHTNESS_DOWN:
            # Both CLICK and HOLDING do the same - decrease brightness
            if action in (ACT_CLICK, ACT_HOLDING):
                try:
                    self._adjust_group_brightness(target_id, target_type, -1)
                except Exception as e:
                    logger.error(f"Failed to decrease brightness: {e}")

        elif action_type == REMOTE_ACTION_ALL_OFF:
            # Turn off all rooms and zones
            if action == ACT_CLICK:
                self._handle_remote_all_off_action()
    
    def _handle_remote_normal_action_click(self, remote_mac: str, button_config: Dict, target_id: str, target_type: str = 'room'):
        """Handle normal remote button CLICK action (scene cycling).
        
        Args:
            remote_mac: Remote MAC address
            button_config: Button configuration
            target_id: Room/zone ID to control
            target_type: 'room' or 'zone'
        """
        scenes = button_config.get('scenes', [])
        
        if not scenes:
            logger.warning(f"Remote {remote_mac} button has no scenes configured")
            return
        
        # Use remote_mac + button_index as state key
        button_index = button_config.get('index', 0)
        state_key = f"{remote_mac}_{button_index}"
        
        now = time.time()
        
        with self._button_lock:
            if state_key not in self._button_states:
                self._button_states[state_key] = {
                    'scene_index': 0,
                    'last_press': 0,
                    'brightness_direction': -1
                }
            
            state = self._button_states[state_key]
            
            # Check if timeout expired
            time_since_last = now - state['last_press']
            
            if time_since_last > self.scene_timeout:
                # Timeout expired - turn off room
                room_is_on = self._is_group_currently_on(target_id, target_type)
                
                if room_is_on:
                    if self._try_cancel_motion_timer_on_button_press(target_id, target_type, source='remote'):
                        state['scene_index'] = 0
                        state['last_press'] = 0
                        return
                    logger.info(f"Remote {remote_mac}: Timeout expired, turning off {target_type} {target_id}")
                    self._turn_off_group(target_id, target_type)
                    state['scene_index'] = 0
                    state['last_press'] = now
                    return
                else:
                    logger.debug(f"Remote {remote_mac}: Timeout expired, reset to scene 0")
                    state['scene_index'] = 0
            
            # Get current scene
            scene_id = scenes[state['scene_index']]
            
            # Advance to next scene
            state['scene_index'] = (state['scene_index'] + 1) % len(scenes)
            state['last_press'] = now
            
            logger.info(f"Remote {remote_mac} button {button_index}: Activating scene {scene_id}")
        
        # Activate scene
        try:
            self._activate_scene(target_id, scene_id, target_type=target_type)
        except Exception as e:
            logger.error(f"Failed to activate scene {scene_id}: {e}")

    def _handle_remote_scene_cycle_click(self, remote_mac: str, button_config: Dict, target_id: str, target_type: str = 'room'):
        """Handle scene-cycle-only remote CLICK action (cycle scenes but never turn off).

        Args:
            remote_mac: Remote MAC address
            button_config: Button configuration
            target_id: Room/zone ID to control
            target_type: 'room' or 'zone'
        """
        scenes = button_config.get('scenes', [])

        if not scenes:
            logger.warning(f"Remote {remote_mac} button has no scenes configured")
            return

        button_index = button_config.get('index', 0)
        state_key = f"{remote_mac}_{button_index}"

        now = time.time()

        with self._button_lock:
            if state_key not in self._button_states:
                self._button_states[state_key] = {
                    'scene_index': 0,
                    'last_press': 0,
                    'brightness_direction': -1
                }

            state = self._button_states[state_key]

            # If timeout expired, simply reset to first scene (do NOT turn off room)
            time_since_last = now - state['last_press']
            if time_since_last > self.scene_timeout:
                logger.debug(f"Remote {remote_mac}: Timeout expired, reset to scene 0 (no off)")
                state['scene_index'] = 0

            # Get current scene
            scene_id = scenes[state['scene_index']]

            # Advance to next scene
            state['scene_index'] = (state['scene_index'] + 1) % len(scenes)
            state['last_press'] = now
            logger.info(f"Remote {remote_mac} button {button_index}: Activating scene {scene_id} (scene-cycle only)")

        try:
            self._activate_scene(target_id, scene_id, target_type=target_type)
        except Exception as e:
            logger.error(f"Failed to activate scene {scene_id}: {e}")
    
    def _handle_remote_normal_action_holding(self, remote_mac: str, button_config: Dict, target_id: str, target_type: str = 'room'):
        """Handle normal remote button HOLDING action (brightness adjustment).
        
        Args:
            remote_mac: Remote MAC address
            button_config: Button configuration
            target_id: Room/zone ID to control
            target_type: 'room' or 'zone'
        """
        # Use remote_mac + button_index as state key
        button_index = button_config.get('index', 0)
        state_key = f"{remote_mac}_{button_index}"
        
        with self._button_lock:
            if state_key not in self._button_states:
                self._button_states[state_key] = {
                    'scene_index': 0,
                    'last_press': 0,
                    'brightness_direction': -1
                }
            
            state = self._button_states[state_key]
            logger.info(f"Remote {remote_mac} button {button_index}: Brightness {'UP' if state['brightness_direction'] > 0 else 'DOWN'}")
        
        # Adjust brightness
        try:
            self._adjust_group_brightness(target_id, target_type, state['brightness_direction'])
        except Exception as e:
            logger.error(f"Failed to adjust brightness: {e}")
    
    def _handle_remote_normal_action_release(self, remote_mac: str, button_config: Dict):
        """Handle normal remote button RELEASE action (toggle brightness direction).
        
        Args:
            remote_mac: Remote MAC address
            button_config: Button configuration
        """
        # Use remote_mac + button_index as state key
        button_index = button_config.get('index', 0)
        state_key = f"{remote_mac}_{button_index}"
        
        with self._button_lock:
            if state_key not in self._button_states:
                self._button_states[state_key] = {
                    'scene_index': 0,
                    'last_press': 0,
                    'brightness_direction': -1
                }
            
            state = self._button_states[state_key]
            state['brightness_direction'] *= -1
            
            direction_str = 'UP' if state['brightness_direction'] > 0 else 'DOWN'
            logger.info(f"Remote {remote_mac} button {button_index}: Brightness direction toggled to {direction_str}")
    
    def _handle_remote_toggle_action(self, target_id: str, target_type: str = 'room'):
        """Handle toggle action - turn room/zone on/off.
        
        Args:
            target_id: Room/zone ID to toggle
            target_type: 'room' or 'zone'
        """
        try:
            room_is_on = self._is_group_currently_on(target_id, target_type)
            
            if room_is_on:
                if self._try_cancel_motion_timer_on_button_press(target_id, target_type, source='remote'):
                    return
                logger.info(f"Remote toggle: Turning off {target_type} {target_id}")
                self._turn_off_group(target_id, target_type, source='remote')
            else:
                logger.info(f"Remote toggle: Turning on {target_type} {target_id}")
                self._turn_on_group(target_id, target_type, source='remote')
        except Exception as e:
            logger.error(f"Failed to toggle {target_type}: {e}")

    def _handle_remote_all_off_action(self):
        """Handle all-off action - turn off all rooms."""
        try:
            rooms = self.hue.get_rooms()

            for room in rooms:
                room_id = room.get('id')
                if room_id:
                    try:
                        self._turn_off_group(room_id, 'room', source='remote')
                    except Exception as e:
                        logger.error(f"Failed to turn off room {room_id}: {e}")

            logger.info(f"Remote all-off: Turned off {len(rooms)} rooms")
        except Exception as e:
            logger.error(f"Failed to execute all-off action: {e}")
    
    def _handle_button_click(self, button_mac: str, button: Dict, target_id: str, target_type: str = 'room'):
        """Handle button click - cycle scenes or turn off.
        
        Args:
            button_mac: Button MAC address
            button: Button configuration
            target_id: Room/zone ID to control
            target_type: 'room' or 'zone'
        """
        config = button.get('config', {})
        scenes = config.get('scenes', [])
        
        if not scenes:
            logger.warning(f"Button {button_mac} has no scenes configured")
            return
        
        # Check timeout and get next scene
        now = time.time()
        
        with self._button_lock:
            if button_mac not in self._button_states:
                self._button_states[button_mac] = {
                    'scene_index': 0,
                    'last_press': 0,
                    'brightness_direction': -1  # 1 = up, -1 = down
                }
            
            state = self._button_states[button_mac]
            
            # Check if timeout expired
            time_since_last = now - state['last_press']
            
            if time_since_last > self.scene_timeout:
                # Timeout expired - check if room is on using state manager
                room_is_on = self._is_group_currently_on(target_id, target_type)
                
                if room_is_on:
                    if self._try_cancel_motion_timer_on_button_press(target_id, target_type, source='button'):
                        state['scene_index'] = 0
                        state['last_press'] = 0
                        state['brightness_direction'] = -1
                        return
                    # Turn off room
                    logger.info(f"Button {button_mac}: Timeout expired, turning off {target_type} {target_id}")
                    self._turn_off_group(target_id, target_type)
                    state['scene_index'] = 0
                    state['last_press'] = now
                    state['brightness_direction'] = -1
                    return
                else:
                    # Room is off, start from first scene
                    logger.debug(f"Button {button_mac}: Timeout expired, reset to scene 0")
                    state['scene_index'] = 0

            
            # Get current scene
            scene_id = scenes[state['scene_index']]
            
            # Advance to next scene
            state['scene_index'] = (state['scene_index'] + 1) % len(scenes)
            state['last_press'] = now
            state['brightness_direction'] = -1
            
            logger.info(f"Button {button_mac}: Activating scene {scene_id} in {target_type} {target_id}")
        
        # Activate scene
        try:
            self._activate_scene(target_id, scene_id, target_type=target_type)
        except Exception as e:
            logger.error(f"Failed to activate scene {scene_id}: {e}")
    
    def _handle_button_hold(self, button_mac: str, button: Dict, target_id: str, target_type: str = 'room'):
        """Handle button hold - adjust brightness.
        
        Args:
            button_mac: Button MAC address
            button: Button configuration
            target_id: Room/zone ID to control
            target_type: 'room' or 'zone'
        """
        with self._button_lock:
            if button_mac not in self._button_states:
                self._button_states[button_mac] = {
                    'scene_index': 0,
                    'last_press': 0,
                    'brightness_direction': -1
                }
            
            state = self._button_states[button_mac]
            direction = state['brightness_direction']
        
        logger.info(f"Button {button_mac}: Adjusting brightness {'up' if direction > 0 else 'down'} in {target_type} {target_id}")
        
        try:
            self._adjust_group_brightness(target_id, target_type, direction)
        except Exception as e:
            logger.error(f"Failed to adjust brightness: {e}")
    
    def _handle_button_release(self, button_mac: str, button: Dict, target_id: str, target_type: str = 'room'):
        """Handle button release - toggle brightness direction.
        
        Args:
            button_mac: Button MAC address
            button: Button configuration
            target_id: Room/zone ID to control
            target_type: 'room' or 'zone'
        """
        with self._button_lock:
            if button_mac not in self._button_states:
                self._button_states[button_mac] = {
                    'scene_index': 0,
                    'last_press': 0,
                    'brightness_direction': -1
                }
            
            state = self._button_states[button_mac]
            state['brightness_direction'] *= -1
            
            direction_str = 'up' if state['brightness_direction'] > 0 else 'down'
            logger.info(f"Button {button_mac}: Brightness direction toggled to {direction_str}")
    
    # ===== Hue Control =====
    
    def _activate_scene(self, group_id: str, scene_id: str, source: str = 'button', target_type: str = 'room'):
        """Activate a scene in a room or zone.
        
        Args:
            group_id: Room/zone ID
            scene_id: Scene ID to activate
            source: Source of activation ('button', 'motion', 'web', etc.)
            target_type: 'room' or 'zone'
        """
        # Non-motion HuemixLink scene changes should immediately cancel motion timers.
        if source != 'motion':
            self._cancel_motion_timers_for_group(group_id)

        # Activate scene via API
        self._invalidate_brightness_target(group_id)
        group_state_before = self._get_group_state(group_id, target_type)
        was_off = bool(group_state_before and group_state_before.get('is_on') is False)
        payload = {
            'recall': {'action': 'active'}
        }
        self._remember_group_trace(
            group_id,
            target_type,
            expected_scene_id=scene_id,
            expected_is_on=True if was_off else None,
        )
        group_name = self._resolve_group_name(group_id, target_type)
        scene_name = self._resolve_scene_name(scene_id)
        t0 = time.monotonic()
        try:
            self.hue.set_scene(scene_id, payload)
        except Exception as e:
            latency_ms = round((time.monotonic() - t0) * 1000.0, 1)
            event_inspector.emit(
                'hue',
                'scene_activate_error',
                f"Failed to activate scene '{scene_name}' in {group_name}",
                outcome='error',
                target_name=group_name,
                target_id=group_id,
                target_type=target_type,
                metrics={'latency_ms': latency_ms},
                reason=str(e),
                details={'scene_id': scene_id, 'scene_name': scene_name, 'source': source},
            )
            raise
        latency_ms = round((time.monotonic() - t0) * 1000.0, 1)
        event_inspector.emit(
            'hue',
            'scene_activated',
            f"Activated scene '{scene_name}' in {group_name} ({latency_ms} ms)",
            outcome='executed',
            target_name=group_name,
            target_id=group_id,
            target_type=target_type,
            metrics={'latency_ms': latency_ms},
            details={'scene_id': scene_id, 'scene_name': scene_name, 'source': source},
        )
        

        group_state = self._get_group_state(group_id, target_type)
        old_scene_id = group_state.get('current_scene_id') if group_state else None
        self._set_group_scene(group_id, target_type, scene_id, old_scene_id, source=source)
        
        logger.info(f"Activated scene {scene_id} in {target_type} {group_id}")

    def _resolve_grouped_light_id(self, group_id: str, target_type: str = 'room') -> Optional[str]:
        """Resolve grouped_light ID for a room/zone, hydrating state manager on cache miss."""
        group_state = self._get_group_state(group_id, target_type)
        if group_state:
            grouped_light_id = group_state.get('grouped_light_id')
            if grouped_light_id:
                return grouped_light_id

        try:
            group = self.hue.get_group(group_id, target_type)
        except Exception as e:
            logger.error(f"Failed to fetch {target_type} {group_id} while resolving grouped_light: {e}")
            return None

        group_name = group.get('metadata', {}).get('name')
        grouped_light_id = None
        for service in group.get('services', []):
            if service.get('rtype') == 'grouped_light':
                grouped_light_id = service.get('rid')
                break

        if not grouped_light_id:
            logger.error(f"No grouped_light found for {target_type} {group_id}")
            return None

        if target_type == 'zone':
            hue_state_manager.update_zone(
                zone_id=group_id,
                name=group_name,
                grouped_light_id=grouped_light_id,
            )
        else:
            hue_state_manager.update_room(
                room_id=group_id,
                name=group_name,
                grouped_light_id=grouped_light_id,
            )
        return grouped_light_id

    def _is_group_currently_on(self, group_id: str, target_type: str = 'room') -> bool:
        """Get room/zone on/off state, falling back to live bridge query when cache is incomplete."""
        group_state = self._get_group_state(group_id, target_type)
        has_mapping = bool(group_state and group_state.get('grouped_light_id'))

        if has_mapping and group_state.get('is_on') is not None:
            return bool(group_state.get('is_on'))

        try:
            is_on = self.hue.is_group_on(group_id, target_type)
            if target_type == 'zone':
                hue_state_manager.update_zone(zone_id=group_id, is_on=is_on)
            else:
                hue_state_manager.update_room(room_id=group_id, is_on=is_on)
            return bool(is_on)
        except Exception as e:
            logger.warning(f"Failed to query live {target_type} state for {group_id}: {e}")
            return bool(group_state.get('is_on', False)) if group_state else False
    
    def _turn_off_group(self, group_id: str, target_type: str = 'room', source: str = 'button'):
        """Turn off all lights in a room or zone.
        
        Args:
            group_id: Room/zone ID
            target_type: 'room' or 'zone'
            source: Source of turn-off action ('button', 'motion', 'door', etc.)
        """
        # Non-motion HuemixLink changes should immediately cancel motion timers.
        if source != 'motion':
            self._cancel_motion_timers_for_group(group_id)

        # Turn off group via grouped_light
        group_state = self._get_group_state(group_id, target_type)
        grouped_light_id = self._resolve_grouped_light_id(group_id, target_type)
        if not grouped_light_id:
            logger.error(f"Cannot turn off {target_type} {group_id}: grouped_light could not be resolved")
            return

        self._invalidate_brightness_target(group_id)
        payload = {'on': {'on': False}}
        self._remember_group_trace(group_id, target_type, expected_is_on=False)
        group_name = self._resolve_group_name(group_id, target_type)
        t0 = time.monotonic()
        try:
            self.hue._put_resource('grouped_light', grouped_light_id, payload)
        except Exception as e:
            latency_ms = round((time.monotonic() - t0) * 1000.0, 1)
            event_inspector.emit(
                'hue',
                'group_off_error',
                f"Failed to turn off {group_name}",
                outcome='error',
                target_name=group_name,
                target_id=group_id,
                target_type=target_type,
                metrics={'latency_ms': latency_ms},
                reason=str(e),
                details={'grouped_light_id': grouped_light_id, 'source': source},
            )
            raise
        latency_ms = round((time.monotonic() - t0) * 1000.0, 1)
        event_inspector.emit(
            'hue',
            'group_turned_off',
            f"Turned off {group_name} ({latency_ms} ms)",
            outcome='executed',
            target_name=group_name,
            target_id=group_id,
            target_type=target_type,
            metrics={'latency_ms': latency_ms},
            details={'grouped_light_id': grouped_light_id, 'source': source},
        )

        # Update state manager
        old_scene_id = group_state.get('current_scene_id') if group_state else None
        self._set_group_scene(group_id, target_type, None, old_scene_id, source=source)
        
        logger.info(f"Turned off {target_type} {group_id}")
    
    def _turn_on_group(self, group_id: str, target_type: str = 'room', source: str = 'button'):
        """Turn on all lights in a room or zone.
        
        Args:
            group_id: Room/zone ID
            target_type: 'room' or 'zone'
            source: Source of turn-on action ('button', 'remote', etc.)
        """
        # Non-motion HuemixLink changes should immediately cancel motion timers.
        if source != 'motion':
            self._cancel_motion_timers_for_group(group_id)

        # Turn on group via grouped_light
        grouped_light_id = self._resolve_grouped_light_id(group_id, target_type)
        if not grouped_light_id:
            logger.error(f"Cannot turn on {target_type} {group_id}: grouped_light could not be resolved")
            return

        self._invalidate_brightness_target(group_id)
        payload = {'on': {'on': True}}
        self._remember_group_trace(group_id, target_type, expected_is_on=True)
        group_name = self._resolve_group_name(group_id, target_type)
        t0 = time.monotonic()
        try:
            self.hue._put_resource('grouped_light', grouped_light_id, payload)
        except Exception as e:
            latency_ms = round((time.monotonic() - t0) * 1000.0, 1)
            event_inspector.emit(
                'hue',
                'group_on_error',
                f"Failed to turn on {group_name}",
                outcome='error',
                target_name=group_name,
                target_id=group_id,
                target_type=target_type,
                metrics={'latency_ms': latency_ms},
                reason=str(e),
                details={'grouped_light_id': grouped_light_id, 'source': source},
            )
            raise
        latency_ms = round((time.monotonic() - t0) * 1000.0, 1)
        event_inspector.emit(
            'hue',
            'group_turned_on',
            f"Turned on {group_name} ({latency_ms} ms)",
            outcome='executed',
            target_name=group_name,
            target_id=group_id,
            target_type=target_type,
            metrics={'latency_ms': latency_ms},
            details={'grouped_light_id': grouped_light_id, 'source': source},
        )
        
        logger.info(f"Turned on {target_type} {group_id}")
    
    def _remember_group_trace(
        self,
        group_id: str,
        target_type: str = 'room',
        *,
        expected_scene_id: Optional[str] = None,
        expected_is_on: Optional[bool] = None,
        expected_brightness: Optional[float] = None,
    ):
        """Remember active trace for this group and any overlapping rooms/zones."""
        event_inspector.remember_group_trace(
            group_id,
            expected_scene_id=expected_scene_id,
            expected_is_on=expected_is_on,
            expected_brightness=expected_brightness,
        )
        for related_id in hue_state_manager.get_overlapping_group_ids(group_id, target_type):
            event_inspector.remember_group_trace(
                related_id,
                expected_is_on=expected_is_on,
            )

    def _get_cached_brightness_target(self, group_id: str, target_type: str) -> Optional[float]:
        """Return recent optimistic target brightness if valid and group is not known to be off."""
        group_state = self._get_group_state(group_id, target_type)
        if group_state and group_state.get('is_on') is False:
            self._invalidate_brightness_target(group_id)
            return None
        now = time.monotonic()
        with self._brightness_lock:
            entry = self._brightness_targets.get(group_id)
            if not entry:
                return None
            target_brightness, recorded = entry
            if (now - recorded) > self._brightness_cache_ttl:
                self._brightness_targets.pop(group_id, None)
                return None
            return target_brightness

    def _set_brightness_target(self, group_id: str, brightness: float):
        with self._brightness_lock:
            self._brightness_targets[group_id] = (float(brightness), time.monotonic())

    def _invalidate_brightness_target(self, group_id: str):
        with self._brightness_lock:
            self._brightness_targets.pop(group_id, None)

    def _adjust_group_brightness(self, group_id: str, target_type: str, direction: int):
        """Adjust room/zone brightness.
        
        Args:
            group_id: Room/zone ID
            target_type: 'room' or 'zone'
            direction: 1 for increase, -1 for decrease
        """
        group_name = self._resolve_group_name(group_id, target_type)
        direction_str = 'up' if direction > 0 else 'down'

        grouped_light_id = self._resolve_grouped_light_id(group_id, target_type)
        if not grouped_light_id:
            err_msg = f"No grouped_light found for {target_type} {group_id}"
            event_inspector.emit(
                'hue',
                'brightness_error',
                f"Failed to adjust brightness {direction_str} in {group_name}",
                outcome='error',
                target_name=group_name,
                target_id=group_id,
                target_type=target_type,
                reason=err_msg,
                details={'direction': direction_str},
            )
            raise ValueError(err_msg)

        # Use short-lived optimistic target during rapid clicks/holds to avoid reading
        # stale mid-transition brightness from the bridge; otherwise query live state.
        cached_brightness = self._get_cached_brightness_target(group_id, target_type)
        if cached_brightness is not None:
            current_brightness = cached_brightness
        else:
            try:
                grouped_light = self.hue.get_grouped_light(grouped_light_id)
            except Exception as e:
                event_inspector.emit(
                    'hue',
                    'brightness_error',
                    f"Failed to read brightness state for {group_name}",
                    outcome='error',
                    target_name=group_name,
                    target_id=group_id,
                    target_type=target_type,
                    reason=str(e),
                    details={'direction': direction_str, 'grouped_light_id': grouped_light_id},
                )
                raise

            is_on = grouped_light.get('on', {}).get('on')
            if is_on is False:
                logger.info(f"Skipping brightness {direction_str} in {target_type} {group_id} ({group_name}): lights are off")
                event_inspector.emit(
                    'hue',
                    'brightness_skipped',
                    f"Skipped brightness {direction_str} in {group_name}: lights are off",
                    outcome='skipped',
                    target_name=group_name,
                    target_id=group_id,
                    target_type=target_type,
                    reason='Lights are currently off',
                    details={'direction': direction_str, 'grouped_light_id': grouped_light_id},
                )
                return

            current_brightness = grouped_light.get('dimming', {}).get('brightness', 50.0)

        # Calculate new brightness (adjust by 10%)
        adjustment = 10.0 * direction
        new_brightness = max(1.0, min(100.0, current_brightness + adjustment))

        if abs(new_brightness - current_brightness) < 0.05:
            limit_label = 'maximum' if direction > 0 else 'minimum'
            logger.debug(
                f"Skipping brightness {direction_str} in {target_type} {group_id} ({group_name}): "
                f"already at {limit_label} ({current_brightness:.1f}%)"
            )
            event_inspector.emit(
                'hue',
                'brightness_skipped',
                f"Skipped brightness {direction_str} in {group_name}: already at {limit_label} ({current_brightness:.0f}%)",
                outcome='skipped',
                target_name=group_name,
                target_id=group_id,
                target_type=target_type,
                reason=f"Already at {limit_label} brightness ({current_brightness:.0f}%)",
                metrics={'brightness_pct': round(current_brightness, 1)},
                details={
                    'direction': direction_str,
                    'current_brightness': round(current_brightness, 1),
                    'grouped_light_id': grouped_light_id,
                },
            )
            return

        # Local brightness changes from buttons/remotes are explicit manual intent.
        # Cancel pending motion timers immediately rather than waiting for SSE updates.
        self._cancel_motion_timers_for_group(group_id)
        self._remember_group_trace(group_id, target_type, expected_brightness=new_brightness)

        # Set new brightness
        payload = {
            'dimming': {'brightness': new_brightness}
        }
        t0 = time.monotonic()
        try:
            self.hue._put_resource('grouped_light', grouped_light_id, payload)
        except Exception as e:
            self._invalidate_brightness_target(group_id)
            latency_ms = round((time.monotonic() - t0) * 1000.0, 1)
            event_inspector.emit(
                'hue',
                'brightness_error',
                f"Failed to adjust brightness {direction_str} in {group_name}",
                outcome='error',
                target_name=group_name,
                target_id=group_id,
                target_type=target_type,
                metrics={'latency_ms': latency_ms},
                reason=str(e),
                details={
                    'direction': direction_str,
                    'previous_brightness': round(current_brightness, 1),
                    'target_brightness': round(new_brightness, 1),
                    'grouped_light_id': grouped_light_id,
                },
            )
            raise

        self._set_brightness_target(group_id, new_brightness)
        latency_ms = round((time.monotonic() - t0) * 1000.0, 1)
        event_inspector.emit(
            'hue',
            'brightness_adjusted',
            f"Brightness {direction_str} in {group_name}: {current_brightness:.0f}% -> {new_brightness:.0f}% ({latency_ms} ms)",
            outcome='executed',
            target_name=group_name,
            target_id=group_id,
            target_type=target_type,
            metrics={'latency_ms': latency_ms, 'brightness_pct': round(new_brightness, 1)},
            details={
                'direction': direction_str,
                'previous_brightness': round(current_brightness, 1),
                'new_brightness': round(new_brightness, 1),
                'grouped_light_id': grouped_light_id,
            },
        )
        logger.debug(f"{target_type.capitalize()} {group_id} brightness: {current_brightness:.1f}% -> {new_brightness:.1f}%")
    
    def _dim_group_brightness(self, group_id: str, target_type: str, dim_percentage: float = 0.5):
        """Dim room/zone brightness by a percentage.
        
        Args:
            group_id: Room/zone ID
            target_type: 'room' or 'zone'
            dim_percentage: Percentage to dim (0.5 = 50% brightness)
        """
        group_name = self._resolve_group_name(group_id, target_type)
        grouped_light_id = self._resolve_grouped_light_id(group_id, target_type)
        if not grouped_light_id:
            err_msg = f"No grouped_light found for {target_type} {group_id}"
            event_inspector.emit(
                'hue',
                'brightness_error',
                f"Failed to dim {group_name}",
                outcome='error',
                target_name=group_name,
                target_id=group_id,
                target_type=target_type,
                reason=err_msg,
            )
            raise ValueError(err_msg)

        # Get current brightness
        grouped_light = self.hue.get_grouped_light(grouped_light_id)
        if grouped_light.get('on', {}).get('on') is False:
            logger.info(f"Skipping dim in {target_type} {group_id} ({group_name}): lights are off")
            event_inspector.emit(
                'hue',
                'brightness_skipped',
                f"Skipped dimming {group_name}: lights are off",
                outcome='skipped',
                target_name=group_name,
                target_id=group_id,
                target_type=target_type,
                reason='Lights are currently off',
                details={'grouped_light_id': grouped_light_id},
            )
            return None

        current_brightness = grouped_light.get('dimming', {}).get('brightness', 50.0)

        # Calculate dimmed brightness
        new_brightness = max(1.0, current_brightness * dim_percentage)

        # Set new brightness
        payload = {
            'dimming': {'brightness': new_brightness}
        }
        self._remember_group_trace(group_id, target_type, expected_brightness=new_brightness)
        t0 = time.monotonic()
        try:
            self.hue._put_resource('grouped_light', grouped_light_id, payload)
        except Exception as e:
            self._invalidate_brightness_target(group_id)
            latency_ms = round((time.monotonic() - t0) * 1000.0, 1)
            event_inspector.emit(
                'hue',
                'brightness_error',
                f"Failed to dim {group_name}",
                outcome='error',
                target_name=group_name,
                target_id=group_id,
                target_type=target_type,
                metrics={'latency_ms': latency_ms},
                reason=str(e),
                details={
                    'previous_brightness': round(current_brightness, 1),
                    'target_brightness': round(new_brightness, 1),
                    'grouped_light_id': grouped_light_id,
                },
            )
            raise

        self._set_brightness_target(group_id, new_brightness)
        latency_ms = round((time.monotonic() - t0) * 1000.0, 1)
        event_inspector.emit(
            'hue',
            'brightness_dimmed',
            f"Dimmed {group_name}: {current_brightness:.0f}% -> {new_brightness:.0f}% ({latency_ms} ms)",
            outcome='executed',
            target_name=group_name,
            target_id=group_id,
            target_type=target_type,
            metrics={'latency_ms': latency_ms, 'brightness_pct': round(new_brightness, 1)},
            details={
                'previous_brightness': round(current_brightness, 1),
                'new_brightness': round(new_brightness, 1),
                'grouped_light_id': grouped_light_id,
            },
        )
        logger.info(f"{target_type.capitalize()} {group_id} dimmed: {current_brightness:.1f}% -> {new_brightness:.1f}%")
        return current_brightness
    
    # ===== Motion Sensor Event Handling =====

    def _get_motion_after_duration_seconds(self, time_slot: Dict) -> int:
        """Get after-action delay in seconds for a motion time slot.

        Supports both the new second-based field and legacy minute-based configs.
        """
        raw_seconds = time_slot.get('after_duration_seconds')
        try:
            if raw_seconds is not None:
                explicit_seconds = int(str(raw_seconds).strip())
                return max(0, explicit_seconds)
        except (TypeError, ValueError):
            pass

        # Backward compatibility: older configs stored this duration in minutes.
        raw_minutes = time_slot.get('after_duration', 5)
        try:
            legacy_minutes = int(str(raw_minutes).strip())
            return max(0, legacy_minutes) * 60
        except (TypeError, ValueError):
            pass

        return 300

    @staticmethod
    def _get_motion_warning_lead_seconds(after_duration: int) -> int:
        """Get dim-warning lead time based on total after-duration.

        Rules:
        - >= 60s: warn 15s before
        - >= 30s: warn 10s before
        - < 30s: warn 5s before
        """
        if after_duration >= 60:
            return 15
        if after_duration >= 30:
            return 10
        return 5
    
    @staticmethod
    def _evaluate_light_threshold(config: Dict, sensor: Dict, light_level: Optional[int],
                                  light_lux: Optional[int], light_sensor_type: Optional[str]):
        """Evaluate whether ambient light exceeds the configured threshold.

        Supports future-proof lux mode when a VEML7700 sensor has an explicit
        `light_sensitivity_lux` configured, otherwise evaluates on the standard
        0-10 `light_sensitivity` scale.

        Returns:
            Tuple of (too_bright: bool, summary_str: str, reason_str: str, metrics: dict)
        """
        sensor_type = light_sensor_type or sensor.get('light_sensor_type', 'ldr')
        raw_lux_threshold = config.get('light_sensitivity_lux')
        if sensor_type == 'veml7700' and light_lux is not None and raw_lux_threshold is not None:
            try:
                lux_threshold = max(0, min(65535, int(raw_lux_threshold)))
            except (TypeError, ValueError):
                lux_threshold = None
            if lux_threshold is not None:
                metrics = {'light_level': light_level, 'light_lux': light_lux}
                if light_lux > lux_threshold:
                    return (
                        True,
                        f"{light_lux} lx > {lux_threshold} lx",
                        f"Ambient light {light_lux} lx exceeds lux threshold {lux_threshold} lx",
                        metrics,
                    )
                return False, "", "", metrics

        light_sensitivity = config.get('light_sensitivity', 5)
        try:
            light_sensitivity = int(light_sensitivity)
        except (TypeError, ValueError):
            light_sensitivity = 5
        light_sensitivity = max(0, min(10, light_sensitivity))

        metrics = {'light_level': light_level}
        if light_lux is not None:
            metrics['light_lux'] = light_lux

        if light_level is not None and light_level > light_sensitivity:
            lux_note = f" ({light_lux} lx)" if light_lux is not None else ""
            return (
                True,
                f"{light_level} > {light_sensitivity}{lux_note}",
                f"Ambient light level {light_level}{lux_note} exceeds sensitivity threshold {light_sensitivity}",
                metrics,
            )
        return False, "", "", metrics

    def handle_motion_event(self, sensor_mac: str, action: int, light_level: Optional[int] = None,
                            battery_mv: Optional[int] = None, light_lux: Optional[int] = None,
                            light_sensor_type: Optional[str] = None):
        """Handle motion sensor event.
        
        Args:
            sensor_mac: Motion sensor MAC address
            action: 10 for MOTION_DETECTED, 9 for SYNC
            light_level: Ambient light level (0-10)
            battery_mv: Battery voltage in millivolts
            light_lux: Calibrated lux reading for VEML7700 sensors (optional)
            light_sensor_type: 'ldr' or 'veml7700' (optional)
        """
        # Only handle actual motion events, not sync
        if action != ACT_MOTION_DETECTED:  # 10 = MOTION_DETECTED
            return
        
        # Get sensor configuration
        sensors = data_manager.read_json(FILE_MOTION_SENSORS, default=[])
        sensor = None
        for s in sensors:
            if s.get('mac_address', '').upper() == sensor_mac.upper():
                sensor = s
                break
        
        if not sensor:
            logger.debug(f"Motion detected but sensor {sensor_mac} not configured")
            event_inspector.emit(
                'automation',
                'motion_skipped',
                f"Motion ignored ({sensor_mac}): sensor not configured",
                outcome='skipped',
                device_mac=sensor_mac,
                device_type='motion',
                reason='Sensor not found in motion_sensors config',
            )
            return
        
        sensor_name = sensor.get('name', sensor_mac)
        config = sensor.get('config', {})
        
        # Check if sensor is enabled
        if not config.get('enabled', True):
            logger.debug(f"Motion sensor {sensor_mac} is disabled, ignoring event")
            event_inspector.emit(
                'automation',
                'motion_skipped',
                f"Motion ignored ({sensor_name}): sensor disabled",
                outcome='skipped',
                device_name=sensor_name,
                device_mac=sensor_mac,
                device_type='motion',
                reason='Sensor is disabled in configuration',
            )
            return
        
        # Get target (room or zone) from config (needed for timer check)
        target_id, target_type = self._get_target(config)
        if not target_id:
            logger.debug(f"Motion sensor {sensor_mac} has no room or zone assigned")
            event_inspector.emit(
                'automation',
                'motion_skipped',
                f"Motion ignored ({sensor_name}): no room or zone assigned",
                outcome='skipped',
                device_name=sensor_name,
                device_mac=sensor_mac,
                device_type='motion',
                reason='No room or zone assigned',
            )
            return
        
        target_name = self._resolve_group_name(target_id, target_type)
        
        # Check if lights were manually turned off recently (within last 10 seconds)
        # Send one-time sleep command to prevent sensor from wasting its cooldown period
        with self._motion_lock:
            if target_id in self._group_manual_off_times:
                time_since_manual_off = time.time() - self._group_manual_off_times[target_id]
                if time_since_manual_off < 10.0:
                    # Calculate remaining sleep time (round up to nearest second)
                    remaining_seconds = int(10.0 - time_since_manual_off) + 1
                    logger.info(f"Motion sensor {sensor_mac}: lights manually turned off {time_since_manual_off:.1f}s ago, sending sleep command for {remaining_seconds}s")
                    event_inspector.emit(
                        'automation',
                        'motion_skipped',
                        f"Motion suppressed ({sensor_name}): manual-off cooldown ({remaining_seconds}s left)",
                        outcome='skipped',
                        device_name=sensor_name,
                        device_mac=sensor_mac,
                        device_type='motion',
                        target_name=target_name,
                        target_id=target_id,
                        target_type=target_type,
                        reason=f"Lights were manually turned off {time_since_manual_off:.1f}s ago; sent {remaining_seconds}s sleep command",
                        details={'remaining_seconds': remaining_seconds},
                    )
                    
                    # Send one-time sleep command to the sensor
                    if self.network_server:
                        self.network_server._send_motion_sleep_command(sensor_mac, remaining_seconds)
                    
                    return
        
        # Check if there's an active timer from a previous motion event
        # If there is, we should restart it even if conditions prevent new action
        has_active_timer = False
        with self._motion_lock:
            if sensor_mac in self._motion_states:
                if 'after_timer' in self._motion_states[sensor_mac]:
                    timer = self._motion_states[sensor_mac]['after_timer']
                    if timer and timer.is_alive():
                        has_active_timer = True
        
        # Check light sensitivity threshold (supports optional lux mode or 0-10 scale)
        too_bright, bright_summary, bright_reason, bright_metrics = self._evaluate_light_threshold(
            config, sensor, light_level, light_lux, light_sensor_type
        )
        if too_bright:
            if has_active_timer:
                logger.debug(f"Motion sensor {sensor_mac} light level too high ({bright_summary}), but restarting existing timer")
            else:
                logger.debug(f"Motion sensor {sensor_mac} light level too high ({bright_summary})")
                event_inspector.emit(
                    'automation',
                    'motion_skipped',
                    f"Motion ignored ({sensor_name}): too bright ({bright_summary})",
                    outcome='skipped',
                    device_name=sensor_name,
                    device_mac=sensor_mac,
                    device_type='motion',
                    target_name=target_name,
                    target_id=target_id,
                    target_type=target_type,
                    metrics=bright_metrics,
                    reason=bright_reason,
                )
                return
        
        # Find current time slot
        time_slots = config.get('time_slots', [])
        current_slot = self._get_current_time_slot(time_slots)
        
        if not current_slot:
            logger.debug(f"Motion sensor {sensor_mac} has no matching time slot")
            event_inspector.emit(
                'automation',
                'motion_skipped',
                f"Motion ignored ({sensor_name}): outside configured time slots",
                outcome='skipped',
                device_name=sensor_name,
                device_mac=sensor_mac,
                device_type='motion',
                target_name=target_name,
                target_id=target_id,
                target_type=target_type,
                reason='Current time does not match any configured time slot',
            )
            return
        
        # Check "Do Not Disturb" mode
        if current_slot.get('do_not_disturb', False):
            # Don't activate if lights are already on
            group_state = self._get_group_state(target_id, target_type)
            if group_state and group_state.get('is_on', False):
                if has_active_timer:
                    logger.debug(f"Motion sensor {sensor_mac} DND mode: lights already on, but restarting existing timer")
                else:
                    logger.debug(f"Motion sensor {sensor_mac} DND mode: lights already on, ignoring")
                    event_inspector.emit(
                        'automation',
                        'motion_skipped',
                        f"Motion ignored ({sensor_name}): Do Not Disturb (lights already on)",
                        outcome='skipped',
                        device_name=sensor_name,
                        device_mac=sensor_mac,
                        device_type='motion',
                        target_name=target_name,
                        target_id=target_id,
                        target_type=target_type,
                        reason='Do Not Disturb is enabled on this time slot and lights are already on',
                    )
                    return
        
        # Execute motion action
        motion_action = current_slot.get('motion_action', 'nothing')
        action_executed = False
        
        if motion_action == 'scene':
            scene_id = current_slot.get('scene_id')
            if scene_id:
                logger.info(f"🏃 Motion sensor {sensor_mac} activating scene {scene_id} in {target_type} {target_id}")
                
                # Store expected scene before activation
                with self._motion_lock:
                    if sensor_mac not in self._motion_states:
                        self._motion_states[sensor_mac] = {}
                    self._motion_states[sensor_mac]['expected_scene_id'] = scene_id
                
                try:
                    self._activate_scene(target_id, scene_id, source='motion', target_type=target_type)
                    action_executed = True
                except Exception as e:
                    logger.error(f"Failed to activate scene {scene_id}: {e}")
                    # Clear expected scene if activation failed
                    with self._motion_lock:
                        if sensor_mac in self._motion_states:
                            self._motion_states[sensor_mac].pop('expected_scene_id', None)
        
        # Schedule/restart after-action timer if:
        # 1. Motion action was executed, OR
        # 2. There's already an active timer (extend it even if conditions prevent new action)
        if action_executed or has_active_timer:
            with self._motion_lock:
                if sensor_mac not in self._motion_states:
                    self._motion_states[sensor_mac] = {}
                
                # Cancel any existing after timer
                if 'after_timer' in self._motion_states[sensor_mac]:
                    old_timer = self._motion_states[sensor_mac]['after_timer']
                    if old_timer:
                        old_timer.cancel()
                        if not action_executed:
                            logger.debug(f"Restarting existing timer for {sensor_mac} due to continued motion")
                
                # Store target for timer cancellation & inspector state
                self._motion_states[sensor_mac]['target_id'] = target_id
                self._motion_states[sensor_mac]['target_type'] = target_type
                self._motion_states[sensor_mac]['target_name'] = target_name
                self._motion_states[sensor_mac]['sensor_name'] = sensor_name
                self._motion_states[sensor_mac]['last_motion_activity_time'] = time.time()
                self._motion_states[sensor_mac]['button_cancel_timer'] = bool(config.get('button_cancel_timer', False))
                self._motion_states[sensor_mac]['dim_warning_active'] = False
                self._motion_states[sensor_mac].pop('pre_dim_brightness', None)
                
                # Schedule after action
                after_duration = self._get_motion_after_duration_seconds(current_slot)
                after_action = current_slot.get('after_action', 'off')
                
                if after_action != 'nothing' and after_duration > 0:
                    self._motion_states[sensor_mac]['after_action'] = after_action
                    self._motion_states[sensor_mac]['after_duration'] = after_duration
                    self._motion_states[sensor_mac]['after_expires_at'] = time.time() + after_duration
                    # For OFF actions, always use a dim warning with dynamic lead time.
                    use_dim_warning = (after_action == 'off' and after_duration > 5)
                    
                    if use_dim_warning:
                        warning_lead = self._get_motion_warning_lead_seconds(after_duration)
                        warning_delay = max(0, after_duration - warning_lead)
                        timer = threading.Timer(
                            warning_delay,
                            self._execute_motion_dim_warning,
                            args=(sensor_mac, target_id, target_type, after_action, current_slot, warning_lead)
                        )
                        timer.daemon = True
                        timer.start()
                        self._motion_states[sensor_mac]['after_timer'] = timer
                        if action_executed:
                            logger.debug(
                                f"Scheduled dim warning for {sensor_mac} in {warning_delay}s "
                                f"(off in {after_duration}s, lead {warning_lead}s)"
                            )
                        else:
                            logger.debug(
                                f"Restarted dim warning timer for {sensor_mac} "
                                f"({warning_delay}s, lead {warning_lead}s)"
                            )
                    else:
                        # Schedule normal after action
                        timer = threading.Timer(
                            after_duration,
                            self._execute_motion_after_action,
                            args=(sensor_mac, target_id, target_type, after_action, current_slot)
                        )
                        timer.daemon = True
                        timer.start()
                        self._motion_states[sensor_mac]['after_timer'] = timer
                        if action_executed:
                            logger.debug(f"Scheduled after action for {sensor_mac} in {after_duration}s")
                        else:
                            logger.debug(f"Restarted after action timer for {sensor_mac} ({after_duration}s)")
                    verb = "Scheduled" if action_executed else "Extended"
                    event_inspector.emit(
                        'automation',
                        'motion_timer_set',
                        f"{verb} motion timer for {target_name}: '{after_action}' in {after_duration}s",
                        outcome='executed',
                        device_name=sensor_name,
                        device_mac=sensor_mac,
                        device_type='motion',
                        target_name=target_name,
                        target_id=target_id,
                        target_type=target_type,
                        details={
                            'after_action': after_action,
                            'duration_seconds': after_duration,
                            'extended': not action_executed,
                        },
                    )

    # ===== Door Sensor Event Handling =====

    def handle_door_event(self, sensor_mac: str, action: int, light_level: Optional[int] = None,
                          battery_mv: Optional[int] = None, light_lux: Optional[int] = None,
                          light_sensor_type: Optional[str] = None):
        """Handle door sensor event and execute configured slot action.

        Args:
            sensor_mac: Door sensor MAC address
            action: ACT_DOOR_OPENED, ACT_DOOR_CLOSED, or ACT_SYNC
            light_level: Ambient light level (0-10)
            battery_mv: Battery voltage in millivolts
            light_lux: Calibrated lux reading for VEML7700 sensors (optional)
            light_sensor_type: 'ldr' or 'veml7700' (optional)
        """
        if action not in (ACT_DOOR_OPENED, ACT_DOOR_CLOSED):
            return

        sensors = data_manager.read_json(FILE_DOOR_SENSORS, default=[])
        sensor = None
        for item in sensors:
            if item.get('mac_address', '').upper() == sensor_mac.upper():
                sensor = item
                break

        if not sensor:
            logger.debug(f"Door event ignored: sensor {sensor_mac} not configured")
            event_inspector.emit(
                'automation',
                'door_skipped',
                f"Door event ignored ({sensor_mac}): sensor not configured",
                outcome='skipped',
                device_mac=sensor_mac,
                device_type='door',
                reason='Sensor not found in door_sensors config',
            )
            return

        sensor_name = sensor.get('name', sensor_mac)
        config = sensor.get('config', {})
        if not config.get('enabled', True):
            logger.debug(f"Door sensor {sensor_mac} is disabled, ignoring event")
            event_inspector.emit(
                'automation',
                'door_skipped',
                f"Door event ignored ({sensor_name}): sensor disabled",
                outcome='skipped',
                device_name=sensor_name,
                device_mac=sensor_mac,
                device_type='door',
                reason='Sensor is disabled in configuration',
            )
            return

        target_id, target_type = self._get_target(config)
        if not target_id:
            logger.debug(f"Door sensor {sensor_mac} has no room or zone assigned")
            event_inspector.emit(
                'automation',
                'door_skipped',
                f"Door event ignored ({sensor_name}): no room or zone assigned",
                outcome='skipped',
                device_name=sensor_name,
                device_mac=sensor_mac,
                device_type='door',
                reason='No room or zone assigned',
            )
            return

        target_name = self._resolve_group_name(target_id, target_type)

        if action == ACT_DOOR_OPENED:
            self._cancel_pending_door_close_timer(sensor_mac, reason='door opened')
        else:
            self._cancel_pending_door_close_timer(sensor_mac, reason='new close event received')

        light_sensitivity = config.get('light_sensitivity', 5)
        try:
            light_sensitivity = int(light_sensitivity)
        except (TypeError, ValueError):
            light_sensitivity = 5

        light_sensitivity = max(0, min(10, light_sensitivity))

        current_slot = self._get_current_time_slot(config.get('time_slots', []))
        if not current_slot:
            logger.debug(f"Door sensor {sensor_mac} has no matching time slot")
            event_inspector.emit(
                'automation',
                'door_skipped',
                f"Door event ignored ({sensor_name}): outside configured time slots",
                outcome='skipped',
                device_name=sensor_name,
                device_mac=sensor_mac,
                device_type='door',
                target_name=target_name,
                target_id=target_id,
                target_type=target_type,
                reason='Current time does not match any configured time slot',
            )
            return

        if action == ACT_DOOR_OPENED:
            event_name = 'opened'
            action_key = 'open_action'
            scene_key = 'open_scene_id'
        else:
            event_name = 'closed'
            action_key = 'close_action'
            scene_key = 'close_scene_id'

        door_action = current_slot.get(action_key, 'nothing')
        close_delay_seconds = 0
        if action == ACT_DOOR_CLOSED:
            close_delay_seconds = self._normalize_close_delay_seconds(
                current_slot.get('close_delay_seconds', 0)
            )

        if door_action == 'nothing':
            logger.debug(f"Door sensor {sensor_mac} event {event_name}: slot action is 'nothing'")
            event_inspector.emit(
                'automation',
                'door_skipped',
                f"Door {event_name} ({sensor_name}): slot action is 'nothing'",
                outcome='skipped',
                device_name=sensor_name,
                device_mac=sensor_mac,
                device_type='door',
                target_name=target_name,
                target_id=target_id,
                target_type=target_type,
                reason=f"Configured {action_key} is 'nothing'",
            )
            return

        scene_id = current_slot.get(scene_key) if door_action == 'scene' else None

        if door_action == 'scene':
            too_bright, bright_summary, bright_reason, bright_metrics = self._evaluate_light_threshold(
                config, sensor, light_level, light_lux, light_sensor_type
            )
            if too_bright:
                logger.debug(
                    f"Door sensor {sensor_mac} light level too high "
                    f"({bright_summary}), ignoring scene action"
                )
                event_inspector.emit(
                    'automation',
                    'door_skipped',
                    f"Door {event_name} ({sensor_name}): too bright ({bright_summary})",
                    outcome='skipped',
                    device_name=sensor_name,
                    device_mac=sensor_mac,
                    device_type='door',
                    target_name=target_name,
                    target_id=target_id,
                    target_type=target_type,
                    metrics=bright_metrics,
                    reason=bright_reason,
                )
                return

        if door_action == 'scene' and current_slot.get('do_not_disturb', False):
            group_state = self._get_group_state(target_id, target_type)
            if group_state and group_state.get('is_on', False):
                logger.debug(
                    f"Door sensor {sensor_mac} DND mode: lights already on, skipping scene activation"
                )
                event_inspector.emit(
                    'automation',
                    'door_skipped',
                    f"Door {event_name} ({sensor_name}): Do Not Disturb (lights already on)",
                    outcome='skipped',
                    device_name=sensor_name,
                    device_mac=sensor_mac,
                    device_type='door',
                    target_name=target_name,
                    target_id=target_id,
                    target_type=target_type,
                    reason='Do Not Disturb is enabled on this time slot and lights are already on',
                )
                return

        if door_action == 'scene' and not scene_id:
            logger.warning(
                f"Door sensor {sensor_mac} event {event_name}: "
                f"missing scene id for action '{action_key}'"
            )
            event_inspector.emit(
                'automation',
                'door_skipped',
                f"Door {event_name} ({sensor_name}): missing scene ID",
                outcome='warning',
                device_name=sensor_name,
                device_mac=sensor_mac,
                device_type='door',
                target_name=target_name,
                target_id=target_id,
                target_type=target_type,
                reason=f"Action is 'scene' but no scene is selected for {action_key}",
            )
            return

        if action == ACT_DOOR_CLOSED and close_delay_seconds > 0:
            self._schedule_delayed_door_close_action(
                sensor_mac,
                target_id,
                target_type,
                door_action,
                scene_id,
                close_delay_seconds,
            )
            return

        self._execute_door_slot_action(sensor_mac, target_id, target_type, event_name, door_action, scene_id)

    @staticmethod
    def _normalize_close_delay_seconds(raw_delay: object) -> int:
        """Normalize close delay to supported bounds."""
        try:
            delay_seconds = int(raw_delay)
        except (TypeError, ValueError):
            return 0

        return max(0, min(86400, delay_seconds))

    def _cancel_pending_door_close_timer(self, sensor_mac: str, reason: Optional[str] = None):
        """Cancel any pending delayed close action for a door sensor."""
        cancelled = False
        with self._door_lock:
            state = self._door_states.get(sensor_mac)
            if not state:
                return

            timer = state.get('close_timer')
            if timer and timer.is_alive():
                timer.cancel()
                cancelled = True

            state['close_timer'] = None
            state['close_timer_id'] = int(state.get('close_timer_id', 0)) + 1

        if cancelled:
            if reason:
                logger.debug(f"Cancelled pending delayed close action for {sensor_mac}: {reason}")
            else:
                logger.debug(f"Cancelled pending delayed close action for {sensor_mac}")

    def _schedule_delayed_door_close_action(
        self,
        sensor_mac: str,
        target_id: str,
        target_type: str,
        door_action: str,
        scene_id: Optional[str],
        delay_seconds: int,
    ):
        """Schedule door close action after configured delay."""
        with self._door_lock:
            state = self._door_states.setdefault(sensor_mac, {})

            old_timer = state.get('close_timer')
            if old_timer and old_timer.is_alive():
                old_timer.cancel()

            timer_id = int(state.get('close_timer_id', 0)) + 1
            state['close_timer_id'] = timer_id

            timer = threading.Timer(
                delay_seconds,
                self._execute_delayed_door_close_action,
                args=(sensor_mac, timer_id, target_id, target_type, door_action, scene_id, delay_seconds),
            )
            timer.daemon = True
            timer.start()
            state['close_timer'] = timer
            state['target_id'] = target_id
            state['target_type'] = target_type
            state['target_name'] = self._resolve_group_name(target_id, target_type)
            state['door_action'] = door_action
            state['delay_seconds'] = delay_seconds
            state['expires_at'] = time.time() + delay_seconds

        if door_action == 'scene' and scene_id:
            action_desc = f"activate scene {scene_id}"
        elif door_action == 'off':
            action_desc = "turn off lights"
        else:
            action_desc = door_action

        logger.info(
            f"🚪 Door sensor {sensor_mac} closed: scheduled action '{action_desc}' "
            f"in {target_type} {target_id} after {delay_seconds}s"
        )
        target_name = self._resolve_group_name(target_id, target_type)
        event_inspector.emit(
            'automation',
            'door_timer_set',
            f"Scheduled door close timer for {target_name}: {action_desc} in {delay_seconds}s",
            outcome='executed',
            device_mac=sensor_mac,
            device_type='door',
            target_name=target_name,
            target_id=target_id,
            target_type=target_type,
            details={'action': door_action, 'delay_seconds': delay_seconds, 'scene_id': scene_id},
        )

    def _execute_delayed_door_close_action(
        self,
        sensor_mac: str,
        timer_id: int,
        target_id: str,
        target_type: str,
        door_action: str,
        scene_id: Optional[str],
        delay_seconds: int,
    ):
        """Execute a previously scheduled delayed close action."""
        with self._door_lock:
            state = self._door_states.get(sensor_mac)
            if not state or state.get('close_timer_id') != timer_id:
                logger.debug(f"Ignoring stale delayed close action for {sensor_mac}")
                return

        logger.info(
            f"🚪 Door sensor {sensor_mac} closed: executing delayed action after {delay_seconds}s"
        )
        with event_inspector.trace():
            target_name = self._resolve_group_name(target_id, target_type)
            event_inspector.emit(
                'automation',
                'door_timer_fired',
                f"Door close timer fired for {target_name} ({door_action})",
                outcome='executed',
                device_mac=sensor_mac,
                device_type='door',
                target_name=target_name,
                target_id=target_id,
                target_type=target_type,
                details={'action': door_action, 'delay_seconds': delay_seconds},
            )
            self._execute_door_slot_action(sensor_mac, target_id, target_type, 'closed (delayed)', door_action, scene_id)

        with self._door_lock:
            state = self._door_states.get(sensor_mac)
            if state and state.get('close_timer_id') == timer_id:
                state['close_timer'] = None

    def _execute_door_slot_action(
        self,
        sensor_mac: str,
        target_id: str,
        target_type: str,
        event_name: str,
        door_action: str,
        scene_id: Optional[str],
    ):
        """Execute resolved door slot action immediately."""
        try:
            if door_action == 'scene':
                logger.info(
                    f"🚪 Door sensor {sensor_mac} {event_name}: "
                    f"activating scene {scene_id} in {target_type} {target_id}"
                )
                self._activate_scene(target_id, scene_id, source='door', target_type=target_type)
            elif door_action == 'off':
                logger.info(f"🚪 Door sensor {sensor_mac} {event_name}: turning off {target_type} {target_id}")
                self._turn_off_group(target_id, target_type, source='door')
            else:
                logger.warning(
                    f"Door sensor {sensor_mac} event {event_name}: unsupported action '{door_action}'"
                )
        except Exception as e:
            logger.error(f"Failed handling door event for {sensor_mac}: {e}")

    # ===== D12 Dice Handling =====

    def handle_d12_event(self, device_mac: str, action: int, face: Optional[int] = None,
                         battery_mv: Optional[int] = None, confidence: Optional[int] = None):
        """Handle D12 dice event and execute the configured per-face action.

        Each face has its own simple action and its own room/zone target:
        - 'scene'  : activate a fixed scene (needs 'scene_id')
        - 'on'     : turn the face's room/zone on
        - 'off'    : turn the face's room/zone off
        - 'nothing'/None : face is disabled

        Args:
            device_mac: D12 MAC address
            action: ACT_D12_FACE_UP or ACT_SYNC
            face: Physical die face 1-12
            battery_mv: Battery voltage in millivolts
            confidence: Detection confidence 0-255
        """
        if action != ACT_D12_FACE_UP:
            return

        if not face or face < 1 or face > 12:
            logger.debug(f"D12 event ignored: invalid face {face}")
            return

        device = device_manager.get_d12_by_mac(device_mac)
        if not device:
            logger.debug(f"D12 event ignored: device {device_mac} not configured")
            event_inspector.emit(
                'automation',
                'd12_skipped',
                f"D12 ignored ({device_mac}): device not configured",
                outcome='skipped',
                device_mac=device_mac,
                device_type='d12',
                reason='Device not found in D12 config',
            )
            return

        device_name = device.get('name', device_mac)
        config = device.get('config', {})
        if not config.get('enabled', True):
            logger.debug(f"D12 {device_mac} is disabled, ignoring event")
            event_inspector.emit(
                'automation',
                'd12_skipped',
                f"D12 ignored ({device_name}): device disabled",
                outcome='skipped',
                device_name=device_name,
                device_mac=device_mac,
                device_type='d12',
                reason='Device is disabled in configuration',
            )
            return

        # Mirror mode: faces 7-12 replicate faces 6-1 (each face maps to its opposite)
        original_face = face
        if config.get('mirror_mode', False) and face > 6:
            logger.info(f"🎲 D12 {device_mac} mirror mode: face {face} -> face {13 - face}")
            face = 13 - face

        face_actions = config.get('face_actions', {})
        face_config = face_actions.get(str(face)) or {}
        action_type = face_config.get('action_type', 'nothing')

        if action_type in (None, '', 'nothing'):
            logger.debug(f"D12 {device_mac} face {face}: no action configured")
            event_inspector.emit(
                'automation',
                'd12_skipped',
                f"D12 {device_name} face {face}: no action configured",
                outcome='skipped',
                device_name=device_name,
                device_mac=device_mac,
                device_type='d12',
                reason=f"Face {face} action is 'nothing'",
                details={'face': face, 'original_face': original_face},
            )
            return

        # Per-face target, falling back to any device-level target
        target_id = face_config.get('target_id') or config.get('target_id') or config.get('room_id')
        target_type = face_config.get('target_type') or config.get('target_type') or 'room'
        if target_type not in ('room', 'zone'):
            target_type = 'room'

        if not target_id:
            logger.debug(f"D12 {device_mac} face {face} has no room or zone assigned")
            event_inspector.emit(
                'automation',
                'd12_skipped',
                f"D12 {device_name} face {face}: no room or zone assigned",
                outcome='skipped',
                device_name=device_name,
                device_mac=device_mac,
                device_type='d12',
                reason='No room or zone assigned for this face',
            )
            return

        try:
            if action_type == 'scene':
                scene_id = face_config.get('scene_id')
                if not scene_id:
                    logger.warning(f"D12 {device_mac} face {face}: 'scene' action without scene_id")
                    return
                self._activate_scene(target_id, scene_id, source='d12', target_type=target_type)
            elif action_type == 'on':
                self._turn_on_group(target_id, target_type, source='d12')
            elif action_type == 'off':
                self._turn_off_group(target_id, target_type, source='d12')
            else:
                logger.warning(f"D12 {device_mac} face {face}: unsupported action '{action_type}'")
        except Exception as e:
            logger.error(f"Failed handling D12 event for {device_mac}: {e}")


    
    def _get_current_time_slot(self, time_slots: List[Dict]) -> Optional[Dict]:
        """Find the time slot that matches the current time (supports fixed and sunset slots).
        
        Args:
            time_slots: List of time slot configurations
            
        Returns:
            Matching time slot or None
        """
        if not time_slots:
            return None

        now = datetime.now()
        now_minutes = now.hour * 60 + now.minute

        has_sunset_slot = any(
            isinstance(slot, dict) and (slot.get('start_type') or 'fixed').strip().lower() == 'sunset'
            for slot in time_slots
        )
        sunset_minutes = (
            hue_state_manager.get_sunset_minutes(hue_controller=self.hue)
            if has_sunset_slot
            else None
        )

        return find_active_time_slot(time_slots, now_minutes, sunset_minutes=sunset_minutes)
    
    def _execute_motion_dim_warning(self, sensor_mac: str, target_id: str, target_type: str, after_action: str, time_slot: Dict,
                                    warning_lead_seconds: int):
        """Execute dim warning before turning off lights.
        
        Args:
            sensor_mac: Motion sensor MAC address
            target_id: Room/zone ID
            target_type: 'room' or 'zone'
            after_action: 'off' (should always be 'off' for dim warning)
            time_slot: Time slot configuration
            warning_lead_seconds: Delay between dim warning and final off action
        """
        try:
            # Set last_expected_clear_time BEFORE dimming to prevent timer cancellation
            with self._motion_lock:
                if sensor_mac in self._motion_states:
                    self._motion_states[sensor_mac]['last_expected_clear_time'] = time.time()
                    self._motion_states[sensor_mac]['last_motion_activity_time'] = time.time()
            
            # Dim lights to 50% as warning
            logger.info(
                f"⚠️  Motion sensor {sensor_mac} dimming lights in {target_type} {target_id} "
                f"(warning: off in {warning_lead_seconds}s)"
            )
            pre_dim_brightness = self._dim_group_brightness(target_id, target_type, dim_percentage=0.5)
            
            # Schedule final off action using the configured warning lead.
            with self._motion_lock:
                if sensor_mac in self._motion_states:
                    self._motion_states[sensor_mac]['dim_warning_active'] = True
                    if pre_dim_brightness is not None:
                        self._motion_states[sensor_mac]['pre_dim_brightness'] = pre_dim_brightness
                    timer = threading.Timer(
                        warning_lead_seconds,
                        self._execute_motion_after_action,
                        args=(sensor_mac, target_id, target_type, after_action, time_slot)
                    )
                    timer.daemon = True
                    timer.start()
                    self._motion_states[sensor_mac]['after_timer'] = timer
                    logger.debug(f"Scheduled final off action for {sensor_mac} in {warning_lead_seconds}s")
                    
        except Exception as e:
            logger.error(f"Failed to execute dim warning for {sensor_mac}: {e}")
            # On error, try to schedule the off action anyway
            with self._motion_lock:
                if sensor_mac in self._motion_states:
                    timer = threading.Timer(
                        warning_lead_seconds,
                        self._execute_motion_after_action,
                        args=(sensor_mac, target_id, target_type, after_action, time_slot)
                    )
                    timer.daemon = True
                    timer.start()
                    self._motion_states[sensor_mac]['after_timer'] = timer
    
    def _execute_motion_after_action(self, sensor_mac: str, target_id: str, target_type: str, after_action: str, time_slot: Dict):
        """Execute the after action for a motion sensor.
        
        Args:
            sensor_mac: Motion sensor MAC address
            target_id: Room/zone ID
            target_type: 'room' or 'zone'
            after_action: 'off', 'scene', or 'nothing'
            time_slot: Time slot configuration
        """
        try:
            with event_inspector.trace():
                target_name = self._resolve_group_name(target_id, target_type)
                event_inspector.emit(
                    'automation',
                    'motion_timer_fired',
                    f"Motion timer fired for {target_name} -> '{after_action}'",
                    outcome='executed',
                    device_mac=sensor_mac,
                    device_type='motion',
                    target_name=target_name,
                    target_id=target_id,
                    target_type=target_type,
                    details={'after_action': after_action},
                )
                # Set last_expected_clear_time BEFORE action to prevent this from being treated as manual
                with self._motion_lock:
                    if sensor_mac in self._motion_states:
                        self._motion_states[sensor_mac]['last_expected_clear_time'] = time.time()
                        self._motion_states[sensor_mac]['last_motion_activity_time'] = time.time()
                
                if after_action == 'off':
                    logger.info(f"🏃 Motion sensor {sensor_mac} turning off lights in {target_type} {target_id}")
                    self._turn_off_group(target_id, target_type, source='motion')
                elif after_action == 'scene':
                    after_scene_id = time_slot.get('after_scene_id')
                    if after_scene_id:
                        logger.info(f"🏃 Motion sensor {sensor_mac} activating after-scene {after_scene_id} in {target_type} {target_id}")
                        self._activate_scene(target_id, after_scene_id, source='motion', target_type=target_type)
        except Exception as e:
            logger.error(f"Failed to execute after action for {sensor_mac}: {e}")
        finally:
            # Clear the timer reference
            with self._motion_lock:
                if sensor_mac in self._motion_states:
                    self._motion_states[sensor_mac]['after_timer'] = None
                    self._motion_states[sensor_mac]['dim_warning_active'] = False
                    self._motion_states[sensor_mac].pop('pre_dim_brightness', None)
    
    def _cancel_motion_timers_for_group(self, group_id: str):
        """Cancel all pending motion sensor after-action timers for a specific room/zone.
        
        This is called when lights in a group are manually changed to prevent
        automatic actions from interfering with user intent.
        
        Args:
            group_id: Room/zone ID to cancel timers for
        """
        with self._motion_lock:
            cancelled_count = 0
            for sensor_mac, state in self._motion_states.items():
                if state.get('target_id') == group_id and 'after_timer' in state:
                    timer = state['after_timer']
                    if timer and timer.is_alive():
                        timer.cancel()
                        state['after_timer'] = None
                        state['dim_warning_active'] = False
                        state.pop('pre_dim_brightness', None)
                        cancelled_count += 1
                        logger.debug(f"Cancelled motion timer for sensor {sensor_mac} ({group_id} was manually changed)")
            
            if cancelled_count > 0:
                logger.info(f"Cancelled {cancelled_count} motion timer(s) for {group_id}")
                group_name = self._resolve_group_name(group_id)
                event_inspector.emit(
                    'automation',
                    'motion_timer_cancelled',
                    f"Cancelled {cancelled_count} motion timer(s) in {group_name} (manual change)",
                    outcome='info',
                    target_name=group_name,
                    target_id=group_id,
                    reason='Manual light/scene change overrode motion automation',
                    details={'cancelled_count': cancelled_count},
                )

    def _group_has_active_motion_timer(self, group_id: str) -> bool:
        """Check whether any motion sensor in the room/zone has a live timer."""
        with self._motion_lock:
            for state in self._motion_states.values():
                if state.get('target_id') != group_id:
                    continue
                timer = state.get('after_timer')
                if timer and timer.is_alive():
                    return True
        return False

    def _is_motion_sensor_button_cancel_enabled(self, sensor_mac: str, state: Dict) -> bool:
        """Return whether a motion sensor is configured for button-press timer cancellation."""
        try:
            sensors = data_manager.read_json(FILE_MOTION_SENSORS, default=[])
            sensor_mac_upper = sensor_mac.upper()
            for sensor in sensors:
                if sensor.get('mac_address', '').upper() == sensor_mac_upper:
                    cfg = sensor.get('config') or {}
                    return bool(cfg.get('button_cancel_timer', False))
        except Exception as e:
            logger.debug(f"Falling back to cached button_cancel_timer for {sensor_mac}: {e}")
        return bool(state.get('button_cancel_timer', False))

    def _try_cancel_motion_timer_on_button_press(
        self,
        target_id: str,
        target_type: str = 'room',
        source: str = 'button',
    ) -> bool:
        """Cancel active motion timer(s) and show single-breathe feedback instead of turning off.

        Only triggers when at least one active motion timer on the target (or overlapping
        room/zone) belongs to a motion sensor with `button_cancel_timer` enabled.

        Returns:
            True if an eligible active motion timer was found and cancelled (caller should skip
            turning off), False otherwise.
        """
        candidate_ids = [target_id]
        for related_id in hue_state_manager.get_overlapping_group_ids(target_id, target_type):
            if related_id not in candidate_ids:
                candidate_ids.append(related_id)

        active_groups: List[str] = []
        eligible_found = False
        pre_dim_brightness: Optional[float] = None
        with self._motion_lock:
            for sensor_mac, state in self._motion_states.items():
                gid = state.get('target_id')
                if gid not in candidate_ids:
                    continue
                timer = state.get('after_timer')
                if not (timer and timer.is_alive()):
                    continue
                if gid not in active_groups:
                    active_groups.append(gid)
                if self._is_motion_sensor_button_cancel_enabled(sensor_mac, state):
                    eligible_found = True
                    if pre_dim_brightness is None and state.get('dim_warning_active'):
                        saved = state.get('pre_dim_brightness')
                        if isinstance(saved, (int, float)):
                            pre_dim_brightness = float(saved)

        if not eligible_found or not active_groups:
            return False

        for gid in active_groups:
            self._cancel_motion_timers_for_group(gid)

        group_name = self._resolve_group_name(target_id, target_type)
        logger.info(
            f"Button ({source}) cancelled active motion timer(s) in {target_type} {target_id} "
            f"({group_name}) instead of turning off"
        )
        event_inspector.emit(
            'automation',
            'motion_timer_override',
            f"Button cancelled motion timer in {group_name} (kept lights on)",
            outcome='executed',
            target_name=group_name,
            target_id=target_id,
            target_type=target_type,
            details={
                'source': source,
                'cancelled_groups': active_groups,
                'restored_brightness': round(pre_dim_brightness, 1) if pre_dim_brightness is not None else None,
                'feedback': 'breathe',
            },
        )

        # Trigger single-breathe feedback asynchronously so button handling never blocks.
        trace_id = event_inspector.current_trace_id()
        trace_start = event_inspector.current_trace_start()
        threading.Thread(
            target=self._trigger_motion_cancel_feedback,
            args=(target_id, target_type, pre_dim_brightness, trace_id, trace_start),
            daemon=True,
        ).start()
        return True

    def _trigger_motion_cancel_feedback(
        self,
        group_id: str,
        target_type: str = 'room',
        restore_brightness: Optional[float] = None,
        trace_id: Optional[str] = None,
        trace_start: Optional[float] = None,
    ):
        """Run a single smooth breathe pulse (fade down/up and back) on the grouped_light.

        Hue CLIP v2's `alert: {'action': 'breathe'}` loops for ~15 seconds, so we perform a
        single ~0.8s smooth brightness breathe via `dimming` + `dynamics.duration` instead.
        If `restore_brightness` is provided (cancelled during dim warning), the breathe ends
        at the restored pre-dim brightness.
        """
        group_name = self._resolve_group_name(group_id, target_type)
        grouped_light_id = self._resolve_grouped_light_id(group_id, target_type)
        if not grouped_light_id:
            logger.error(f"Cannot send breathe feedback for {target_type} {group_id}: grouped_light not found")
            return

        def _run():
            t0 = time.monotonic()
            try:
                if restore_brightness is not None:
                    target_brightness = max(1.0, min(100.0, float(restore_brightness)))
                else:
                    grouped_light = self.hue.get_grouped_light(grouped_light_id)
                    if grouped_light.get('on', {}).get('on') is False:
                        return
                    target_brightness = max(
                        1.0,
                        min(100.0, float(grouped_light.get('dimming', {}).get('brightness', 50.0))),
                    )

                # Pick a clearly visible pulse target: dim down when bright, boost up when dim.
                if target_brightness >= 30.0:
                    pulse_brightness = max(1.0, target_brightness * 0.45)
                else:
                    pulse_brightness = min(100.0, target_brightness + 35.0)

                duration_ms = 350
                self._remember_group_trace(group_id, target_type, expected_brightness=pulse_brightness)
                self.hue._put_resource(
                    'grouped_light',
                    grouped_light_id,
                    {
                        'dimming': {'brightness': pulse_brightness},
                        'dynamics': {'duration': duration_ms},
                    },
                )
                time.sleep(0.4)

                self._remember_group_trace(group_id, target_type, expected_brightness=target_brightness)
                self.hue._put_resource(
                    'grouped_light',
                    grouped_light_id,
                    {
                        'dimming': {'brightness': target_brightness},
                        'dynamics': {'duration': duration_ms},
                    },
                )
                self._set_brightness_target(group_id, target_brightness)
            except Exception as e:
                latency_ms = round((time.monotonic() - t0) * 1000.0, 1)
                logger.error(f"Failed to trigger single breathe feedback in {target_type} {group_id}: {e}")
                event_inspector.emit(
                    'hue',
                    'group_feedback_error',
                    f"Failed to trigger breathe feedback in {group_name}",
                    outcome='error',
                    target_name=group_name,
                    target_id=group_id,
                    target_type=target_type,
                    metrics={'latency_ms': latency_ms},
                    reason=str(e),
                    details={'grouped_light_id': grouped_light_id, 'action': 'single_breathe'},
                )
                return

            latency_ms = round((time.monotonic() - t0) * 1000.0, 1)
            event_inspector.emit(
                'hue',
                'group_feedback',
                f"Triggered single breathe feedback in {group_name} ({latency_ms} ms)",
                outcome='executed',
                target_name=group_name,
                target_id=group_id,
                target_type=target_type,
                metrics={'latency_ms': latency_ms},
                details={
                    'grouped_light_id': grouped_light_id,
                    'action': 'single_breathe',
                    'pulse_brightness': round(pulse_brightness, 1),
                    'restored_brightness': round(target_brightness, 1),
                },
            )
            logger.info(
                f"Triggered single breathe feedback in {target_type} {group_id} "
                f"({target_brightness:.0f}% -> {pulse_brightness:.0f}% -> {target_brightness:.0f}%)"
            )

        if trace_id:
            with event_inspector.trace(trace_id, trace_start):
                _run()
        else:
            _run()

    def _group_has_recent_motion_activity(self, group_id: str, window_seconds: float) -> bool:
        """Check whether motion activity happened recently in a room/zone."""
        now = time.time()
        with self._motion_lock:
            for state in self._motion_states.values():
                if state.get('target_id') != group_id:
                    continue
                last_activity = float(state.get('last_motion_activity_time', 0) or 0)
                if now - last_activity < window_seconds:
                    return True
        return False

    def _is_recent_expected_motion_change(self, group_id: str, scene_id: Optional[str] = None) -> bool:
        """Check if group change is likely from motion-driven scene/timer activity.

        Args:
            group_id: Room/zone to inspect
            scene_id: Optional scene ID from a scene-change callback. When provided,
                cooldown is only considered expected if scene_id matches the last
                motion-expected scene.
        """
        now = time.time()
        with self._motion_lock:
            for sensor_mac, state in self._motion_states.items():
                if state.get('target_id') != group_id:
                    continue
                expected_scene_id = state.get('expected_scene_id')
                if expected_scene_id is not None:
                    if scene_id is None or scene_id == expected_scene_id:
                        return True
                    continue
                last_clear = float(state.get('last_expected_clear_time', 0) or 0)
                if now - last_clear < self._motion_expected_cooldown_seconds:
                    last_expected_scene_id = state.get('last_expected_scene_id')
                    if (
                        scene_id is not None
                        and last_expected_scene_id is not None
                        and scene_id != last_expected_scene_id
                    ):
                        logger.debug(
                            f"Ignoring motion cooldown for {sensor_mac}: "
                            f"scene {scene_id} != last expected {last_expected_scene_id}"
                        )
                        continue
                    logger.debug(
                        f"Room change within motion cooldown for {sensor_mac} "
                        f"({now - last_clear:.2f}s ago)"
                    )
                    return True
        return False
    
    def _get_brightness_change_percent(self, group_id: str, group_type: str = 'room') -> float:
        """Calculate what percentage of lights in a room/zone had their brightness change.
        
        Returns percentage (0-100). If < 50%, likely external noise rather than user intent.
        Tracks lights that changed within the last 1 second to catch rapid SSE bursts.
        """
        group_state = self._get_group_state(group_id, group_type)
        if not group_state:
            return 0.0
        
        light_ids = group_state.get('lights', [])
        if not light_ids:
            return 0.0
        
        # Get previous snapshot if it exists
        previous = self._room_change_snapshots.get(group_id, {})
        previous_lights = previous.get('light_brightness_snapshot', {})
        previous_time = float(previous.get('light_snapshot_time', 0) or 0)
        
        current_time = time.time()
        lights_with_change = 0
        lights_changed_recently = set()
        
        for light_id in light_ids:
            current_light_state = hue_state_manager.get_light_state(light_id)
            if not current_light_state:
                continue
            
            current_brightness = current_light_state.get('brightness')
            previous_brightness = previous_lights.get(light_id)
            
            # Check if this light's brightness changed
            if previous_brightness is not None and current_brightness != previous_brightness:
                lights_with_change += 1
                lights_changed_recently.add(light_id)
        
        # Also include lights that changed in the last 1 second (rapid SSE burst)
        recently_changed = set(previous.get('lights_changed_recently', []))
        recently_changed.update(lights_changed_recently)
        
        # Clean up old entries (older than 1 second)
        if current_time - previous_time > 1.0:
            recently_changed.clear()
        
        percent = (len(recently_changed) / len(light_ids)) * 100.0 if light_ids else 0.0
        return percent
    
    # ===== Lightstrip Synchronization =====
    
    def _on_hue_room_changed(self, group_id: str, group_state: Dict):
        """Handle room state change (on/off, brightness) - sync lightstrips with short debounce.
        
        Args:
            group_id: Room that changed
            group_state: New room state
        """
        self._on_group_state_changed(group_id, group_state, 'room')
    
    def _on_hue_zone_changed(self, group_id: str, group_state: Dict):
        """Handle zone state change (on/off, brightness) - sync lightstrips with short debounce.
        
        Args:
            group_id: Zone that changed
            group_state: New zone state
        """
        self._on_group_state_changed(group_id, group_state, 'zone')
    
    def _on_group_state_changed(self, group_id: str, group_state: Dict, group_type: str = 'room'):
        """Handle room/zone state change (on/off, brightness) - sync lightstrips with short debounce.
        
        Args:
            group_id: Room/zone that changed
            group_state: New room/zone state
            group_type: 'room' or 'zone'
        """
        logger.debug(f"{group_type.capitalize()} state changed for {group_id}: is_on={group_state.get('is_on')}, brightness={group_state.get('avg_brightness')}")

        previous = self._room_change_snapshots.get(group_id, {})
        current_scene = group_state.get('current_scene_id')
        current_brightness = group_state.get('avg_brightness')
        current_is_on = bool(group_state.get('is_on'))
        if not current_is_on:
            self._invalidate_brightness_target(group_id)
        previous_scene = previous.get('current_scene_id')
        previous_brightness = previous.get('avg_brightness')
        previous_is_on = previous.get('is_on')

        scene_changed = previous_scene != current_scene
        brightness_changed = previous_brightness != current_brightness
        onoff_changed = previous_is_on != current_is_on
        brightness_only_change = brightness_changed and not scene_changed and not onoff_changed

        brightness_delta = None
        if isinstance(previous_brightness, (int, float)) and isinstance(current_brightness, (int, float)):
            brightness_delta = abs(float(current_brightness) - float(previous_brightness))

        is_confident_manual_brightness_change = (
            brightness_only_change
            and brightness_delta is not None
            and brightness_delta >= self._manual_brightness_cancel_threshold
        )

        has_expected_scene = self._is_recent_expected_motion_change(group_id)
        has_active_timer = self._group_has_active_motion_timer(group_id)
        has_recent_motion_activity = self._group_has_recent_motion_activity(
            group_id,
            self._motion_room_change_grace_seconds,
        )

        brightness = current_brightness
        is_on = current_is_on
        transient_zero_while_on = (
            has_active_timer
            and is_on
            and isinstance(brightness, (int, float))
            and brightness <= 0.1
        )

        if transient_zero_while_on:
            logger.debug(
                f"Ignoring transient brightness=0 {group_type} update for {group_id} "
                f"while motion timer is active"
            )

        # Calculate what percentage of lights in the group changed brightness
        # (BEFORE updating the snapshot, so we compare against previous state)
        lights_change_percent = self._get_brightness_change_percent(group_id, group_type)
        
        # Now capture and update light brightness snapshot for next comparison
        light_brightness_snapshot = {}
        lights_changed_this_event = set()
        light_ids = group_state.get('lights', [])
        for light_id in light_ids:
            light_state = hue_state_manager.get_light_state(light_id)
            if light_state:
                current_brightness = light_state.get('brightness')
                light_brightness_snapshot[light_id] = current_brightness
                
                # Track which lights changed in this event
                previous = self._room_change_snapshots.get(group_id, {})
                previous_lights = previous.get('light_brightness_snapshot', {})
                previous_brightness = previous_lights.get(light_id)
                if previous_brightness is not None and current_brightness != previous_brightness:
                    lights_changed_this_event.add(light_id)
        
        # Maintain set of recently changed lights
        previous = self._room_change_snapshots.get(group_id, {})
        recently_changed = set(previous.get('lights_changed_recently', []))
        recently_changed.update(lights_changed_this_event)

        self._room_change_snapshots[group_id] = {
            'current_scene_id': current_scene,
            'avg_brightness': current_brightness,
            'is_on': current_is_on,
            'light_brightness_snapshot': light_brightness_snapshot,
            'lights_changed_recently': list(recently_changed),
            'light_snapshot_time': time.time(),
        }
        
        # Scene changes are evaluated in _on_hue_scene_changed where source is known.
        should_cancel_motion_timers = False
        if not scene_changed:
            should_cancel_motion_timers = not (
                has_expected_scene
                or transient_zero_while_on
                or (brightness_only_change and has_recent_motion_activity)
                or (has_active_timer and has_recent_motion_activity)
            )

        # Evaluate brightness-only changes with stricter filtering
        ignore_for_recent_motion = brightness_only_change and has_recent_motion_activity
        # Only ignore for active timer if it's likely the timer's own action:
        # - Few lights changed (SSE noise), OR
        # - Recent motion activity (timer likely dimming)
        ignore_for_active_timer = (
            brightness_only_change 
            and has_active_timer 
            and (lights_change_percent < 50.0 or has_recent_motion_activity)
        )
        ignore_for_small_lights_change = brightness_only_change and lights_change_percent < 50.0
        ignore_for_small_delta = (
            brightness_only_change
            and brightness_delta is not None
            and brightness_delta < self._manual_brightness_cancel_threshold
        )

        logger.debug(
            f"Brightness analysis for {group_id}: delta={f'{brightness_delta:.2f}' if brightness_delta is not None else 'N/A'}%, "
            f"lights_changed={lights_change_percent:.1f}%, has_active_timer={has_active_timer}, "
            f"has_recent_motion={has_recent_motion_activity}, ignore_motion={ignore_for_recent_motion}, "
            f"ignore_active_timer={ignore_for_active_timer}, ignore_small_lights={ignore_for_small_lights_change}, "
            f"ignore_small_delta={ignore_for_small_delta}"
        )

        if ignore_for_active_timer:
            logger.debug(
                f"Ignoring brightness-only {group_type} update for {group_id}: "
                f"motion timer is active (likely from timer's own actions)"
            )
        elif ignore_for_recent_motion:
            logger.debug(
                f"Ignoring brightness-only {group_type} update for {group_id}: "
                f"within {self._motion_room_change_grace_seconds}s of motion activity"
            )
        elif ignore_for_small_lights_change:
            logger.debug(
                f"Ignoring brightness-only {group_type} update for {group_id}: "
                f"only {lights_change_percent:.1f}% of lights changed (likely external noise)"
            )
        elif ignore_for_small_delta:
            logger.debug(
                f"Ignoring minor brightness-only {group_type} update for {group_id}: "
                f"delta={f'{brightness_delta:.2f}' if brightness_delta is not None else 'N/A'}% < {self._manual_brightness_cancel_threshold:.2f}%"
            )

        if should_cancel_motion_timers:
            if ignore_for_active_timer or ignore_for_recent_motion or ignore_for_small_lights_change or ignore_for_small_delta:
                should_cancel_motion_timers = False
            else:
                self._cancel_motion_timers_for_group(group_id)
        
        if not self.network_server:
            return
        
        # Get current scene for this group
        scene_id = group_state.get('current_scene_id')
        
        # Debounce group state changes (0.3s) to avoid spam when multiple lights update
        # This handles: turning on/off, brightness changes, etc.
        with self._timer_lock:
            if group_id not in self._lightstrip_timers:
                self._lightstrip_timers[group_id] = {}
            
            # Cancel ALL existing timers (room and scene) to avoid duplicates
            if 'room' in self._lightstrip_timers[group_id]:
                self._lightstrip_timers[group_id]['room'].cancel()
                logger.debug(f"Cancelled previous room state sync timer for {group_id}")
            if 'scene' in self._lightstrip_timers[group_id]:
                self._lightstrip_timers[group_id]['scene'].cancel()
                logger.debug(f"Cancelled scene sync timer (superseded by room change) for {group_id}")
            
            # Start new debounced timer (0.3 seconds for quick response)
            trace_id = event_inspector.current_trace_id()
            trace_start = event_inspector.current_trace_start()
            if not trace_id:
                trace_id, trace_start = event_inspector.get_recent_group_trace(group_id)
            timer = threading.Timer(0.3, self._sync_lightstrips_for_group, args=(group_id, group_type, scene_id, trace_id, trace_start))
            self._lightstrip_timers[group_id]['room'] = timer
            timer.start()
            logger.debug(f"Started room state sync timer for {group_id} (0.3s delay)")
    
    def _on_hue_scene_changed(self, group_id: str, scene_id: str, 
                             old_scene_id: Optional[str] = None, 
                             source: str = 'unknown', group_type: str = 'room'):
        """Handle Hue scene change - sync lightstrips with debounce.
        
        Args:
            group_id: Room/zone where scene changed
            scene_id: New scene ID
            old_scene_id: Previous scene ID
            source: Source of change
            group_type: 'room' or 'zone'
        """
        if group_type == 'room' and hue_state_manager.get_zone_state(group_id):
            group_type = 'zone'
        logger.info(f"Scene changed in {group_type} {group_id}: {scene_id} (from {source})")

        if source in self._internal_timer_cancel_sources and source != 'sse':
            logger.debug(
                f"Scene source '{source}' is internal HuemixLink trigger; "
                f"cancelling motion timers for {group_type} {group_id}"
            )
            self._cancel_motion_timers_for_group(group_id)
        
        # Check if this scene change was expected from any motion sensor.
        is_expected = False
        motion_scene_reference_ids = set()
        with self._motion_lock:
            current_time = time.time()
            for sensor_mac, state in self._motion_states.items():
                if state.get('target_id') != group_id:
                    continue

                expected_scene = state.get('expected_scene_id')
                if expected_scene:
                    motion_scene_reference_ids.add(expected_scene)

                last_expected_scene = state.get('last_expected_scene_id')
                last_clear = float(state.get('last_expected_clear_time', 0) or 0)
                timer = state.get('after_timer')
                has_active_timer = bool(timer and timer.is_alive())
                if last_expected_scene and (has_active_timer or (current_time - last_clear < self._motion_expected_cooldown_seconds)):
                    motion_scene_reference_ids.add(last_expected_scene)

                if state.get('expected_scene_id') == scene_id and scene_id is not None:
                    state.pop('expected_scene_id', None)
                    state['last_expected_scene_id'] = scene_id
                    state['last_expected_clear_time'] = current_time
                    state['last_motion_activity_time'] = current_time
                    is_expected = True
                    logger.debug(f"Scene change to {scene_id} in {group_id} was expected from motion sensor {sensor_mac}")
                    break

        if not is_expected:
            is_expected = self._is_recent_expected_motion_change(group_id, scene_id=scene_id)

        has_recent_motion_activity = self._group_has_recent_motion_activity(
            group_id,
            self._motion_room_change_grace_seconds,
        )

        # For external SSE updates, cancel when scene diverges from the
        # motion-owned scene reference; otherwise keep skepticism with motion timing.
        should_cancel_for_sse = False
        if source == 'sse':
            if scene_id is not None and motion_scene_reference_ids and scene_id not in motion_scene_reference_ids:
                should_cancel_for_sse = True
                logger.debug(
                    f"SSE scene {scene_id} differs from motion scene references "
                    f"{sorted(motion_scene_reference_ids)} for {group_type} {group_id}; cancelling timer"
                )
            elif not is_expected and not has_recent_motion_activity:
                should_cancel_for_sse = True

        if should_cancel_for_sse:
            self._cancel_motion_timers_for_group(group_id)
        
        # Track manual turn-offs to prevent motion sensors from triggering immediately after
        # (scene_id is None = lights turned off, NOT is_expected = not from motion sensor timer)
        if scene_id is None and not is_expected:
            with self._motion_lock:
                self._group_manual_off_times[group_id] = time.time()
                logger.debug(f"{group_type.capitalize()} {group_id} manually turned off (source: {source})")
        
        # Only sync lightstrips when we get SSE confirmation (actual color change)
        # Skip button/web sources since colors haven't updated yet
        if source != 'sse':
            logger.debug(f"Skipping lightstrip sync for source '{source}', waiting for SSE confirmation")
            return
        
        if not self.network_server:
            logger.warning("NetworkServer not set, cannot sync lightstrips")
            return
        
        # Check if group is turning on/off by looking at scene_id changes
        # Turning on: old_scene_id is None and scene_id is not None
        # Turning off: scene_id is None (regardless of old_scene_id)
        is_turning_off = (scene_id is None)
        is_turning_on = (old_scene_id is None and scene_id is not None)
        
        if is_turning_off or is_turning_on:
            # Cancel any pending timers and sync immediately for on/off transitions
            with self._timer_lock:
                if group_id in self._lightstrip_timers:
                    for timer_type in ['room', 'scene']:
                        if timer_type in self._lightstrip_timers[group_id]:
                            self._lightstrip_timers[group_id][timer_type].cancel()
            
            logger.debug(f"{group_type.capitalize()} {group_id} turning {'off' if is_turning_off else 'on'}, syncing lightstrips immediately")
            trace_id = event_inspector.current_trace_id()
            trace_start = event_inspector.current_trace_start()
            threading.Thread(target=self._sync_lightstrips_for_group, args=(group_id, group_type, scene_id, trace_id, trace_start), daemon=True).start()
        else:
            # Debounced sync for scene changes
            # Cancel existing timer for this group if any
            with self._timer_lock:
                if group_id not in self._lightstrip_timers:
                    self._lightstrip_timers[group_id] = {}
                
                # Cancel ALL existing timers (scene and room) to avoid duplicates
                if 'scene' in self._lightstrip_timers[group_id]:
                    self._lightstrip_timers[group_id]['scene'].cancel()
                    logger.debug(f"Cancelled previous scene sync timer for {group_type} {group_id}")
                if 'room' in self._lightstrip_timers[group_id]:
                    self._lightstrip_timers[group_id]['room'].cancel()
                    logger.debug(f"Cancelled room sync timer (superseded by scene change) for {group_type} {group_id}")
                
                # Start new debounced timer (1.5 seconds)
                trace_id = event_inspector.current_trace_id()
                trace_start = event_inspector.current_trace_start()
                timer = threading.Timer(1.5, self._sync_lightstrips_for_group, args=(group_id, group_type, scene_id, trace_id, trace_start))
                self._lightstrip_timers[group_id]['scene'] = timer
                timer.start()
                logger.debug(f"Started scene sync timer for {group_type} {group_id} (1.5s delay)")
    
    def _sync_lightstrips_for_group(
        self,
        group_id: str,
        group_type: str,
        scene_id: str,
        trace_id: Optional[str] = None,
        trace_start: Optional[float] = None,
    ):
        """Sync lightstrips for a room/zone after debounce delay.
        
        Args:
            group_id: Room/zone ID
            group_type: 'room' or 'zone'
            scene_id: Scene ID
        """
        try:
            # Find lightstrips for this group
            lightstrips = data_manager.read_json(FILE_LIGHTSTRIPS, default=[])
            strips_for_room = [
                strip for strip in lightstrips
                if self._strip_matches_group(strip, group_id, group_type) and strip.get('mac_address')
            ]
            
            if not strips_for_room:
                logger.debug(f"No lightstrips for {group_type} {group_id}")
                return
            
            # Get brightness from group state
            group_state = self._get_group_state(group_id, group_type)
            brightness_pct = group_state.get('avg_brightness', 100.0) if group_state else 100.0
            brightness_val = int(brightness_pct * 2.55)  # Convert 0-100 to 0-255
            
            # Helper function to update a single lightstrip
            parent_trace_id = trace_id or event_inspector.current_trace_id()
            parent_trace_start = trace_start if trace_start is not None else event_inspector.current_trace_start()
            if not parent_trace_id:
                parent_trace_id, parent_trace_start = event_inspector.get_recent_group_trace(group_id)
            group_name = self._resolve_group_name(group_id, group_type)

            def update_single_strip(strip):
                try:
                    light_mac = strip.get('mac_address')
                    strip_name = strip.get('name', light_mac)
                    
                    # Skip lightstrips in preview mode
                    with self._preview_lock:
                        if light_mac in self._preview_mode_lightstrips:
                            logger.debug(f"Skipping lightstrip {strip_name} - in preview mode")
                            event_inspector.emit(
                                'lightstrip',
                                'lightstrip_skipped',
                                f"Skipped lightstrip {strip_name}: preview mode active",
                                outcome='skipped',
                                device_name=strip_name,
                                device_mac=light_mac,
                                device_type='lightstrip',
                                target_name=group_name,
                                target_id=group_id,
                                target_type=group_type,
                                reason='Lightstrip is currently in preview mode',
                                trace_id=parent_trace_id,
                                trace_start=parent_trace_start,
                            )
                            return
                    
                    rgb_data = self._get_lightstrip_colors(strip, scene_id, group_id)
                    if rgb_data is not None:
                        if self.network_server:
                            if parent_trace_id:
                                with event_inspector.trace(parent_trace_id, parent_trace_start):
                                    self.network_server.send_to_light(light_mac, rgb_data, brightness_val)
                            else:
                                self.network_server.send_to_light(light_mac, rgb_data, brightness_val)
                        is_strip_off = (
                            (group_state is not None and not group_state.get('is_on', True))
                            or brightness_val <= 0
                            or (
                                bool(rgb_data)
                                and all(
                                    isinstance(rgb, (list, tuple)) and len(rgb) >= 3 and rgb[0] == 0 and rgb[1] == 0 and rgb[2] == 0
                                    for rgb in rgb_data
                                )
                            )
                        )
                        if is_strip_off:
                            logger.info(f"Turned off lightstrip {strip_name}")
                            event_inspector.emit(
                                'lightstrip',
                                'lightstrip_turned_off',
                                f"Turned off {strip_name}",
                                outcome='executed',
                                device_name=strip_name,
                                device_mac=light_mac,
                                device_type='lightstrip',
                                target_name=group_name,
                                target_id=group_id,
                                target_type=group_type,
                                details={'led_count': len(rgb_data)},
                                trace_id=parent_trace_id,
                                trace_start=parent_trace_start,
                            )
                        else:
                            logger.info(f"Sent colors to lightstrip {strip_name} (brightness: {brightness_pct:.0f}%)")
                            # Sample up to 5 colors for UI swatch preview
                            sample_hex = []
                            if rgb_data:
                                step = max(1, len(rgb_data) // 5)
                                for rgb in rgb_data[::step][:5]:
                                    if isinstance(rgb, (list, tuple)) and len(rgb) >= 3:
                                        sample_hex.append(f"#{int(rgb[0]):02x}{int(rgb[1]):02x}{int(rgb[2]):02x}")
                            event_inspector.emit(
                                'lightstrip',
                                'lightstrip_synced',
                                f"Synced {strip_name} ({brightness_pct:.0f}% brightness, {len(rgb_data)} LEDs)",
                                outcome='executed',
                                device_name=strip_name,
                                device_mac=light_mac,
                                device_type='lightstrip',
                                target_name=group_name,
                                target_id=group_id,
                                target_type=group_type,
                                metrics={'brightness_pct': round(brightness_pct, 1), 'led_count': len(rgb_data)},
                                details={'colors': sample_hex, 'scene_id': scene_id},
                                trace_id=parent_trace_id,
                                trace_start=parent_trace_start,
                            )
                except Exception as e:
                    logger.error(f"Error syncing lightstrip {strip.get('id')}: {e}")
            
            # Update all lightstrips in parallel using threads
            threads = []
            for strip in strips_for_room:
                thread = threading.Thread(target=update_single_strip, args=(strip,), daemon=True)
                thread.start()
                threads.append(thread)
            
            # Wait for all updates to complete (with a reasonable timeout)
            for thread in threads:
                thread.join(timeout=30)  # 30 second max wait per thread
            
            # Clean up timer references (both scene and room timers may exist)
            with self._timer_lock:
                if group_id in self._lightstrip_timers:
                    # Remove completed timers
                    self._lightstrip_timers[group_id] = {
                        k: v for k, v in self._lightstrip_timers[group_id].items()
                        if v.is_alive()
                    }
                    # Remove group entry if no active timers
                    if not self._lightstrip_timers[group_id]:
                        del self._lightstrip_timers[group_id]
                    
        except Exception as e:
            logger.error(f"Error in lightstrip sync for {group_type} {group_id}: {e}")

    def send_current_colors_to_light(self, light_mac: str):
        """Send current scene colors to a light that just came online.
        
        Args:
            light_mac: Light MAC address
        """
        try:
            # Get light configuration
            lights = data_manager.read_json(FILE_LIGHTSTRIPS, default=[])
            light_config = None
            for light in lights:
                if light.get('mac_address') == light_mac:
                    light_config = light
                    break
            
            if not light_config:
                logger.info(f"Light {light_mac} not found in config, skipping color update")
                return
            
            # Get group (room/zone) and check for active scene
            group_id, group_type = self._strip_target(light_config)
            if not group_id:
                logger.info(f"Light {light_mac} has no room/zone assigned, skipping color update")
                return
            
            group_state = self._get_group_state(group_id, group_type)
            if not group_state or not group_state.get('current_scene_id'):
                logger.info(f"{group_type.capitalize()} {group_id} has no active scene, skipping color update for {light_mac}")
                return
            
            # Get colors for current scene
            scene_id = group_state['current_scene_id']
            rgb_data = self._get_lightstrip_colors(light_config, scene_id, group_id)
            brightness_pct = group_state.get('avg_brightness', 100.0) if group_state else 100.0
            brightness_val = int(brightness_pct * 2.55)
            
            if rgb_data:
                # Send to light
                if self.network_server:
                    success = self.network_server.send_to_light(light_mac, rgb_data, brightness_val)
                if success:
                    logger.info(f"✨ Sent current scene colors to {light_mac} (scene: {scene_id})")
                else:
                    logger.warning(f"Failed to send colors to {light_mac}")
            else:
                logger.info(f"No color data computed for {light_mac} (scene: {scene_id}), skipping color update")
            
        except Exception as e:
            logger.error(f"Error sending current colors to {light_mac}: {e}", exc_info=True)
    
    def set_preview_mode(self, light_mac: str, enabled: bool):
        """Enable or disable preview mode for a lightstrip.
        
        When in preview mode, automatic updates are skipped.
        When disabled, the lightstrip is synced to the current scene.
        
        Args:
            light_mac: Lightstrip MAC address
            enabled: True to enable preview mode, False to disable
        """
        with self._preview_lock:
            if enabled:
                self._preview_mode_lightstrips.add(light_mac)
                logger.debug(f"Preview mode ENABLED for {light_mac}")
            else:
                self._preview_mode_lightstrips.discard(light_mac)
                logger.debug(f"Preview mode DISABLED for {light_mac}")
                
                # Sync the lightstrip to current scene colors when exiting preview mode
                if self.network_server:
                    threading.Thread(
                        target=self.send_current_colors_to_light, 
                        args=(light_mac,), 
                        daemon=True
                    ).start()
    
    def is_preview_mode(self, light_mac: str) -> bool:
        """Check if a lightstrip is in preview mode.
        
        Args:
            light_mac: Lightstrip MAC address
            
        Returns:
            True if in preview mode, False otherwise
        """
        with self._preview_lock:
            return light_mac in self._preview_mode_lightstrips
    
    # ===== Color Palette Extraction =====
    
    def _get_hue_light_palette(self, group_id: str, ignore_third_party: bool = False, group_type: str = 'room') -> List[Tuple[int, int, int]]:
        """Get RGB color palette from all lights in a room/zone.
        
        Args:
            group_id: Room/zone ID to get colors from
            ignore_third_party: If True, skip lights not in known Hue gamut list
            group_type: 'room' or 'zone'
            
        Returns:
            List of (r, g, b) tuples representing the group's color palette
        """
        # Get group state
        group_state = self._get_group_state(group_id, group_type)
        if not group_state or not group_state.get('is_on', False):
            return [(0, 0, 0)]
        
        # Get all light states in the group
        light_ids = group_state.get('lights', [])
        if not light_ids:
            return []
        
        # Collect colors from all lights that are on
        xy_colors = []  # List of (x, y, model_id) tuples
        ct_colors = []  # List of ct values
        
        for light_id in light_ids:
            light_state = hue_state_manager.get_light_state(light_id)
            if not light_state or not light_state.get('on'):
                continue
            
            model_id = light_state.get('model_id', None)

            # Check if we should skip third-party lights
            if ignore_third_party:
                known_models = (
                    'LST001', 'LLC010', 'LLC011', 'LLC012', 'LLC005', 'LLC006', 'LLC007', 'LLC013', 'LLC014',
                    'LCT001', 'LCT007', 'LCT002', 'LCT003', 'LLM001', 'LCA005',
                    'LCT010', 'LCT014', 'LCT015', 'LCT016', 'LCT011', 'LLC020', 'LST002', 'LCT012', 'LCL001', 'LCA003', "440400982841", "LTE001", "LTA008", "LTA010"
                )
                if model_id not in known_models:
                    logger.debug(f"Skipping third-party light {light_id} (model: {model_id})")
                    continue
            
            color_mode = light_state.get('color_mode')
            
            # Check if light has xy color
            if color_mode == 'xy' and 'xy' in light_state:
                xy = light_state['xy']
                if 'x' in xy and 'y' in xy:
                    xy_colors.append((xy['x'], xy['y'], model_id))
            
            # Check if light has color temperature
            elif color_mode == 'ct' and 'ct' in light_state:
                ct_colors.append(light_state['ct'])
        
        # Decide which color mode to use based on majority
        use_xy_mode = len(xy_colors) >= len(ct_colors)
        
        # Convert colors to RGB
        rgb_colors = []
        if use_xy_mode and xy_colors:
            # Use XY colors
            for x, y, model_id in xy_colors:
                rgb_dict = color_controller.xy_to_rgb(x, y, model_id)
                rgb_colors.append((rgb_dict['r'], rgb_dict['g'], rgb_dict['b']))
        elif ct_colors:
            # Use CT colors
            for ct in ct_colors:
                r, g, b = color_controller.ct_to_rgb(ct)
                rgb_colors.append((r, g, b))
        
        # Remove duplicates for multi-color mode
        if use_xy_mode and len(rgb_colors) >= 2:
            rgb_colors = list(dict.fromkeys(rgb_colors))
        
        return rgb_colors
    
    def _get_scene_override_colors(self, strip: Dict, scene_id: str) -> Optional[List[Tuple[int, int, int]]]:
        """Get color palette from scene override configuration if present.
        
        Args:
            strip: Lightstrip configuration
            scene_id: Scene ID to check for override
            
        Returns:
            List of (r, g, b) tuples representing the override palette, or None if no override.
            - 'off' type: returns [(0, 0, 0)]
            - 'single_color' type: returns [(r, g, b)]
            - 'multi_color' type: returns list of colors from config
        """
        # Check for scene override
        overrides = strip.get('overrides', {})
        if scene_id not in overrides:
            return None
        
        override = overrides[scene_id]
        override_type = override.get('type')
        
        if override_type == 'off':
            # Return black palette
            return [(0, 0, 0)]
        
        elif override_type == 'single_color':
            # Return single color palette
            color = override.get('color', {})
            r = color.get('r', 255)
            g = color.get('g', 255)
            b = color.get('b', 255)
            return [(r, g, b)]
        
        elif override_type == 'multi_color':
            # Return multi-color palette
            colors = override.get('colors', [])
            if not colors:
                return [(0, 0, 0)]
            
            # Convert to RGB tuples
            result = []
            for color in colors:
                r = color.get('r', 0)
                g = color.get('g', 0)
                b = color.get('b', 0)
                result.append((r, g, b))
            return result
        
        return None
    
    def _generate_strip_colors(self, strip: Dict, rgb_palette: List[Tuple[int, int, int]], num_leds: int) -> List[Tuple[int, int, int]]:
        """Generate strip colors from palette based on strip configuration.
        
        Args:
            strip: Lightstrip configuration
            rgb_palette: Color palette to use (from room lights or override)
            num_leds: Number of LEDs in the strip
            
        Returns:
            List of (r, g, b) tuples for the strip
        """
        if not rgb_palette:
            # No colors available, use warm white
            return [(255, 216, 94)] * num_leds
        
        mac_address = strip.get('mac_address', "")
        single_color = strip.get('single_color', True)
        coverage = strip.get('coverage', 1.5)
        distortion = strip.get('distortion', 0.3)
        
        # If palette has only 1 color, force single-color mode (e.g., overrides)
        if len(rgb_palette) == 1:
            return [rgb_palette[0]] * num_leds
        
        # Multiple colors available
        if single_color:
            # Single color mode - select one color based on seed
            numeric_seed = color_controller._ensure_int_seed(mac_address)
            index = numeric_seed % len(rgb_palette)
            selected_color = rgb_palette[index]
            return [selected_color] * num_leds
        else:
            # Multi-color mode - generate pattern with coverage and distortion
            strip_colors = color_controller.generate_strip(
                palette=rgb_palette,
                num_leds=num_leds,
                seed=mac_address,
                coverage=coverage,
                distortion=distortion
            )
            
            return strip_colors
    
    def _get_lightstrip_colors(self, strip: Dict, scene_id: str, group_id: str) -> Optional[List[Tuple[int, int, int]]]:
        """Get RGB colors for lightstrip based on scene.
        
        This is the main orchestrator that:
        1. Checks for scene overrides first
        2. Falls back to group light colors
        3. Generates the final strip pattern
        
        Args:
            strip: Lightstrip configuration
            scene_id: Scene ID
            group_id: Room/zone ID
            
        Returns:
            List of (r, g, b) tuples or None
        """
        num_leds = strip.get('number_colors', 40)
        ignore_third_party = strip.get('ignore_third_party', False)
        _, group_type = self._strip_target(strip)

        group_state = self._get_group_state(group_id, group_type)
        if not group_state or not group_state.get('is_on', False):
            return self._generate_strip_colors(strip, [(0, 0, 0)], num_leds)
        
        # Step 1: Check for scene override palette
        palette = self._get_scene_override_colors(strip, scene_id)
        if not palette:
            palette = self._get_hue_light_palette(group_id, ignore_third_party, group_type)
            
        return self._generate_strip_colors(strip, palette, num_leds)
    
    def _strip_target(self, strip: Dict) -> Tuple[Optional[str], str]:
        """Extract (target_id, target_type) from a lightstrip config with legacy fallback.
        
        Args:
            strip: Lightstrip configuration
            
        Returns:
            Tuple of (target_id, target_type). target_type defaults to 'room'
            for legacy configs that only have room_id.
        """
        target_id = strip.get('target_id') or strip.get('room_id')
        target_type = strip.get('target_type', 'room')
        if target_type not in ('room', 'zone'):
            target_type = 'room'
        return target_id, target_type
    
    def _strip_matches_group(self, strip: Dict, group_id: str, group_type: str) -> bool:
        """Check if a lightstrip config targets the given room/zone."""
        strip_id, strip_type = self._strip_target(strip)
        return strip_id == group_id and strip_type == group_type

    # ===== Live Event Inspector Helpers =====

    def _resolve_group_name(self, group_id: str, target_type: str = 'room') -> str:
        """Resolve a human-readable room/zone name from cached Hue state."""
        if not group_id:
            return ''
        state = self._get_group_state(group_id, target_type)
        if state and state.get('name'):
            return state['name']
        # Try opposite type as fallback when target_type is unknown
        other = 'zone' if target_type == 'room' else 'room'
        state = self._get_group_state(group_id, other)
        if state and state.get('name'):
            return state['name']
        return group_id

    def _resolve_scene_name(self, scene_id: Optional[str]) -> str:
        """Resolve a human-readable scene name from cached Hue state."""
        if not scene_id:
            return ''
        try:
            scene = hue_state_manager.get_scene_info(scene_id)
            if scene and scene.get('name'):
                return scene['name']
        except Exception:
            pass
        return scene_id

    def get_inspector_state(self) -> Dict:
        """Return a thread-safe snapshot of active timers, cooldowns, and preview lightstrips."""
        now = time.time()

        motion_timers = []
        with self._motion_lock:
            for sensor_mac, state in self._motion_states.items():
                timer = state.get('after_timer')
                if timer and timer.is_alive():
                    expires_at = float(state.get('after_expires_at', 0) or 0)
                    remaining = max(0.0, round(expires_at - now, 1)) if expires_at else None
                    target_id = state.get('target_id')
                    target_type = state.get('target_type', 'room')
                    motion_timers.append({
                        'sensor_mac': sensor_mac,
                        'sensor_name': state.get('sensor_name') or sensor_mac,
                        'target_id': target_id,
                        'target_type': target_type,
                        'target_name': state.get('target_name') or self._resolve_group_name(target_id, target_type),
                        'after_action': state.get('after_action', 'off'),
                        'duration_seconds': state.get('after_duration'),
                        'remaining_seconds': remaining,
                        'expires_at_ms': int(expires_at * 1000) if expires_at else None,
                    })

            manual_off_cooldowns = []
            for group_id, off_time in list(self._group_manual_off_times.items()):
                elapsed = now - off_time
                if elapsed < 10.0:
                    remaining = round(max(0.0, 10.0 - elapsed), 1)
                    manual_off_cooldowns.append({
                        'group_id': group_id,
                        'group_name': self._resolve_group_name(group_id),
                        'remaining_seconds': remaining,
                        'expires_at_ms': int((off_time + 10.0) * 1000),
                    })

        door_timers = []
        with self._door_lock:
            for sensor_mac, state in self._door_states.items():
                timer = state.get('close_timer')
                if timer and timer.is_alive():
                    expires_at = float(state.get('expires_at', 0) or 0)
                    remaining = max(0.0, round(expires_at - now, 1)) if expires_at else None
                    target_id = state.get('target_id')
                    target_type = state.get('target_type', 'room')
                    door_timers.append({
                        'sensor_mac': sensor_mac,
                        'target_id': target_id,
                        'target_type': target_type,
                        'target_name': state.get('target_name') or self._resolve_group_name(target_id, target_type),
                        'action': state.get('door_action', 'off'),
                        'duration_seconds': state.get('delay_seconds'),
                        'remaining_seconds': remaining,
                        'expires_at_ms': int(expires_at * 1000) if expires_at else None,
                    })

        with self._preview_lock:
            preview_lightstrips = sorted(list(self._preview_mode_lightstrips))

        return {
            'motion_timers': motion_timers,
            'door_timers': door_timers,
            'manual_off_cooldowns': manual_off_cooldowns,
            'preview_lightstrips': preview_lightstrips,
        }
