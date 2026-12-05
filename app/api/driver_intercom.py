"""Pad controls for the driver LCD intercom."""
from flask import Blueprint, current_app, jsonify, request

from app.devices.driver_intercom import IntercomError
from app.extensions.auth import login_required


intercom_api = Blueprint('driver_intercom', __name__, url_prefix='/api/driver-intercom')
board_events_api = Blueprint('driver_board_events', __name__, url_prefix='/api/v1')


def board_source():
    source = request.remote_addr
    if source in ('127.0.0.1', '::1'):
        source = request.headers.get('X-Real-IP', source)
    return source


@board_events_api.post('/heartbeat')
def heartbeat():
    try:
        current_app.extensions['driver_intercom'].http_heartbeat(board_source(), request.get_json(silent=True))
    except IntercomError as exc:
        return jsonify(code=exc.status, msg=str(exc), data={}), exc.status
    return jsonify(code=0, msg='success', data={})


@board_events_api.post('/getLicense')
def device_license():
    try:
        data = current_app.extensions['driver_intercom'].device_license(board_source(), request.get_json(silent=True))
    except IntercomError as exc:
        return jsonify(code=exc.status, msg=str(exc), data={}), exc.status
    response = jsonify(code=0, msg='success', data=data)
    response.headers['Cache-Control'] = 'no-store'
    return response


@board_events_api.post('/help')
@board_events_api.post('/helpEvent')
def help_event():
    service = current_app.extensions['driver_intercom']
    try:
        service.http_help(board_source(), request.get_json(silent=True))
    except IntercomError as exc:
        return jsonify(code=exc.status, msg=str(exc), data={}), exc.status
    return jsonify(code=0, msg='success', data={})


@intercom_api.route('', methods=['GET', 'POST'])
@login_required
def intercom():
    service = current_app.extensions['driver_intercom']
    client_id = request.headers.get('X-Inspection-Client', '')
    if not client_id or len(client_id) > 128:
        return jsonify(code=400, message='识别终端失败', data=None), 400
    owner = (request.gc_user['username'], client_id)
    if request.method == 'GET':
        return jsonify(code=0, message='success', data=service.status(owner))
    body = request.get_json(silent=True)
    action = body.get('action') if isinstance(body, dict) else None
    call_id = body.get('callId') if isinstance(body, dict) else None
    if action not in ('dial', 'answer', 'connect', 'active', 'end') or (
            action != 'dial' and (not isinstance(call_id, str) or len(call_id) != 32)):
        return jsonify(code=400, message='主板对讲操作无效', data=None), 400
    if not service.enabled:
        return jsonify(code=503, message='主板对讲尚未配置', data=None), 503
    try:
        if action in ('dial', 'answer'):
            result = service.prepare(owner, call_id if action == 'answer' else None)
            response = jsonify(code=0, message='success', data=result)
            response.headers['Cache-Control'] = 'no-store'
            return response
        if action == 'connect':
            service.connect(owner, call_id)
        elif action == 'active':
            service.media_connected(owner, call_id)
        else:
            service.end(owner, call_id)
    except IntercomError as exc:
        return jsonify(code=exc.status, message=str(exc), data=None), exc.status
    return jsonify(code=0, message='success', data=service.status(owner))
