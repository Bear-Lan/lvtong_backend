"""周界左AI流：不访问现场服务，不发送设备指令。"""
import unittest
from unittest.mock import Mock, patch

from flask import Flask
import requests

from app.api.device import device_api
from app.extensions.auth import create_token
from app.services import perimeter_video as video, system_config


class PerimeterVideoTests(unittest.TestCase):
    def setUp(self):
        system_config.configure_for_test({'middleware.PERIMETER_LEFT_BASE_URL': 'http://192.168.188.151:8765'})
        self.addCleanup(system_config.configure_for_test)
        self.response = Mock(status_code=200, headers={'Content-Type': 'multipart/x-mixed-replace; boundary="frame"'})
        self.response.iter_content.return_value = iter([b'--frame\r\n', b'jpeg-frame'])
        self.session = Mock()
        self.session.get.return_value = self.response
        patcher = patch.object(video, '_session', return_value=self.session)
        patcher.start(); self.addCleanup(patcher.stop)
        net = patch('socket.socket', side_effect=AssertionError('禁止真实网络'))
        net.start(); self.addCleanup(net.stop)
        app = Flask(__name__); app.register_blueprint(device_api)
        self.client = app.test_client()
        self.headers = {'Authorization': 'Bearer ' + create_token({'username': 'tester'})}

    def test_authentication_required_and_token_not_in_url(self):
        result = self.client.get('/api/device/perimeter/left/stream?token=invalid')
        self.assertEqual(result.status_code, 401)
        self.session.get.assert_not_called()

    def test_only_fixed_left_stream_is_exposed(self):
        for path in ('right/stream', 'left/status', 'config'):
            self.assertEqual(self.client.get('/api/device/perimeter/' + path, headers=self.headers).status_code, 404)
        self.session.get.assert_not_called()

    def test_proxy_keeps_multipart_bytes_headers_and_closes(self):
        result = self.client.get('/api/device/perimeter/left/stream?url=http://other/', headers=self.headers)
        self.assertEqual(result.status_code, 200)
        self.assertEqual(result.headers['Content-Type'], 'multipart/x-mixed-replace; boundary="frame"')
        self.assertEqual(result.headers['Cache-Control'], 'no-store')
        self.assertEqual(result.headers['X-Accel-Buffering'], 'no')
        self.assertEqual(result.data, b'--frame\r\njpeg-frame')
        result.close()
        self.session.get.assert_called_once_with('http://192.168.188.151:8765/stream.mjpg',
                                                 stream=True, timeout=(2, 8), allow_redirects=False)
        self.response.close.assert_called_once()
        self.session.close.assert_called_once()

    def test_early_client_disconnect_closes_upstream(self):
        result = self.client.get('/api/device/perimeter/left/stream', headers=self.headers, buffered=False)
        result.close()
        self.response.close.assert_called_once()
        self.session.close.assert_called_once()

    def test_http_error_redirect_and_invalid_multipart_fail_closed(self):
        for status, content_type in ((302, 'multipart/x-mixed-replace; boundary=f'),
                                     (500, 'text/html'), (200, 'text/html'),
                                     (200, 'multipart/x-mixed-replace'),
                                     (200, 'multipart/x-mixed-replace; boundary=""'),
                                     (200, 'multipart/x-mixed-replace; boundary=f\r\nx:y')):
            with self.subTest(status=status, content_type=content_type):
                self.response.reset_mock(); self.session.reset_mock()
                self.response.status_code = status
                self.response.headers = {'Content-Type': content_type}
                result = self.client.get('/api/device/perimeter/left/stream', headers=self.headers)
                self.assertEqual(result.status_code, 503)
                self.response.close.assert_called_once()
                self.session.close.assert_called_once()

    def test_connect_timeout_returns_error_and_releases_session(self):
        self.session.get.side_effect = requests.ConnectTimeout()
        result = self.client.get('/api/device/perimeter/left/stream', headers=self.headers)
        self.assertEqual(result.status_code, 503)
        self.session.close.assert_called_once()

    def test_midstream_timeout_releases_upstream(self):
        def broken():
            yield b'frame'
            raise requests.ReadTimeout()
        self.response.iter_content.return_value = broken()
        _, stream, close = video.open_stream()
        self.assertEqual(list(stream), [b'frame'])
        close()
        self.response.close.assert_called_once()
        self.session.close.assert_called_once()

    def test_empty_or_invalid_configuration_does_not_connect(self):
        for base in ('', 'ftp://localhost', 'http://user:pass@host', 'http://host/path',
                     'http://host/?x=1', 'http://host/#x', 'http://host:65536', 'http://host/\n'):
            with self.subTest(base=base):
                system_config.configure_for_test({'middleware.PERIMETER_LEFT_BASE_URL': base})
                self.assertEqual(self.client.get('/api/device/perimeter/left/stream', headers=self.headers).status_code, 503)
        self.session.get.assert_not_called()

    def test_configuration_is_persistable_and_validated(self):
        baseline = system_config.defaults()
        key = 'middleware.PERIMETER_LEFT_BASE_URL'
        system_config.validate(key, 'http://192.168.188.151:8765/', baseline)
        self.assertEqual(video.validate_base('http://192.168.188.151:8765/'), 'http://192.168.188.151:8765')
        with self.assertRaises(ValueError):
            system_config.validate(key, 'http://host/stream.mjpg', baseline)


if __name__ == '__main__':
    unittest.main()
