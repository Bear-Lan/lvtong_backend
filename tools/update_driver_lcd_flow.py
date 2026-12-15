"""Preview or update only 5m triggers and arrival speech; preserve LCD captions and all other settings."""
import argparse
import copy
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sys
import uuid

from sqlalchemy import text

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
DEVICE_IDS = ('driver_intake_lcd', 'driver_intake_lcd_top')
ARRIVAL_PROMPT = '绿通司机请用微信扫码，自助拍摄并上传行驶证和货物照'


def _object(raw):
    value = json.loads(raw) if isinstance(raw, str) else raw
    if not isinstance(value, dict):
        raise ValueError('配置必须为JSON对象，未修改')
    return copy.deepcopy(value)


def update_flow(engine, *, apply=False, backup_dir=None):
    report = {'applied': False, 'changes': [], 'backup': None}
    with engine.begin() as conn:
        lock = ' FOR UPDATE' if apply and conn.dialect.name == 'postgresql' else ''
        rows = conn.execute(text('SELECT device_id, config FROM devices WHERE device_id IN (:a,:b)' + lock),
                            {'a': DEVICE_IDS[0], 'b': DEVICE_IDS[1]}).mappings().all()
        if len(rows) != 2 or {r['device_id'] for r in rows} != set(DEVICE_IDS):
            raise ValueError('上下屏记录不完整，未修改')
        devices, previous = [], []
        for row in rows:
            cfg = _object(row['config'])
            prompts = cfg.setdefault('voicePrompts', {})
            if not isinstance(prompts, dict):
                raise ValueError('voicePrompts格式无效，未修改')
            previous.append({'device_id': row['device_id'], 'hadVoicePrompts': 'voicePrompts' in _object(row['config']),
                             'hadArrivalPrompt': '1' in prompts, 'arrivalPrompt': prompts.get('1')})
            if prompts.get('1') != ARRIVAL_PROMPT:
                report['changes'].append({'device_id': row['device_id'], 'field': 'voicePrompts.1',
                                          'before': prompts.get('1'), 'after': ARRIVAL_PROMPT})
                prompts['1'] = ARRIVAL_PROMPT
                devices.append((row['device_id'], cfg))
        row = conn.execute(text("SELECT value, revision FROM config WHERE key='scheduler.workflow'" + lock)).mappings().one()
        workflow = _object(row['value'])
        thresholds = workflow.get('thresholds')
        if not isinstance(thresholds, list) or not all(isinstance(t, dict) for t in thresholds):
            raise ValueError('距离规则格式无效，未修改')
        tops = [t for t in thresholds if t.get('id') == 'auto_capture_top']
        if len(tops) != 1:
            raise ValueError('必须有且仅有一条auto_capture_top规则，未修改')
        top = tops[0]
        old_workflow = {'hadArrivalDistance': 'lcdArrivalDistanceMeters' in workflow,
                        'lcdArrivalDistanceMeters': workflow.get('lcdArrivalDistanceMeters'),
                        'auto_capture_top': {k: top.get(k) for k in ('minDistance', 'maxDistance')}}
        for container, field, desired in [(workflow, 'lcdArrivalDistanceMeters', 5.0),
                                           (top, 'minDistance', .001), (top, 'maxDistance', 5.0)]:
            if container.get(field) != desired:
                report['changes'].append({'field': ('scheduler.workflow.' if container is workflow else 'auto_capture_top.') + field,
                                          'before': container.get(field), 'after': desired})
                container[field] = desired
        if apply and report['changes']:
            if backup_dir is None:
                raise ValueError('应用前必须指定备份目录')
            directory = Path(backup_dir)
            directory.mkdir(parents=True, exist_ok=True)
            stamp = datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')
            backup = directory / f'lcd-flow-before-{stamp}-{uuid.uuid4().hex[:8]}.json'
            fd = os.open(backup, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, 'w', encoding='utf-8') as stream:
                json.dump({'devices': previous, 'scheduler': old_workflow}, stream, ensure_ascii=False, indent=2)
                stream.flush()
                os.fsync(stream.fileno())
            report['backup'] = str(backup)
            for device_id, cfg in devices:
                conn.execute(text('UPDATE devices SET config=:cfg, updated_time=CURRENT_TIMESTAMP WHERE device_id=:id'),
                             {'cfg': json.dumps(cfg, ensure_ascii=False), 'id': device_id})
            if any('device_id' not in change for change in report['changes']):
                changed = conn.execute(text("UPDATE config SET value=:value, revision=revision+1, updated_by='lcd-flow-update' "
                                  "WHERE key='scheduler.workflow' AND revision=:revision"),
                             {'value': json.dumps(workflow, ensure_ascii=False), 'revision': row['revision']})
                if changed.rowcount != 1:
                    raise RuntimeError('调度配置已被其他操作修改，本次事务已撤销')
            report['applied'] = True
    return report


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--apply', action='store_true')
    parser.add_argument('--backup-dir', type=Path, default=Path('/app/logs'))
    args = parser.parse_args()
    from app.db.engine import engine
    print(json.dumps(update_flow(engine, apply=args.apply, backup_dir=args.backup_dir), ensure_ascii=False, indent=2))
