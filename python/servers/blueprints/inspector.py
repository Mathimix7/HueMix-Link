"""Live Event & Automation Inspector blueprint."""
from datetime import datetime, timezone
import json
import logging
import queue
from flask import Blueprint, Response, jsonify, render_template, request, stream_with_context
from services.event_inspector import event_inspector
from services.automation_service import automation_service
from services.config_manager import config_manager

logger = logging.getLogger(__name__)

inspector_bp = Blueprint('inspector', __name__, url_prefix='/inspector')


def _get_live_state():
    """Gather current active timers, cooldowns, and preview state from the automation engine."""
    engine = automation_service.get_engine()
    if engine and hasattr(engine, 'get_inspector_state'):
        state = engine.get_inspector_state()
    else:
        state = {
            'motion_timers': [],
            'door_timers': [],
            'manual_off_cooldowns': [],
            'button_cycles': [],
            'preview_lightstrips': [],
        }

    state['automation_running'] = bool(automation_service.is_initialized() and engine and engine.running)
    state['dev_mode'] = bool(config_manager.get_dev_mode())
    state['server_time'] = datetime.now(timezone.utc).isoformat(timespec='milliseconds').replace('+00:00', 'Z')
    return state


@inspector_bp.route('/')
def inspector_page():
    """Render the Live Event & Automation Inspector page."""
    return render_template('inspector.html')


@inspector_bp.route('/api/events', methods=['GET'])
def api_get_events():
    """Return buffered inspector events (supports incremental polling via after_id)."""
    try:
        after_id = request.args.get('after_id', default=0, type=int) or 0
        limit = request.args.get('limit', default=250, type=int) or 250
        category = request.args.get('category', default=None, type=str)
        outcome = request.args.get('outcome', default=None, type=str)
        search = request.args.get('search', default=None, type=str)

        events, latest_id = event_inspector.get_events(
            after_id=after_id,
            limit=limit,
            category=category,
            outcome=outcome,
            search=search,
        )
        return jsonify({
            'success': True,
            'events': events,
            'latest_id': latest_id,
            'stats': event_inspector.get_stats(),
        })
    except Exception as e:
        logger.error(f"Error fetching inspector events: {e}", exc_info=True)
        return jsonify({'success': False, 'error': str(e)}), 500


@inspector_bp.route('/api/state', methods=['GET'])
def api_get_state():
    """Return active timers, cooldowns, preview lightstrips, and stats."""
    try:
        return jsonify({
            'success': True,
            'state': _get_live_state(),
            'stats': event_inspector.get_stats(),
        })
    except Exception as e:
        logger.error(f"Error fetching inspector state: {e}", exc_info=True)
        return jsonify({'success': False, 'error': str(e)}), 500


@inspector_bp.route('/api/stream', methods=['GET'])
def api_stream_events():
    """Server-Sent Events (SSE) stream of live inspector events."""
    client_id = (request.args.get('client_id', default='', type=str) or '').strip()[:64] or None
    sub = event_inspector.subscribe(client_id=client_id)
    if sub is None:
        return jsonify({
            'success': False,
            'error': 'Max SSE clients reached; fall back to polling',
        }), 429

    sub_id, sub_queue = sub
    after_id = request.args.get('after_id', default=0, type=int) or 0

    def generate():
        try:
            # Initial handshake comment + catch-up events if after_id provided
            yield ": connected\n\n"
            last_sent_id = after_id
            if after_id > 0:
                backlog, _ = event_inspector.get_events(after_id=after_id, limit=200)
                for ev in backlog:
                    last_sent_id = max(last_sent_id, ev['id'])
                    yield f"id: {ev['id']}\nevent: inspector\ndata: {json.dumps(ev)}\n\n"

            while True:
                try:
                    ev = sub_queue.get(timeout=5.0)
                    if ev is None:
                        # Explicit disconnect beacon or replacement — exit immediately
                        break
                    if ev['id'] <= last_sent_id:
                        continue
                    last_sent_id = ev['id']
                    yield f"id: {ev['id']}\nevent: inspector\ndata: {json.dumps(ev)}\n\n"
                except queue.Empty:
                    # Short keepalive so abandoned sockets are detected quickly
                    yield ": keepalive\n\n"
        except GeneratorExit:
            pass
        finally:
            event_inspector.unsubscribe(sub_id)

    headers = {
        'Cache-Control': 'no-cache',
        'X-Accel-Buffering': 'no',
    }
    return Response(
        stream_with_context(generate()),
        mimetype='text/event-stream',
        headers=headers,
    )


@inspector_bp.route('/api/stream/disconnect', methods=['POST'])
def api_disconnect_stream():
    """Immediately close an SSE stream when a browser tab refreshes or closes."""
    client_id = (request.args.get('client_id', default='', type=str) or '').strip()[:64]
    if not client_id and request.is_json:
        body = request.get_json(silent=True) or {}
        client_id = str(body.get('client_id') or '').strip()[:64]
    disconnected = event_inspector.unsubscribe(client_id) if client_id else False
    return jsonify({'success': True, 'disconnected': disconnected})


@inspector_bp.route('/api/clear', methods=['POST'])
def api_clear_events():
    """Clear the inspector event ring buffer."""
    try:
        event_inspector.clear()
        return jsonify({
            'success': True,
            'stats': event_inspector.get_stats(),
        })
    except Exception as e:
        logger.error(f"Error clearing inspector events: {e}", exc_info=True)
        return jsonify({'success': False, 'error': str(e)}), 500


@inspector_bp.route('/api/export', methods=['GET'])
def api_export_snapshot():
    """Download a JSON snapshot of buffered events, active state, and stats."""
    try:
        events, latest_id = event_inspector.get_events(after_id=0, limit=1000)
        payload = {
            'exported_at': datetime.now(timezone.utc).isoformat(timespec='seconds').replace('+00:00', 'Z'),
            'latest_id': latest_id,
            'stats': event_inspector.get_stats(),
            'active_state': _get_live_state(),
            'events': events,
        }
        timestamp = datetime.now(timezone.utc).strftime('%Y%m%d-%H%M%S')
        filename = f"huemixlink-inspector-{timestamp}.json"
        return Response(
            json.dumps(payload, indent=2),
            mimetype='application/json',
            headers={'Content-Disposition': f'attachment; filename="{filename}"'},
        )
    except Exception as e:
        logger.error(f"Error exporting inspector snapshot: {e}", exc_info=True)
        return jsonify({'success': False, 'error': str(e)}), 500
