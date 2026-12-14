"""Completed-only, durable, session-isolated playlist; no hardware I/O."""
import tempfile
import unittest
from pathlib import Path
from sqlalchemy import create_engine

from app.services.inspection_session import InspectionSessionStore


class CompletedQueueTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.engine = create_engine('sqlite:///' + str(Path(self.temp.name) / 'session.db'))
        self.addCleanup(self.engine.dispose)
        self.store = InspectionSessionStore(self.engine, Path(self.temp.name) / 'images')
        self.store.initialize()
        self.store.record('booking_accepted', {'booking': {'vehicle_type': 'large'}})

    def change(self, path, value):
        snap = self.store.snapshot()
        return self.store.patch(snap['sessionId'], snap['revision'], [{'path': path, 'value': value}])

    def event(self, event, key='body:1', token='batch1', url='/api/images/final.jpg', sid=None):
        return self.store.record(event, {'sessionId': sid or self.store.snapshot()['sessionId'],
                                         'key': key, 'token': token, 'url': url})

    def test_live_frames_excluded_and_final_reference_is_frozen(self):
        self.event('lcd_capture_started')
        self.store.record('image_ready', {'imageType': 'body', 'urls': {'1': '/api/images/partial.jpg'}})
        self.assertEqual(self.store.snapshot()['lcdPhotos'], [])
        self.event('lcd_capture_completed')
        self.store.record('image_ready', {'imageType': 'body', 'urls': {'1': '/api/images/new-partial.jpg'}})
        self.assertEqual(self.store.snapshot()['lcdPhotos'][0]['url'], '/api/images/final.jpg')
        restored = InspectionSessionStore(self.engine, self.store.image_root).snapshot()
        self.assertEqual(restored['lcdPhotos'], self.store.snapshot()['lcdPhotos'])

    def test_same_kind_replaced_and_old_batch_ignored(self):
        self.event('lcd_capture_started')
        self.event('lcd_capture_completed')
        self.event('lcd_capture_started', token='batch2')
        self.event('lcd_capture_completed', token='batch2', url='/api/images/new.jpg')
        self.event('lcd_capture_completed', url='/api/images/late.jpg')
        photos = self.store.snapshot()['lcdPhotos']
        self.assertEqual(len(photos), 1)
        self.assertEqual(photos[0]['url'], '/api/images/new.jpg')

    def test_reset_and_submission_reject_late_completions(self):
        sid = self.store.snapshot()['sessionId']
        self.event('lcd_capture_started')
        self.store.record('booking_reset', {})
        self.store.record('booking_accepted', {})
        self.event('lcd_capture_completed', sid=sid)
        self.assertEqual(self.store.snapshot()['lcdPhotos'], [])
        self.event('lcd_capture_started')
        self.store.mark_submitted(self.store.snapshot()['sessionId'], 123)
        self.event('lcd_capture_completed')
        self.assertEqual(self.store.snapshot()['lcdPhotos'], [])

    def test_single_shots_append_replace_and_clear(self):
        self.store.record('image_ready', {'imageType': 'tail', 'url': '/api/images/tail.jpg'})
        self.store.record('image_ready', {'imageType': 'head', 'url': '/api/images/head.jpg'})
        self.change(['captureThumbs', 'tail'], '/api/images/retake.jpg')
        photos = self.store.snapshot()['lcdPhotos']
        self.assertEqual([p['key'] for p in photos], ['tail', 'head'])
        self.assertEqual(photos[0]['url'], '/api/images/retake.jpg')
        self.change(['captureThumbs', 'head'], '')
        self.assertEqual(len(self.store.snapshot()['lcdPhotos']), 1)

    def test_geometry_only_after_finished_and_latest_screenshot(self):
        self.store.record('geometry_status', {'capture': {'state': 'polling'}})
        self.change(['radarCloudImageUrl'], '/api/images/partial-3d.jpg')
        self.assertEqual(self.store.snapshot()['lcdPhotos'], [])
        self.store.record('geometry_status', {'capture': {'state': 'finished'}})
        self.assertEqual(self.store.snapshot()['lcdPhotos'][0]['url'], '/api/images/partial-3d.jpg')
        self.change(['radarCloudImageUrl'], '/api/images/final-3d.jpg')
        self.assertEqual(self.store.snapshot()['lcdPhotos'][0]['url'], '/api/images/final-3d.jpg')

    def test_cannot_upload_playlist_from_browser(self):
        with self.assertRaises(ValueError):
            self.change(['lcdPhotos'], [{'key': 'body:1', 'url': 'partial'}])
