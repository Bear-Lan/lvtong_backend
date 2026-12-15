import base64
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from app.devices.driver_intake_display import DriverIntakeDisplay
from app.devices.lcd_photos import inspection_photos, lcd_image, put_completed_photo


class PresentationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.store = Mock(image_root=Path(self.temp.name))
        self.snapshot = {'sessionId': 'first', 'phase': 'detecting',
                         'booking': {'vehicle_type': 'large'},
                         'draft': {'captureThumbs': {'head': '/api/images/head.jpg',
                                                     'tail': '/api/images/tail.jpg'}}}
        self.store.snapshot.side_effect = lambda: self.snapshot
        for key in ('head', 'tail'):
            put_completed_photo(self.snapshot, key, self.snapshot['draft']['captureThumbs'][key])
        self.display = DriverIntakeDisplay(self.store, [
            {'ip_address': '192.0.2.133', 'config': {'qrContent': 'fixed-qr'}},
            {'ip_address': '192.0.2.134'},
        ])
        self.display._post = Mock()

    def test_large_small_roles_and_rotation(self):
        with patch('app.devices.driver_intake_display.lcd_image', side_effect=lambda ref, root: ref):
            self.display.refresh()
            qr, photo = self.display._post.call_args_list
            self.assertIn('.134:', qr.args[0])
            self.assertEqual(qr.args[1]['info']['qrcode'], 'fixed-qr')
            self.assertIn('.133:', photo.args[0])
            self.assertEqual(photo.args[1]['info']['line1'], '车头照片')
            self.assertEqual(photo.args[1]['info']['line2'], '绿通快检查验结果')
            self.display._next_refresh = 0
            self.display.refresh()
            self.assertEqual(self.display._post.call_args.args[1]['info']['line1'], '车尾照片')
            self.snapshot['booking']['vehicle_type'] = 'small'
            self.display._post.reset_mock()
            self.display.refresh()
            qr, photo = self.display._post.call_args_list
            self.assertIn('.133:', qr.args[0])
            self.assertIn('.134:', photo.args[0])

    def test_result_role_is_captured_before_reset(self):
        pending = []
        self.display._background = lambda op, *args: pending.append((op, args))
        self.display.after_submission(1, image='result-image')
        self.snapshot = {'phase': 'idle', 'booking': {}, 'draft': {}}
        op, args = pending.pop()
        op(*args)
        self.assertEqual(len(self.display._post.call_args_list), 3)
        self.assertIn('.134:', self.display._post.call_args_list[0].args[0])
        self.assertCountEqual([c.args[0] for c in self.display._post.call_args_list[1:]],
            ['http://192.0.2.133:7788/playText', 'http://192.0.2.134:7788/playText'])
        self.assertEqual(self.display._post.call_args_list[0].args[1]['info']['qrcode'], 'result-image')
        self.display._post.reset_mock()
        self.display.refresh()
        self.display._post.assert_not_called()  # Reset cannot overwrite the held result.

    def test_new_session_drops_old_photos_and_idle_restores_qr(self):
        with patch('app.devices.driver_intake_display.lcd_image', return_value='image'):
            self.display.refresh()
        self.snapshot = {'sessionId': 'second', 'phase': 'detecting',
                         'booking': {'vehicle_type': 'small'}, 'draft': {}}
        self.display.refresh()
        self.assertFalse(self.display._photo_cache)
        self.assertEqual(self.display._post.call_args.args[1]['info']['qrcode'], '')
        self.snapshot['phase'] = 'idle'
        self.display._post.reset_mock()
        self.display.refresh()
        self.assertEqual(len(self.display._post.call_args_list), 2)
        for call in self.display._post.call_args_list:
            self.assertEqual(call.args[1]['info']['qrcode'], 'fixed-qr')

    def test_missing_photo_is_skipped(self):
        with patch('app.devices.driver_intake_display.lcd_image', side_effect=[ValueError('missing'), 'tail']):
            self.display.refresh()
        self.assertEqual(self.display._post.call_args.args[1]['info']['line1'], '车尾照片')

    def test_offline_qr_screen_does_not_stop_carousel(self):
        from app.devices.driver_intake_display import DisplayUnavailable
        def post(url, body):
            if '.134:' in url:
                raise DisplayUnavailable('offline')
        self.display._post.side_effect = post
        with patch('app.devices.driver_intake_display.lcd_image', return_value='head'):
            self.display.refresh()
        self.assertIn('.133:', self.display._post.call_args.args[0])

    def test_session_reset_during_image_conversion_discards_old_photo(self):
        def encode(*args):
            self.snapshot = {'sessionId': 'next', 'phase': 'idle', 'draft': {}}
            return 'old-image'
        with patch('app.devices.driver_intake_display.lcd_image', side_effect=encode):
            self.display.refresh()
        self.assertEqual(self.display._post.call_count, 1)  # QR only, never old vehicle's photo.

    def test_photo_sources_cover_all_requested_categories(self):
        self.snapshot['draft'].update(panelImages={'body': {'1': 'body'},
            'transparent': {'1': 'xray200', '2': 'xray160'}},
            radarCloudImageUrl='3d', captureThumbs={'head': 'head', 'tail': 'tail', 'top': 'top'})
        self.snapshot['lcdPhotos'] = []
        for key, ref in [('head', 'head'), ('tail', 'tail'), ('body:1', 'body'), ('top', 'top'),
                         ('geometry:3d', '3d'), ('transparent:1', 'xray200'), ('transparent:2', 'xray160')]:
            put_completed_photo(self.snapshot, key, ref)
        self.assertEqual([ref for _, ref in inspection_photos(self.snapshot)],
                         ['head', 'tail', 'body', 'top', '3d', 'xray200', 'xray160'])

    def test_progressive_draft_does_not_enter_playlist(self):
        self.snapshot['lcdPhotos'] = []
        self.snapshot['draft']['panelImages'] = {'body': {'1': 'partial'}, 'transparent': {'1': 'partial'}}
        self.assertEqual(inspection_photos(self.snapshot), [])

    def test_queued_old_result_cannot_overwrite_new_detection(self):
        pending = []
        self.display._background = lambda op, *args: pending.append((op, args))
        self.display.after_submission(0)
        self.snapshot['sessionId'] = 'next'
        op, args = pending.pop()
        op(*args)
        self.display._post.assert_not_called()

    def test_new_detection_interrupts_previous_result_timer(self):
        self.display._background = lambda op, *args: op(*args)
        self.display.after_submission(0)
        self.snapshot = {'sessionId': 'next', 'phase': 'detecting',
                         'booking': {'vehicle_type': 'small'}, 'draft': {}}
        self.display._post.reset_mock()
        self.display.refresh()
        self.assertEqual(self.display._post.call_count, 2)
        self.assertIn('.133:', self.display._post.call_args_list[0].args[0])

    def test_retake_after_submission_cannot_overwrite_result(self):
        self.snapshot['phase'] = 'submitted'
        with self.assertRaises(ValueError):
            self.display.request_retake('license_main')
        self.display._post.assert_not_called()

    def test_insertion_replacement_and_removal_preserve_rotation(self):
        with patch('app.devices.driver_intake_display.lcd_image', side_effect=lambda ref, root: ref):
            self.display.refresh()  # head
            put_completed_photo(self.snapshot, 'top', 'top')
            put_completed_photo(self.snapshot, 'head', 'new-head')
            self.display._next_refresh = 0
            self.display.refresh()  # tail, not repeated head
            self.assertEqual(self.display._post.call_args.args[1]['info']['line1'], '车尾照片')
            put_completed_photo(self.snapshot, 'head', '')
            self.display._next_refresh = 0
            self.display.refresh()  # top
            self.assertEqual(self.display._post.call_args.args[1]['info']['line1'], '车顶照片')

    def test_slow_display_gets_five_seconds_after_acknowledgment(self):
        clock = [100.0]
        def slow_post(url, body):
            clock[0] += 2
        self.display._post.side_effect = slow_post
        with patch('app.devices.driver_intake_display.time.monotonic', side_effect=lambda: clock[0]), \
             patch('app.devices.driver_intake_display.lcd_image', return_value='photo'):
            self.display.refresh()
        self.assertEqual(self.display._next_refresh, clock[0] + 5)

    def test_loader_encodes_local_image_and_rejects_path_escape(self):
        import cv2
        import numpy as np
        ok, raw = cv2.imencode('.png', np.zeros((20, 30, 3), dtype=np.uint8))
        self.assertTrue(ok)
        (self.store.image_root / 'head.png').write_bytes(raw.tobytes())
        encoded = lcd_image('/api/images/head.png', self.store.image_root)
        self.assertTrue(base64.b64decode(encoded).startswith(b'\xff\xd8'))
        for ref in ('/api/images/../outside.jpg', '/api/image?path=/etc/passwd', 'https://example.com/photo.jpg'):
            with self.assertRaises(ValueError):
                lcd_image(ref, self.store.image_root)


if __name__ == '__main__':
    unittest.main()
