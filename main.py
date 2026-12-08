"""绿通快检系统 - Flask 后端 API 入口

前后端分离架构：
- 前端: Vue3 + Vite (端口 5173)
- 后端: Flask REST API (HTTP 8080 + HTTPS 8082)
- WebSocket: /ws
"""
import logging
import os
import signal
import sys

from gevent import monkey
monkey.patch_all()

from flask import Flask, send_file, request, jsonify
from flask_cors import CORS

from config import HOST, PORT, DEBUG, CORS_ORIGINS

# API 蓝图
from app.api.auth import app_api
from app.api.users import user_api
from app.api.booking import booking_api
from app.api.dictionary import dict_api
from app.api.inspection import inspection_api
from app.api.device import device_api
from app.api.imaging import imaging_api
from app.api.history import history_api
from app.api.internal import internal_api
from app.api.mobile import mobile_api
from app.api.file import file_api
from app.api.debug import debug_api
from app.api.capture import capture_api
from app.api.session import session_api
from app.api.system_config import system_config_api

# WebSocket
from app.websocket.handler import init_socketio


def create_app() -> Flask:
    """创建并配置 Flask 应用"""
    app = Flask(__name__)
    from app.db.engine import engine
    from app.services.system_config import SystemConfigStore, activate
    parameters = SystemConfigStore(engine)
    parameters.initialize()
    activate(parameters)

    CORS(
        app,
        origins=CORS_ORIGINS.split(','),
        supports_credentials=True,
        allow_headers=['Content-Type', 'Authorization', 'X-Inspection-Session', 'X-Inspection-Client'],
    )

    app.config['SECRET_KEY'] = 'gcms-jwt-secret-key-2025'

    from config import RADAR_HEAD_URL, XRAY_BASE_URL
    app.config['RADAR_HEAD_URL'] = RADAR_HEAD_URL
    app.config['XRAY_BASE_URL'] = XRAY_BASE_URL

    # 注册蓝图
    app.register_blueprint(app_api)
    app.register_blueprint(user_api)
    app.register_blueprint(booking_api)
    app.register_blueprint(dict_api)
    app.register_blueprint(inspection_api)
    app.register_blueprint(device_api)
    app.register_blueprint(imaging_api)
    app.register_blueprint(history_api)
    app.register_blueprint(internal_api)
    app.register_blueprint(mobile_api)
    app.register_blueprint(file_api)
    app.register_blueprint(debug_api)
    app.register_blueprint(session_api)
    app.register_blueprint(system_config_api)
    from app.api.panel_images import panel_images_api
    app.register_blueprint(panel_images_api)

    from app.db.engine import engine
    from config import IMAGE_STORAGE_ROOT
    from app.services.inspection_session import InspectionSessionStore
    from app.api.session import init_session_sync
    shared_session = InspectionSessionStore(engine, IMAGE_STORAGE_ROOT)
    shared_session.initialize()
    init_session_sync(app, shared_session)
    from app.services.driver_intake import DriverIntake
    from app.api.driver_intake import intake_api
    from app.api.driver_intercom import board_events_api, intercom_api
    from app.devices.driver_intake_display import DriverIntakeDisplay
    from app.devices.driver_intercom import DriverIntercom, load_intercom_settings
    from app.db.device import DBDevice
    from app.db.dictionary import DBDictionary
    driver_intake = DriverIntake(shared_session, IMAGE_STORAGE_ROOT)
    lcd = DBDevice().getDevice('driver_intake_lcd')
    lcd_top = DBDevice().getDevice('driver_intake_lcd_top')
    intake_display = DriverIntakeDisplay(shared_session, [lcd, lcd_top], DBDictionary().getAllNoPassTypes())
    intercom = DriverIntercom(lcd, load_intercom_settings(os.environ.get('DRIVER_INTERCOM_CONFIG_FILE')))
    app.extensions['driver_intake'] = driver_intake
    app.extensions['driver_intake_display'] = intake_display
    app.extensions['driver_intercom'] = intercom
    app.register_blueprint(intake_api)
    app.register_blueprint(intercom_api)
    app.register_blueprint(board_events_api)
    driver_intake.start()
    intake_display.start()
    intercom.start()

    # 图像文件服务：接收任意本地绝对路径，返回文件内容
    @app.route('/api/image')
    def serve_image():
        """GET /api/image?path=<磁盘绝对路径>（保留兼容，新代码请用 /api/images/<rel>）"""
        import os
        from urllib.parse import unquote
        path = unquote(request.args.get('path', ''))
        if not path or not os.path.isfile(path):
            return jsonify({'code': 404, 'message': '文件不存在', 'data': None}), 404
        return send_file(path)

    # 图像文件服务（新）：/api/images/<relative>，绑定 IMAGE_STORAGE_ROOT
    @app.route('/api/images/<path:rel>')
    def serve_storage_image(rel: str):
        """GET /api/images/<rel> — 把 IMAGE_STORAGE_ROOT 下的相对路径作为静态文件返回。

        强制沙箱：拒绝任何越级访问（.. 或绝对路径）。
        """
        import os
        from config import IMAGE_STORAGE_ROOT
        if not rel or '..' in rel.split('/'):
            return jsonify({'code': 400, 'message': '非法的相对路径', 'data': None}), 400
        norm_root = os.path.normpath(IMAGE_STORAGE_ROOT)
        target = os.path.normpath(os.path.join(norm_root, rel))
        # 再次确保在根目录之内（防 ../ 与 symlink）
        try:
            if os.path.commonpath([target, norm_root]) != norm_root:
                return jsonify({'code': 403, 'message': '访问被拒绝', 'data': None}), 403
        except ValueError:
            return jsonify({'code': 403, 'message': '访问被拒绝', 'data': None}), 403
        if not os.path.isfile(target):
            return jsonify({'code': 404, 'message': '文件不存在', 'data': None}), 404
        return send_file(target)

    # 检测中预览图：内存临时缓存，不落 IMAGE_STORAGE_ROOT；提交时再 persist
    # 注意：/crop 必须在 /<temp_id> 之前注册，否则会被当成 id
    @app.route('/api/temp-images/crop', methods=['POST'])
    def crop_temp_image():
        """按预览图框坐标从成对原图裁切，返回原图分辨率裁块 URL。

        Body JSON: { previewUrl|/tempId, x1, y1, x2, y2 }
        """
        from flask import request as flask_request
        from app.services.temp_image_cache import crop_from_preview_box

        body = flask_request.get_json(silent=True) or {}
        preview_ref = (
            body.get('previewUrl')
            or body.get('preview_url')
            or body.get('tempId')
            or body.get('temp_id')
            or ''
        )
        try:
            x1 = float(body.get('x1'))
            y1 = float(body.get('y1'))
            x2 = float(body.get('x2'))
            y2 = float(body.get('y2'))
        except (TypeError, ValueError):
            return jsonify({'code': 400, 'message': '缺少有效框坐标', 'data': None}), 400
        try:
            url = crop_from_preview_box(str(preview_ref), x1, y1, x2, y2)
        except ValueError as e:
            return jsonify({'code': 400, 'message': str(e), 'data': None}), 400
        except Exception as e:
            return jsonify({'code': 500, 'message': f'裁切失败: {e}', 'data': None}), 500
        return jsonify({'code': 0, 'message': 'ok', 'data': {'url': url}})

    @app.route('/api/temp-images/<temp_id>')
    def serve_temp_image(temp_id: str):
        """GET /api/temp-images/<id> — 返回预览期内存图（左侧缩略）。"""
        from io import BytesIO
        from app.services.temp_image_cache import get as temp_get
        entry = temp_get(temp_id)
        if entry is None:
            return jsonify({'code': 404, 'message': '临时图不存在或已过期', 'data': None}), 404
        return send_file(
            BytesIO(entry.data),
            mimetype=entry.mime,
            download_name=f'{temp_id}.jpg',
            # 内容按 id 不可变；允许浏览器缓存，避免六面板重复拉同一张
            max_age=3600,
            conditional=True,
        )

    # 注册图像采集蓝图
    app.register_blueprint(capture_api)

    from app.services.radiation_detection import init_radiation_detection
    init_radiation_detection()

    return app


