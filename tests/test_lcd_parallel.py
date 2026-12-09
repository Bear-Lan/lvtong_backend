import threading
import unittest
from unittest.mock import Mock

from app.devices.driver_intake_display import DriverIntakeDisplay, DisplayUnavailable


class LcdParallelTests(unittest.TestCase):
    def setUp(self):
        self.display = DriverIntakeDisplay(Mock(), [
            {'ip_address': '192.0.2.1', 'config': {'qrContent': 'test'}},
            {'ip_address': '192.0.2.2'},
        ])

    def test_both_requests_start_before_either_acknowledges(self):
        barrier = threading.Barrier(2)
        calls = []

        def post(url, body):
            calls.append((url, body))
            barrier.wait(timeout=2)

        self.display._post = post
        self.display.play_text('请重新拍照')
        self.assertEqual({url for url, _ in calls}, {
            'http://192.0.2.1:7788/playText', 'http://192.0.2.2:7788/playText'})
        self.assertEqual(len(calls), 2)

    def test_one_failed_screen_does_not_block_other_or_retry(self):
        self.display._post = Mock(side_effect=[DisplayUnavailable('offline'), None])
        with self.assertLogs(level='WARNING'):
            self.display._send(('结果', ''), 10)
        self.assertEqual(self.display._post.call_count, 2)

    def test_both_failures_are_reported(self):
        self.display._post = Mock(side_effect=DisplayUnavailable('offline'))
        with self.assertLogs(level='WARNING'), self.assertRaises(DisplayUnavailable):
            self.display.play_text('请重新拍照')
        self.assertEqual(self.display._post.call_count, 2)


if __name__ == '__main__':
    unittest.main()
