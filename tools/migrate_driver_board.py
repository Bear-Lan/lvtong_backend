"""同步司机查验主板设备记录与数据库参数。"""
import argparse
import json
import os
from pathlib import Path
import sys


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--env-file', type=Path, help='本机环境变量 JSON 文件')
    args = parser.parse_args()
    if args.env_file:
        settings = json.loads(args.env_file.read_text())
        os.environ.update({key: str(value) for key, value in settings.items()})

    from app.db.engine import engine
    from app.services.system_config import SystemConfigStore
    from sqlalchemy import text

    SystemConfigStore(engine).initialize()
    sql = (ROOT / 'migrations/20261205_driver_intake_lcd.sql').read_text(encoding='utf-8')
    with engine.begin() as conn:
        conn.exec_driver_sql(sql)
        rows = conn.execute(text("SELECT device_id, ip_address, port, config FROM devices "
                                 "WHERE device_id IN ('driver_intake_lcd', 'driver_intake_lcd_top') "
                                 "ORDER BY CASE device_id WHEN 'driver_intake_lcd' THEN 1 ELSE 2 END")).mappings().all()
        if len(rows) != 2:
            raise RuntimeError('司机查验上下屏设备记录未完整创建')
        config = json.loads(rows[0]['config'])
        distance = conn.execute(text("SELECT value->>'lcdArrivalDistanceMeters' FROM config "
                                     "WHERE key='scheduler.workflow'")).scalar_one()
    print(json.dumps({'devices': [{'deviceId': row['device_id'], 'ip': row['ip_address'], 'port': row['port']}
                                  for row in rows], 'serialNumber': config['serialNumber'], 'mqttHost': config['mqttHost'],
                      'arrivalDistanceMeters': float(distance),
                      'voicePromptIds': sorted(config['voicePrompts'])}, ensure_ascii=False))


if __name__ == '__main__':
    main()
