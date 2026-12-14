SELECT pg_advisory_xact_lock(hashtext('whds-driver-board-config'));

UPDATE devices
SET device_name = '司机查验主板', device_type = 'lcd',
    ip_address = '192.168.88.133', port = 7788, updated_time = NOW(),
    config = ((COALESCE(NULLIF(config, ''), '{}')::jsonb - 'resultPrompts') ||
       '{"serialNumber":"76b760b0f207","mqttHost":"192.168.88.202","mqttPort":1883,"helpSource":"mqtt","qrImagePath":"assets/driver-board/mini-program-qrcode.png","defaultLines":["绿通司机请扫码","请提交行驶证和货物照片"],"voicePrompts":{"1":"绿通自助查验 请扫码拍照","3":"请拍 拖车行驶证","4":"请拍 挂车行驶证","5":"行驶证不清晰，请重拍","6":"查验合格 免费通行"}}'::jsonb)::text
WHERE device_id = 'driver_intake_lcd';

INSERT INTO devices (device_id, device_name, device_type, ip_address, port, config, status, sort_order)
SELECT 'driver_intake_lcd', '司机查验主板', 'lcd', '192.168.88.133', 7788,
       '{"serialNumber":"76b760b0f207","mqttHost":"192.168.88.202","mqttPort":1883,"helpSource":"mqtt","qrImagePath":"assets/driver-board/mini-program-qrcode.png","defaultLines":["绿通司机请扫码","请提交行驶证和货物照片"],"voicePrompts":{"1":"绿通自助查验 请扫码拍照","3":"请拍 拖车行驶证","4":"请拍 挂车行驶证","5":"行驶证不清晰，请重拍","6":"查验合格 免费通行"}}',
       0, COALESCE((SELECT MAX(sort_order) FROM devices), 0) + 1
WHERE NOT EXISTS (SELECT 1 FROM devices WHERE device_id = 'driver_intake_lcd');

-- 上屏 .134 与下屏 .133 同步显示、同步播报；不复制下屏的对讲序列号/MQTT 配置。
INSERT INTO devices (device_id, device_name, device_type, ip_address, port, config, status, sort_order)
SELECT 'driver_intake_lcd_top', '司机查验上屏', 'lcd', '192.168.88.134', 7788,
       ((COALESCE(NULLIF(config, ''), '{}')::jsonb - 'serialNumber' - 'mqttHost' - 'mqttPort' - 'helpSource') ||
        '{"screen":"upper","qrImagePath":"assets/driver-board/mini-program-qrcode.png","defaultLines":["绿通司机请扫码","请提交行驶证和货物照片"],"voicePrompts":{"1":"绿通自助查验 请扫码拍照","3":"请拍 拖车行驶证","4":"请拍 挂车行驶证","5":"行驶证不清晰，请重拍","6":"查验合格 免费通行"}}'::jsonb)::text,
       0, COALESCE((SELECT MAX(sort_order) FROM devices), 0) + 1
FROM devices
WHERE device_id = 'driver_intake_lcd'
  AND NOT EXISTS (SELECT 1 FROM devices WHERE device_id = 'driver_intake_lcd_top');

UPDATE devices
SET device_name = '司机查验上屏', device_type = 'lcd', ip_address = '192.168.88.134',
    port = 7788, updated_time = NOW()
WHERE device_id = 'driver_intake_lcd_top';

UPDATE config
SET value = (value::jsonb || '{"lcdArrivalDistanceMeters":10.0}'::jsonb)::json,
    revision = revision + 1, updated_by = 'migration:driver-board'
WHERE key = 'scheduler.workflow'
  AND NOT (value::jsonb @> '{"lcdArrivalDistanceMeters":10.0}'::jsonb);
