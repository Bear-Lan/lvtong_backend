"""Only update defaultLines on the two existing LCD records; preview unless --apply."""
import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sys
import uuid

from sqlalchemy import text

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
DEVICE_IDS = ('driver_intake_lcd', 'driver_intake_lcd_top')
NEW_LINES = ['绿通司机请扫码', '请提交行驶证和货物照片']


def update_lines(engine, *, apply=False, backup_dir=None):
    report = {'applied': False, 'devices': [], 'backup': None}
    with engine.begin() as conn:
        query = ('SELECT device_id, config FROM devices '
                 'WHERE device_id IN (:lower, :upper) ORDER BY device_id')
        if apply and conn.dialect.name == 'postgresql':
            query += ' FOR UPDATE'
        rows = conn.execute(text(query), dict(lower=DEVICE_IDS[0], upper=DEVICE_IDS[1])).mappings().all()
        if {row['device_id'] for row in rows} != set(DEVICE_IDS) or len(rows) != 2:
            raise ValueError('上下LCD设备记录不完整，未修改；请先核对设备配置')
        prepared, previous = [], []
        for row in rows:
            raw = row['config']
            config = json.loads(raw) if isinstance(raw, str) and raw else raw or {}
            if not isinstance(config, dict):
                raise ValueError('LCD配置不是JSON对象，未修改')
            previous.append({'device_id': row['device_id'], 'hadDefaultLines': 'defaultLines' in config,
                             'defaultLines': config.get('defaultLines')})
            report['devices'].append({'device_id': row['device_id'], 'before': config.get('defaultLines'),
                                      'after': NEW_LINES, 'changed': config.get('defaultLines') != NEW_LINES})
            if config.get('defaultLines') != NEW_LINES:
                prepared.append((row['device_id'], {**config, 'defaultLines': NEW_LINES}))
        if apply and prepared:
            if backup_dir is None:
                raise ValueError('修改前必须指定备份目录')
            directory = Path(backup_dir)
            directory.mkdir(parents=True, exist_ok=True)
            stamp = datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')
            backup = directory / f'lcd-lines-before-{stamp}-{uuid.uuid4().hex[:8]}.json'
            with backup.open('x', encoding='utf-8') as stream:
                json.dump(previous, stream, ensure_ascii=False, indent=2)
                stream.flush()
                os.fsync(stream.fileno())
            report['backup'] = str(backup)
            for device_id, config in prepared:
                conn.execute(text('UPDATE devices SET config=:config, updated_time=CURRENT_TIMESTAMP '
                                  'WHERE device_id=:device_id'),
                             {'config': json.dumps(config, ensure_ascii=False), 'device_id': device_id})
            report['applied'] = True
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--apply', action='store_true')
    parser.add_argument('--backup-dir', type=Path, default=Path('/app/logs'))
    args = parser.parse_args()
    from app.db.engine import engine
    print(json.dumps(update_lines(engine, apply=args.apply, backup_dir=args.backup_dir), ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()
