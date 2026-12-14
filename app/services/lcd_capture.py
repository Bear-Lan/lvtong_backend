"""Session-bound completion notifications; no device commands or extra network calls."""
import uuid


def session_id():
    from app.services.inspection_session import get_store
    store = get_store()
    if store is None:
        return None
    snapshot = store.snapshot()
    return snapshot['sessionId'] if snapshot['phase'] == 'detecting' else ''


def is_current(expected):
    return expected is None or bool(expected and session_id() == expected)


def start(key, expected):
    token = uuid.uuid4().hex
    if expected:
        from app.services.inspection_session import record_event
        record_event('lcd_capture_started', {'sessionId': expected, 'key': key, 'token': token})
    return token


def complete(key, reference, expected, token):
    if expected and reference:
        from app.services.inspection_session import record_event
        record_event('lcd_capture_completed', {'sessionId': expected, 'key': key,
                                               'url': reference, 'token': token})
