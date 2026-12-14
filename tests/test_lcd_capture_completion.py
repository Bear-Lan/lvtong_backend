"""Actual body/X-ray poll -> session completion queue, without network or device commands."""
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import cv2
import numpy as np
from requests import Response
from sqlalchemy import create_engine
from app.services import body_camera_fetch as body, progressive_image_fetch as xray
from app.services.inspection_session import InspectionSessionStore


def response(raw, finish=False, status=200):
    value = Response()
    value.status_code = status
    value._content = raw
    if finish:
        value.headers['Capture-Finish'] = 'true'
    return value


class CaptureCompletionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.engine = create_engine('sqlite:///' + str(Path(self.temp.name) / 'session.db'))
        self.addCleanup(self.engine.dispose)
        self.store = InspectionSessionStore(self.engine, Path(self.temp.name) / 'images')
        self.store.initialize()
        self.store.record('booking_accepted', {})
        self.jpeg = cv2.imencode('.jpg', np.zeros((20, 30, 3), dtype=np.uint8))[1].tobytes()
        self.jpeg2 = cv2.imencode('.jpg', np.full((20, 30, 3), 255, dtype=np.uint8))[1].tobytes()
        for item in (patch('app.services.inspection_session.get_store', return_value=self.store),
                     patch('app.services.inspection_session.record_event', side_effect=self.store.record),
                     patch('app.websocket.handler.push_image_ready_group', side_effect=self.frame),
                     patch.object(body, 'ensure_capture_allowed', return_value=1),
                     patch.object(xray, '_panel_push_allowed', return_value=True),
                     patch('socket.socket', side_effect=AssertionError('network forbidden'))):
            item.start()
            self.addCleanup(item.stop)

    def frame(self, kind, urls, **kwargs):
        self.store.record('image_ready', {'imageType': kind, 'urls': urls,
                                         'sessionId': kwargs.get('session_id')})

    def poll(self, kind, responses, times=(0, 0, 0, 181)):
        if kind == 'body':
            fetcher = object.__new__(body.BodyCameraFetcher)
            fetcher._stop = threading.Event()
            module, getter, sender = body, 'app.services.middleware_http.middleware_get', 'app.services.body_camera_fetch._send_camcap'
            run = fetcher._poll_images
        else:
            fetcher = object.__new__(xray.ProgressivePanelFetcher)
            fetcher._stop_flag = threading.Event()
            module, getter, sender = xray, 'app.services.progressive_image_fetch.middleware_get', 'app.devices.xray.send_xray_capture'
            run = lambda: fetcher._poll_x200('http://test/xray/image')
        fetcher._frame_count = 0
        clock = SimpleNamespace(monotonic=Mock(side_effect=times))
        with patch.object(module, 'time', clock), patch(getter, side_effect=responses), patch(sender) as send:
            run()
            return send.call_count

    def test_only_last_image_at_successful_end_enters_playlist(self):
        for kind, key in (('body', 'body:1'), ('xray', 'transparent:1')):
            with self.subTest(kind=kind):
                self.store.record('booking_reset', {})
                self.store.record('booking_accepted', {})
                pending = [response(self.jpeg), response(self.jpeg2, finish=True)]
                def get(*args, **kwargs):
                    self.assertEqual(self.store.snapshot()['lcdPhotos'], [])
                    return pending.pop(0)
                self.assertEqual(self.poll(kind, get), 0)
                photos = self.store.snapshot()['lcdPhotos']
                self.assertEqual(len(photos), 1)
                self.assertEqual(photos[0]['key'], key)
                stored = self.store.image_root / photos[0]['url'].split('/api/images/', 1)[1]
                self.assertEqual(stored.read_bytes(), self.jpeg2)

    def test_json_completion_uses_last_valid_image(self):
        self.assertEqual(self.poll('body', [response(self.jpeg), response(b'{}')]), 0)
        self.assertEqual(len(self.store.snapshot()['lcdPhotos']), 1)

    def test_timeout_never_promotes_partial_image(self):
        self.assertEqual(self.poll('xray', [response(self.jpeg)], times=(0, 0, 181)), 1)
        self.assertEqual(self.store.snapshot()['lcdPhotos'], [])

    def test_http_error_json_never_promotes_partial_image(self):
        self.poll('body', [response(self.jpeg), response(b'{"error":"failed"}', status=500)])
        self.assertEqual(self.store.snapshot()['lcdPhotos'], [])

    def test_no_image_completion_never_adds_empty_slot(self):
        self.poll('body', [response(b'{}')])
        self.assertEqual(self.store.snapshot()['lcdPhotos'], [])

    def test_old_inflight_body_and_xray_cannot_enter_next_vehicle_or_stop_it(self):
        for kind in ('body', 'xray'):
            with self.subTest(kind=kind):
                def get(*args, **kwargs):
                    self.store.record('booking_reset', {})
                    self.store.record('booking_accepted', {})
                    return response(self.jpeg, finish=True)
                self.assertEqual(self.poll(kind, get), 0)
                snapshot = self.store.snapshot()
                self.assertEqual(snapshot['lcdPhotos'], [])
                self.assertEqual(snapshot['draft'], {})


if __name__ == '__main__':
    unittest.main()
