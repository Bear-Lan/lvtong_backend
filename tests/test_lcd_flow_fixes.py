import copy
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from sqlalchemy import create_engine, text
from app.devices.driver_intake_display import DriverIntakeDisplay, DisplayUnavailable, PROMPTS
from app.devices.lcd_photos import put_completed_photo
from tools.update_driver_lcd_flow import update_flow, DEVICE_IDS


class LcdFlowTests(unittest.TestCase):
    def setUp(self):
        self.snapshot = {'sessionId': 'one', 'phase': 'detecting', 'booking': {'vehicle_type': 'large'}, 'lcdPhotos': []}
        self.store = Mock(image_root=Path('.'))
        self.store.snapshot.side_effect = lambda: copy.deepcopy(self.snapshot)
        self.display = DriverIntakeDisplay(self.store, [
            {'ip_address': '192.0.2.1', 'config': {'qrContent': 'qr', 'defaultLines': ['已改文案', '保留']}},
            {'ip_address': '192.0.2.2'}])
        self.display._post = Mock()
        self.display._background = lambda fn, *args: fn(*args)
        self.network = patch('socket.socket', side_effect=AssertionError('no device access'))
        self.network.start(); self.addCleanup(self.network.stop)

    def test_same_xray_label_does_not_break_rotation_or_skip_later_photos(self):
        for key in ('transparent:1', 'transparent:2', 'transparent:3', 'top'):
            put_completed_photo(self.snapshot, key, key)
        shown = []
        with patch('app.devices.driver_intake_display.lcd_image', side_effect=lambda ref, root: ref):
            for _ in range(5):
                self.display._next_refresh = 0
                self.display.refresh()
                info = self.display._post.call_args.args[1]['info']
                shown.append((info['line1'], info['qrcode']))
        self.assertEqual([ref for _, ref in shown], ['transparent:1', 'transparent:2', 'transparent:3', 'top', 'transparent:1'])
        self.assertTrue(all(name == '透视影像' for name, ref in shown if ref.startswith('transparent')))

    def test_both_screens_hold_through_reset_and_booking_until_next_acceptance(self):
        clock = [100.0]
        with patch('app.devices.driver_intake_display.time.monotonic', side_effect=lambda: clock[0]), \
             patch('app.devices.driver_intake_display.lcd_image', return_value='head-image'):
            put_completed_photo(self.snapshot, 'head', 'head')
            self.display.refresh()
            self.display._post.reset_mock()
            self.snapshot['phase'] = 'submitted'
            self.display.after_submission(0, image='final-result')
            frames = {c.args[0]: c.args[1] for c in self.display._post.call_args_list if c.args[0].endswith('/display')}
            self.assertEqual(frames['http://192.0.2.1:7788/display']['info']['qrcode'], 'head-image')
            self.assertEqual(frames['http://192.0.2.2:7788/display']['info']['qrcode'], 'final-result')
            self.assertTrue(all(b['info']['timeout'] == 86400 for b in frames.values()))
            self.display._post.reset_mock()
            for phase in ('idle', 'booking'):
                self.snapshot.update(phase=phase, sessionId='two')
                clock[0] += 1000
                self.display.refresh()
                self.display._post.assert_not_called()
            clock[0] = 50000
            self.display.refresh()
            self.assertEqual({c.args[0]: c.args[1]['info'] for c in self.display._post.call_args_list},
                             {url: body['info'] for url, body in frames.items()})
            self.display._post.reset_mock()
            self.snapshot.update(phase='detecting', lcdPhotos=[], booking={'vehicle_type': 'small'})
            self.display.refresh()
            self.assertFalse(self.display._holding_result)
            self.assertTrue(all(c.args[0].endswith('/display') for c in self.display._post.call_args_list))
            self.assertEqual(self.display._post.call_args_list[0].args[1]['info']['line1'], '已改文案')

    def test_display_failure_does_not_suppress_voice_and_display_retry_does_not_repeat_voice(self):
        failed = [True]
        def post(url, body):
            if failed[0] and url.endswith('/display'):
                raise DisplayUnavailable('offline')
        self.display._post.side_effect = post
        with patch('app.devices.driver_intake_display.time.monotonic', return_value=100):
            with self.assertLogs(level='WARNING'):
                self.display.after_submission(0, image='result')
        voice = [c for c in self.display._post.call_args_list if c.args[0].endswith('/playText')]
        self.assertEqual(len(voice), 2)
        self.assertTrue(all(c.args[1]['soundText'] == '检验合格，请通行' for c in voice))
        failed[0] = False
        self.display._post.reset_mock()
        with patch('app.devices.driver_intake_display.time.monotonic', return_value=106):
            self.display.refresh()
        self.assertEqual(self.display._post.call_count, 1)
        self.assertTrue(self.display._post.call_args.args[0].endswith('/display'))

    def test_roof_capture_handles_crossing_five_meters_without_exact_five_meter_frame(self):
        from app.services.scheduler import DistanceScheduler
        with patch.object(DistanceScheduler, '_instance', None):
            scheduler = DistanceScheduler()
            scheduler.load_configuration_from_json(json.loads((Path(__file__).parents[1] / 'config/scheduler_config.json').read_text(encoding='utf8')))
            top = next(t for t in scheduler._distance_thresholds if t.id == 'auto_capture_top')
            self.assertNotIn(top, scheduler._matching_thresholds(5.1))
            self.assertIn(top, scheduler._matching_thresholds(4.8))
            self.assertNotIn(top, scheduler._matching_thresholds(0))

    def test_next_acceptance_during_slow_result_send_suppresses_old_voice(self):
        def sent(url, body):
            self.snapshot.update(sessionId='next', phase='detecting')
        self.display._post.side_effect = sent
        self.display.after_submission(0, image='old')
        self.assertEqual(self.display._post.call_count, 1)
        self.assertTrue(self.display._post.call_args.args[0].endswith('/display'))


class FlowConfigTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.engine = create_engine('sqlite:///' + str(Path(self.tmp.name) / 'db.sqlite'))
        self.addCleanup(self.engine.dispose)
        self.cfg = {'defaultLines': ['现场已改16', '不能覆盖'], 'httpPort': 7799,
                    'qrContent': 'keep', 'voicePrompts': {'1': 'old', '5': 'keep'}}
        self.workflow = {'lcdArrivalDistanceMeters': 10, 'other': 'keep', 'thresholds': [
            {'id': 'auto_capture_top', 'minDistance': 20, 'maxDistance': 22.5, 'deviceActions': {'camera': {'action': 'capture'}}},
            {'id': 'gate_close_scan', 'minDistance': 25, 'maxDistance': 27}], 'plcStateRules': []}
        self.backup = Path(self.tmp.name) / 'backup'
        with self.engine.begin() as c:
            c.execute(text('CREATE TABLE devices(device_id TEXT, config TEXT, updated_time TEXT)'))
            c.execute(text('CREATE TABLE config(key TEXT, value JSON, revision INTEGER, updated_by TEXT)'))
            for device_id in (*DEVICE_IDS, 'unrelated'):
                c.execute(text('INSERT INTO devices VALUES(:id,:cfg,NULL)'), {'id': device_id, 'cfg': json.dumps(self.cfg)})
            c.execute(text("INSERT INTO config VALUES('scheduler.workflow',:value,7,'original')"), {'value': json.dumps(self.workflow)})

    def test_preview_apply_backup_and_idempotence_preserve_captions_ips_other_prompts_and_gate_rules(self):
        self.assertFalse(update_flow(self.engine)['applied'])
        self.assertFalse(self.backup.exists())
        report = update_flow(self.engine, apply=True, backup_dir=self.backup)
        self.assertTrue(report['applied'])
        self.assertNotIn('qrContent', Path(report['backup']).read_text(encoding='utf8'))
        with self.engine.connect() as c:
            for row in c.execute(text('SELECT * FROM devices')).mappings():
                cfg = json.loads(row['config'])
                expected = copy.deepcopy(self.cfg)
                if row['device_id'] in DEVICE_IDS:
                    expected['voicePrompts']['1'] = PROMPTS[1]
                self.assertEqual(cfg, expected)
            row = c.execute(text('SELECT * FROM config')).mappings().one()
            updated = json.loads(row['value'])
            self.assertEqual(updated['thresholds'][1], self.workflow['thresholds'][1])
            self.assertEqual(updated['thresholds'][0]['deviceActions'], self.workflow['thresholds'][0]['deviceActions'])
            self.assertEqual((updated['lcdArrivalDistanceMeters'], updated['thresholds'][0]['maxDistance'], row['revision']), (5, 5, 8))
        self.assertFalse(update_flow(self.engine, apply=True, backup_dir=self.backup)['applied'])
        self.assertEqual(len(list(self.backup.iterdir())), 1)

    def test_invalid_workflow_prevents_any_device_updates_or_backup(self):
        with self.engine.begin() as c:
            c.execute(text("UPDATE config SET value='{}'"))
        with self.assertRaises(ValueError):
            update_flow(self.engine, apply=True, backup_dir=self.backup)
        with self.engine.connect() as c:
            self.assertTrue(all(json.loads(r[0]) == self.cfg for r in c.execute(text('SELECT config FROM devices'))))
        self.assertFalse(self.backup.exists())