# 此处先启用数据库参数和恢复共享草稿；__main__随后才初始化设备及距离调度器。
flask_app = create_app()
socketio = init_socketio(flask_app)

# gevent + flask-socketio 默认不能干净处理 Ctrl+C（raise KeyboardInterrupt in gevent hub）。
# 注册 SIGINT/SIGTERM 让 Ctrl+C 能立即终止进程。
def _shutdown_handler(signum, frame):
    print(f'\n[SHUTDOWN] 收到信号 {signum}，正在关闭…', flush=True)
    for key in ('driver_intercom', 'driver_intake_display'):
        try:
            flask_app.extensions[key].stop()
        except Exception:
            logging.getLogger(__name__).exception('关闭主板服务失败')
    try:
        from app.services.radiation_detection import get_radiation_detection
        get_radiation_detection().shutdown()
    except Exception:
        pass
    try:
        from app.services.mediamtx_launcher import stop_mediamtx
        stop_mediamtx()
    except Exception:
        pass
    try:
        from app.services.scheduler import DistanceScheduler
        DistanceScheduler().stop()
    except Exception:
        pass
    try:
        from app.services.mobile_watcher import stop_mobile_watcher
        stop_mobile_watcher()
    except Exception:
        pass
    import os
    os._exit(0)  # 强制退出，跳过 gevent 清理

