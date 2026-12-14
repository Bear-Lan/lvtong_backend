import json
from pathlib import Path
import tempfile
import unittest
from sqlalchemy import create_engine, text

from tools.update_driver_lcd_lines import DEVICE_IDS, NEW_LINES, update_lines
from app.devices.driver_intake_display import DEFAULT_LINES


class UpdateLcdLinesTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.engine = create_engine('sqlite:///' + str(Path(self.temp.name) / 'test.db'))
        self.addCleanup(self.engine.dispose)
        self.backup = Path(self.temp.name) / 'backups'
        self.original = {'defaultLines': ['旧上行', '旧下行'], 'qrContent': 'keep-qr',
                         'voicePrompts': {'1': 'keep-voice'}, 'httpPort': 7788}
        with self.engine.begin() as conn:
            conn.execute(text('CREATE TABLE devices (device_id TEXT PRIMARY KEY, ip_address TEXT, '
                              'port INTEGER, config TEXT, updated_time TEXT)'))
            for device_id in (*DEVICE_IDS, 'unrelated'):
                conn.execute(text('INSERT INTO devices VALUES (:id, :ip, 7788, :cfg, NULL)'),
                             {'id': device_id, 'ip': '192.0.2.5', 'cfg': json.dumps(self.original)})

    def test_preview_apply_backup_and_idempotence_preserve_other_settings(self):
        preview = update_lines(self.engine)
        self.assertFalse(preview['applied'])
        self.assertFalse(self.backup.exists())
        report = update_lines(self.engine, apply=True, backup_dir=self.backup)
        self.assertTrue(report['applied'])
        previous = json.loads(Path(report['backup']).read_text(encoding='utf-8'))
        self.assertEqual({r['device_id'] for r in previous}, set(DEVICE_IDS))
        self.assertTrue(all(r['defaultLines'] == self.original['defaultLines'] for r in previous))
        self.assertTrue(all('qrContent' not in r for r in previous))
        with self.engine.connect() as conn:
            for row in conn.execute(text('SELECT * FROM devices')).mappings():
                expected = {**self.original, 'defaultLines': NEW_LINES} if row['device_id'] in DEVICE_IDS else self.original
                self.assertEqual(json.loads(row['config']), expected)
                self.assertEqual((row['ip_address'], row['port']), ('192.0.2.5', 7788))
        self.assertFalse(update_lines(self.engine, apply=True, backup_dir=self.backup)['applied'])
        self.assertEqual(len(list(self.backup.iterdir())), 1)
        self.assertEqual(tuple(NEW_LINES), DEFAULT_LINES)

    def test_invalid_second_config_prevents_all_updates(self):
        with self.engine.begin() as conn:
            conn.execute(text('UPDATE devices SET config=:bad WHERE device_id=:id'),
                         {'bad': 'not-json', 'id': DEVICE_IDS[1]})
        with self.assertRaises(ValueError):
            update_lines(self.engine, apply=True, backup_dir=self.backup)
        with self.engine.connect() as conn:
            value = conn.execute(text('SELECT config FROM devices WHERE device_id=:id'), {'id': DEVICE_IDS[0]}).scalar_one()
        self.assertEqual(json.loads(value), self.original)
        self.assertFalse(self.backup.exists())

    def test_missing_device_is_not_created(self):
        with self.engine.begin() as conn:
            conn.execute(text('DELETE FROM devices WHERE device_id=:id'), {'id': DEVICE_IDS[1]})
        with self.assertRaises(ValueError):
            update_lines(self.engine, apply=True, backup_dir=self.backup)
        self.assertFalse(self.backup.exists())
