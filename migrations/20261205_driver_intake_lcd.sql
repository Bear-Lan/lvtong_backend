SELECT pg_advisory_xact_lock(hashtext('whds-driver-board-config'));

UPDATE devices
SET device_name = '司机查验主板', device_type = 'lcd',
    ip_address = '192.168.88.131', port = 7788, updated_time = NOW(),
    config = ((COALESCE(NULLIF(config, ''), '{}')::jsonb - 'resultPrompts') ||
       '{"serialNumber":"4e60d8b05bda","mqttHost":"192.168.88.202","mqttPort":1883,"helpSource":"mqtt","qrImagePath":"assets/driver-board/mini-program-qrcode.png","defaultLines":["绿通车辆资料上传","请扫码提交查验资料"],"voicePrompts":{"1":"绿通自助查验 请扫码拍照","3":"请拍 拖车行驶证","4":"请拍 挂车行驶证","5":"行驶证不清晰，请重拍","6":"查验合格 免费通行"}}'::jsonb)::text
WHERE device_id = 'driver_intake_lcd';

INSERT INTO devices (device_id, device_name, device_type, ip_address, port, config, status, sort_order)
SELECT 'driver_intake_lcd', '司机查验主板', 'lcd', '192.168.88.131', 7788,
       '{"serialNumber":"4e60d8b05bda","mqttHost":"192.168.88.202","mqttPort":1883,"helpSource":"mqtt","qrImagePath":"assets/driver-board/mini-program-qrcode.png","defaultLines":["绿通车辆资料上传","请扫码提交查验资料"],"voicePrompts":{"1":"绿通自助查验 请扫码拍照","3":"请拍 拖车行驶证","4":"请拍 挂车行驶证","5":"行驶证不清晰，请重拍","6":"查验合格 免费通行"}}',
       0, COALESCE((SELECT MAX(sort_order) FROM devices), 0) + 1
WHERE NOT EXISTS (SELECT 1 FROM devices WHERE device_id = 'driver_intake_lcd');

UPDATE config
SET value = (value::jsonb || '{"lcdArrivalDistanceMeters":10.0}'::jsonb)::json,
    revision = revision + 1, updated_by = 'migration:driver-board'
WHERE key = 'scheduler.workflow'
  AND NOT (value::jsonb @> '{"lcdArrivalDistanceMeters":10.0}'::jsonb);