signal.signal(signal.SIGINT, _shutdown_handler)
signal.signal(signal.SIGTERM, _shutdown_handler)


# 屏蔽健康检测端点的 access log（Android 移动 app + mock_back 探测刷屏）
class _HealthCheckFilter(logging.Filter):
    def filter(self, record):
        msg = record.getMessage()
        return not ('/api/mobile/health' in msg or '/api/internal/health' in msg)


# 给所有可能输出 access log 的 logger 都加过滤器
for _name in ('werkzeug', 'gevent.pywsgi', 'gevent.server', 'gevent'):
    logging.getLogger(_name).addFilter(_HealthCheckFilter())
# 同时给 root 加一份，防止子 logger 没继承
logging.getLogger().addFilter(_HealthCheckFilter())


if __name__ == '__main__':
    print(f'[启动] 绿通快检后端 API 服务启动于 http://{HOST}:{PORT}')
    print(f'[API] 已注册模块:')
    print(f'  auth       POST /api/auth/login, GET /api/auth/me')
    print(f'  user       GET /api/user/query, POST|DELETE /api/user/...')
    print(f'  booking    GET|POST /api/booking/...')
    print(f'  dict       GET /api/dict/products|truck-types|...')
    print(f'  inspection POST /api/inspection/submit, GET /api/inspection/...')
    print(f'  device     GET /api/device/status|health|voice/*, POST /api/device/...')
    print(f'  imaging    GET|POST /api/imaging/...')
    print(f'  history    GET /api/history/list|export|logs')
    print(f'  mobile     GET /api/mobile/health, POST /api/mobile/upload/{{image,json}}')
    print(f'  ws         /ws (WebSocket)')

    # ---- 启动移动 app 文件目录监听器（对齐 Qt JsonFolderWatcher） ----
    print('[移动] 启动移动 app 目录监听器...')
    from app.services.mobile_watcher import start_mobile_watcher
    start_mobile_watcher()

    # ---- 初始化设备管理器（对齐 Qt 启动流程） ----
    print('[设备] 正在初始化设备管理器...')
    from app.devices.manager import DeviceManager
    from app.websocket.handler import push_device_status

    mgr = DeviceManager()

    # 1. 代码加载控制设备 + DB 仅摄像头
    loaded = mgr.load_devices()
    code_n = sum(1 for x in loaded if x.get('source') == 'code')
    cam_n = sum(1 for x in loaded if x.get('source') == 'db')
    print(f'[设备] 代码控制设备 {code_n} 台，DB 摄像头 {cam_n} 台')

    # 2. 逐个初始化设备（ping 硬件中间层）
    init_results = mgr.initialize_all()
    for dev_id, ok in init_results.items():
        status = '在线' if ok else '离线'
        print(f'[设备]   {dev_id}: {status}')

    # 3. 注入 WebSocket 推送（设备状态变化时通知前端）
    mgr.set_ws_push(push_device_status)

    # 3.5 注入组播状态推送（PLC/DEV + X光 + DM 温度）
    from app.websocket.handler import push_dm_temp, push_plc_status, push_xray_status, push_radiometer_status

    def _on_plc_status(parsed: dict):
        """$NTRMC,DEVICE → WS plc_status"""
        push_plc_status(parsed=parsed)
        # 用组播栏杆位同步 GateController，保证 toggle / 图标初始态一致
        try:
            if 'stickDownStatus' in parsed:
                gate = mgr.get_device('gate_001')
                if gate is not None:
                    # cmd bit6：1=抬起，0=落下
                    if hasattr(gate, 'sync_open_state'):
                        gate.sync_open_state(bool(parsed.get('stickDownStatus')))
                    else:
                        gate._is_open_state = bool(parsed.get('stickDownStatus'))
        except Exception as e:
            print(f'[Gate] 同步组播状态失败: {e}')
        try:
            from app.services.lane_announce import get_lane_announce

            get_lane_announce().on_plc_status(parsed)
        except Exception as e:
            print(f'[ANNOUNCE] PLC 处理失败: {e}')
        try:
            from app.services.scheduler import DistanceScheduler

            DistanceScheduler().on_plc_status(parsed)
        except Exception as e:
            print(f'[SCHEDULER] PLC 处理失败: {e}')

    def _on_xray_status(xray_type: str, current: float, voltage: float, temperature: float):
        # 线上协议为电压/电流/温度；解析器按回调签名传入current/voltage。
        push_xray_status(xray_type, kv=voltage, ma=current, temperature=temperature)

    def _on_dm_temp(temps: list):
        push_dm_temp(temps)

    for radar in mgr.get_devices_by_type('udpradar'):
        radar.set_plc_status_callback(_on_plc_status)
        radar.set_xray_status_callback(_on_xray_status)
        radar.set_dm_temp_callback(_on_dm_temp)
        radar.set_radiometer_callback(push_radiometer_status)
        print(f'[设备]   {radar.device_id}: 组播状态推送已注入（PLC/DEV/XRAY/DM）')

    # 3.6 初始化距离调度器，将雷达距离数据接入调度引擎
    from app.services.scheduler import DistanceScheduler
    import os

    scheduler = DistanceScheduler()
    config_path = os.path.join(os.path.dirname(__file__), 'config', 'scheduler_config.json')
    scheduler.load_configuration_from_file(config_path)
    print(f'[调度器] 配置加载完成: {config_path}')

    # VARMC只负责语音招揽，VMRMC继续实时位置及受理后设备调度。
    for radar in mgr.get_devices_by_type('udpradar'):
        def _make_distance_cb(sched=scheduler):
            def _on_distance(
                distance: float,
                mode: int,
                object_count: int = 0,
                *,
                intrusion: bool | None = None,
            ):
                sched.on_radar_data(
                    distance, mode, object_count, intrusion=intrusion,
                )
                flask_app.extensions['driver_intake_display'].on_distance(distance)
            return _on_distance
        radar.set_distance_callback(_make_distance_cb())
        def _on_varmc(parsed):
            from app.services.lane_announce import get_lane_announce

            get_lane_announce().on_varmc(parsed)
        radar.set_idle_announce_callback(_on_varmc)
        print(f'[设备]   {radar.device_id}: VMRMC位置/调度、VARMC空闲播报回调已注入')

    # 4. 启动 20 秒定时健康检查 + 自动重连
    mgr.start_health_check()
    print('[设备] 健康检查已启动 (间隔 20s)')

    # 4.5 主页实时视频：MediaMTX（WHEP）
    try:
        from app.services.mediamtx_launcher import start_mediamtx
        start_mediamtx()
    except Exception as e:
        print(f'[MediaMTX] 自动启动异常: {e}')

    # ===== 双协议启动：HTTP 8080 + HTTPS 8082 =====
    # - HTTP 8080：前端 Vite 代理 / mock_back HTTP 调用 / curl 测试
    # - HTTPS 8082：Android 移动 app 上传（自签证书）
    # 共享同一个 Flask app + SocketIO

    import os
    import ssl as _ssl
    from gevent import pywsgi
    import gevent

    # 关键：flask_socketio.init_app() 已自动创建 socketio.sockio_mw（_SocketIOMiddleware）
    # 它正确处理 /socket.io/* 请求（EngineIO 协议）+ 其他请求转发给 Flask app
    # 不能用 WSGIApp(socketio, flask_app) 或 socketio 本身（会触发 handle_request 错误）
    wsgi_app = socketio.sockio_mw

    # HTTPS 证书路径（gevent 用 ssl_args 传 certfile/keyfile）
    cert_path = None
    key_path = None
    try:
        from app.services.tls_cert import _ensure_cert
        cert_path, key_path = _ensure_cert()
        print(f'[HTTPS] 自签证书加载完成: {cert_path}')
    except Exception as e:
        print(f'[HTTPS] 加载证书失败: {e}')

    http_port = PORT  # 8080
    # HTTPS 端口（避开 mock_back 的 8081）：默认 8082
    https_port = int(os.environ.get('HTTPS_PORT', '8082'))

    class QuietHttpsServer(pywsgi.WSGIServer):
        """握手阶段 SSL 失败不刷 Traceback（自签被拒 / 明文探测 / 扫描器）。"""

        def wrap_socket_and_handle(self, client_socket, address):
            try:
                return super().wrap_socket_and_handle(client_socket, address)
            except _ssl.SSLError:
                return
            except OSError:
                return

    # gevent.pywsgi 默认 log=sys.stderr（不走 logging），要让 filter 生效必须显式传 logger
    gevent_logger = logging.getLogger('gevent.pywsgi')
    http_server = pywsgi.WSGIServer(
        (HOST, http_port), wsgi_app,
        log=gevent_logger,
    )
    https_server = None
    if cert_path and key_path:
        https_server = QuietHttpsServer(
            (HOST, https_port), wsgi_app,
            certfile=cert_path,
            keyfile=key_path,
            log=gevent_logger,
        )
    else:
        # 切勿在 8082 上回退明文 HTTP：手机会报 net::ERR_SSL_PROTOCOL_ERROR
        print(
            f'[HTTPS] 证书不可用，跳过 :{https_port}。'
            '请确认已安装 cryptography，并检查 TLS_CERT_DIR。'
        )

    print(f'[SERVER] HTTP  启动 http://{HOST}:{http_port}')
    if https_server is not None:
        print(f'[SERVER] HTTPS 启动 https://{HOST}:{https_port}')

    try:
        jobs = [gevent.spawn(http_server.serve_forever)]
        if https_server is not None:
            jobs.append(gevent.spawn(https_server.serve_forever))
        gevent.joinall(jobs)
    except KeyboardInterrupt:
        print('[SHUTDOWN] 收到 Ctrl+C，正在关闭…')
    finally:
        try:
            from app.services.mediamtx_launcher import stop_mediamtx
            stop_mediamtx()
        except Exception:
            pass
        http_server.stop()
        if https_server is not None:
            https_server.stop()
