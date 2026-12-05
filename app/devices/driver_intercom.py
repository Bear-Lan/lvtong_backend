"""One audio-only conversation per driver LCD, with MQTT control and RTC media."""
import json
import logging
import re
import threading
import time
from pathlib import Path
from uuid import uuid4

import requests
from app.devices.driver_rtc import DriverRtc, RtcConfigurationError


logger = logging.getLogger(__name__)
CALL_TIMEOUT = 45
OWNER_TIMEOUT = 15


class IntercomError(RuntimeError):
    def __init__(self, message, status=503):
        super().__init__(message)
        self.status = status


class DriverIntercom:
    def __init__(self, device, settings):
        config = (device or {}).get('config')
        self.config = config if isinstance(config, dict) else {}
        self.settings = settings
        self.sn = self.config.get('serialNumber', '')
        self.host = self.config.get('mqttHost', '')
        self.board_ip = (device or {}).get('ip_address')
        self.help_source = self.config.get('helpSource', 'mqtt')
        self.enabled = bool(self.host and isinstance(self.sn, str) and re.fullmatch(r'[A-Za-z0-9_-]{1,128}', self.sn))
        self.rtc = DriverRtc(settings)
        self.ready = False
        self.connection_error = ''
        self.last_seen = None
        self.client = None
        self.lock = threading.Lock()
        self.commands = threading.Lock()
        self.call = None
        self.last_help = float('-inf')
        self.last_http_stamp = None
        self.stopped = threading.Event()
        self.pending_hangup = False

    def start(self):
        if not self.enabled or self.client is not None:
            return
        from paho.mqtt import client as mqtt

        client_id = self.settings.get('mqttClientId') or 'whds-driver-pad-' + self.sn
        self.client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id=client_id)
        if self.settings.get('mqttUsername'):
            self.client.username_pw_set(self.settings['mqttUsername'], self.settings.get('mqttPassword'))
        if self.config.get('mqttTls') is True:
            self.client.tls_set(ca_certs=self.settings.get('mqttCaFile'))
        self.client.on_connect = self._on_connect
        self.client.on_subscribe = self._on_subscribe
        self.client.on_disconnect = self._on_disconnect
        self.client.on_connect_fail = self._on_connect_fail
        self.client.on_message = self._on_message
        self.client.connect_async(self.host, int(self.config.get('mqttPort', 1883)), keepalive=20)
        self.client.loop_start()
        threading.Thread(target=self._reap, name='driver-intercom-timeout', daemon=True).start()

    def _on_connect(self, client, _userdata, _flags, reason, _properties):
        self.ready = False
        if not reason.is_failure:
            self.connection_error = ''
            client.subscribe(f'dmp/sub/{self.sn}', qos=1)
        else:
            self.connection_error = 'MQTT 登录被拒绝，请核对主板连接配置'

    def _on_subscribe(self, _client, _userdata, _mid, reasons, _properties):
        self.ready = bool(reasons and all(not reason.is_failure for reason in reasons))
        if not self.ready:
            self.connection_error = 'MQTT 主题订阅被拒绝，请核对账号权限'

    def _on_connect_fail(self, *_args):
        self.ready = False
        self.connection_error = '无法连接 MQTT 服务器'

    def _on_disconnect(self, *_args):
        self.ready = False
        self.connection_error = 'MQTT 连接已断开，正在重连'

    def _on_message(self, _client, _userdata, message):
        if message.retain:
            return
        try:
            body = json.loads(message.payload)
        except (ValueError, UnicodeError):
            return
        if not isinstance(body, dict) or body.get('sn') != self.sn:
            return
        self.last_seen = time.time()
        kind = body.get('type')
        if kind == 'help' and self.help_source == 'mqtt':
            self._ring()
            return
        with self.lock:
            if kind in ('inoutRoom', 'connectStatus') and self.call:
                data = body.get('data')
                if isinstance(data, dict) and data.get('roomId') not in (None, self.call.get('roomId')):
                    return
                code = body.get('code')
                if type(code) is int and code != 0:
                    self.call['phase'] = 'failed'
                elif type(code) is int and kind == 'inoutRoom':
                    if isinstance(data, dict) and data.get('inOut') == 2:
                        self.call = None
                    elif self.call['phase'] == 'connecting':
                        self.call['deviceJoined'] = True

    def _ring(self, stamp=None):
        with self.lock:
            if stamp is not None:
                if stamp == self.last_http_stamp:
                    return
                self.last_http_stamp = stamp
            now = time.monotonic()
            if self.call is None and now - self.last_help >= 3:
                self.call = self._new_call('incoming', 'ringing')
            self.last_help = now

    def http_help(self, ip, body):
        if not self.enabled or self.help_source != 'http' or not self.board_ip or ip != self.board_ip:
            raise IntercomError('求助来源未授权', 403)
        stamp = str(body.get('timeStamp', '')) if isinstance(body, dict) else ''
        if not re.fullmatch(r'[0-9]{1,12}', stamp) or body.get('devSn') != self.sn:
            raise IntercomError('求助设备或时间戳无效', 400)
        self._ring(int(stamp))
        self.last_seen = time.time()

    def http_heartbeat(self, ip, body):
        self._check_board(ip, body)
        self.last_seen = time.time()

    def _check_board(self, ip, body):
        if not self.enabled or not self.board_ip or ip != self.board_ip:
            raise IntercomError('主板来源未授权', 403)
        if not isinstance(body, dict) or body.get('devSn') != self.sn:
            raise IntercomError('主板序列号无效', 400)

    def device_license(self, ip, body):
        self._check_board(ip, body)
        try:
            return self.rtc.device_license()
        except RtcConfigurationError as exc:
            raise IntercomError(str(exc)) from None

    @staticmethod
    def _new_call(direction, phase):
        now = time.monotonic()
        return dict(id=uuid4().hex, direction=direction, phase=phase, owner=None,
                    expires=now + CALL_TIMEOUT, seen=now)

    def status(self, owner):
        with self.lock:
            info = None
            if self.call:
                mine = self.call['owner'] == owner
                if mine:
                    self.call['seen'] = time.monotonic()
                info = {key: self.call[key] for key in ('id', 'direction', 'phase')}
                info['deviceJoined'] = self.call.get('deviceJoined', False)
                info['mine'] = mine
            return {'enabled': self.enabled, 'mqttReady': self.ready, 'call': info,
                    'rtcReady': not bool(self.rtc.configuration_error),
                    'configurationError': self.rtc.configuration_error, 'connectionError': self.connection_error,
                    'lastSeen': self.last_seen,
                    'deviceOnline': None if self.last_seen is None else time.time() - self.last_seen < 95}

    def _tokens(self, call_id):
        room = 'whds-' + call_id
        try:
            return self.rtc.credentials(self.sn, room)
        except (requests.RequestException, ValueError, KeyError, TypeError):
            raise IntercomError('声网通话凭证获取失败', 502) from None

    def prepare(self, owner, incoming_id=None):
        if not self.ready:
            raise IntercomError('主板 MQTT 尚未连接')
        if self.rtc.configuration_error:
            raise IntercomError(self.rtc.configuration_error)
        with self.commands:
            if self.pending_hangup:
                self._flush_pending_hangup()
        with self.lock:
            if incoming_id is None and self.call is None:
                self.call = self._new_call('outgoing', 'preparing')
            elif not (incoming_id and self.call and self.call['id'] == incoming_id
                      and self.call['phase'] == 'ringing'):
                raise IntercomError('主板已有通话或来电已失效', 409)
            call = self.call
            call.update(phase='preparing', owner=owner, seen=time.monotonic(), expires=time.monotonic() + CALL_TIMEOUT)
        try:
            rtc = self._tokens(call['id'])
        except IntercomError:
            with self.commands:
                self._end(owner, call['id'], suppress_error=True)
            raise
        with self.lock:
            if self.call is not call:
                raise IntercomError('通话准备已超时', 409)
            call['deviceToken'] = rtc.pop('deviceToken')
            call['roomId'] = rtc['roomId']
        return {'callId': call['id'], **rtc}

    def _publish(self, kind, data):
        if not self.ready:
            raise IntercomError('主板 MQTT 尚未连接')
        payload = json.dumps({'sn': self.sn, 'type': kind, 'data': data})
        try:
            info = self.client.publish(f'dmp/pub/{self.sn}', payload, qos=1, retain=False)
            info.wait_for_publish(timeout=3)
            if not info.is_published():
                raise RuntimeError
        except (RuntimeError, ValueError, OSError):
            raise IntercomError('主板 MQTT 指令发送失败', 502) from None

    def _owned_call(self, owner, call_id):
        call = self.call
        if not call or call['id'] != call_id or call['owner'] != owner:
            raise IntercomError('通话已结束或已由其他终端处理', 409)
        return call

    def connect(self, owner, call_id):
        with self.commands:
            with self.lock:
                call = self._owned_call(owner, call_id)
                if call['phase'] != 'preparing' or 'deviceToken' not in call:
                    raise IntercomError('当前通话无法重复接通', 409)
                call.update(phase='connecting', expires=time.monotonic() + CALL_TIMEOUT)
            try:
                self._publish('connectStatus', {'status': 1})
                self._publish('inoutRoom', {'inOut': 1, 'roomId': call['roomId'], 'token': call.pop('deviceToken'),
                                            'expireTmsec': CALL_TIMEOUT, 'openVideo': 0, 'openRemoteVideo': 0})
            except IntercomError:
                self._end(owner, call_id, suppress_error=True)
                raise

    def media_connected(self, owner, call_id):
        with self.lock:
            call = self._owned_call(owner, call_id)
            if call['phase'] != 'connecting':
                raise IntercomError('主板未确认接通', 409)
            if not call.get('deviceJoined'):
                raise IntercomError('等待主板入房回执', 409)
            call.update(phase='active', expires=float('inf'))

    def end(self, owner, call_id):
        with self.commands:
            self._end(owner, call_id)

    def _flush_pending_hangup(self):
        try:
            self._publish('connectStatus', {'status': 0})
        finally:
            self._publish('inoutRoom', {'inOut': 2})
        self.pending_hangup = False

    def _end(self, owner, call_id, *, suppress_error=False):
        with self.lock:
            call = self.call
            if not call or call['id'] != call_id:
                return
            if owner != call['owner'] and not (call['phase'] == 'ringing' and call['owner'] is None):
                raise IntercomError('通话已由其他终端处理', 409)
            phase = call['phase']
            call['phase'] = 'ending'
        try:
            if phase == 'ringing':
                self._publish('connectStatus', {'status': 2})
            elif phase in ('connecting', 'active', 'failed'):
                try:
                    self._publish('connectStatus', {'status': 0})
                finally:
                    self._publish('inoutRoom', {'inOut': 2})
        except IntercomError as exc:
            self.pending_hangup = phase in ('connecting', 'active', 'failed')
            logger.warning('主板通话结束指令失败：%s', exc)
            if not suppress_error:
                raise
        finally:
            with self.lock:
                if self.call is call:
                    self.call = None

    def stop(self):
        self.stopped.set()
        with self.commands:
            with self.lock:
                call = self.call
            if call:
                self._end(call['owner'], call['id'], suppress_error=True)
        if self.client:
            self.client.disconnect()
            self.client.loop_stop()

    def _reap(self):
        while not self.stopped.wait(1):
            with self.commands:
                if self.pending_hangup and self.ready:
                    try:
                        self._flush_pending_hangup()
                    except IntercomError as exc:
                        logger.warning('重试主板挂断失败：%s', exc)
                with self.lock:
                    now = time.monotonic()
                    call = self.call
                    expired = call and (now >= call['expires'] or call['owner'] and now - call['seen'] > OWNER_TIMEOUT)
                if expired:
                    self._end(call['owner'], call['id'], suppress_error=True)


def load_intercom_settings(path):
    if not path:
        path = Path(__file__).resolve().parents[2] / 'config/driver-intercom.local.json'
        if not path.exists():
            return {}
    try:
        settings = json.loads(Path(path).read_text(encoding='utf-8'))
        if isinstance(settings, dict) and all(isinstance(value, str) for value in settings.values()):
            return settings
    except (ValueError, OSError):
        pass
    logger.error('读取主板对讲私有配置失败')
    return {}
