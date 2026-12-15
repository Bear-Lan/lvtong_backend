"""司机资料 LCD 屏显，使用控制板局域网 /display 接口。"""
import base64
import copy
import logging
import math
import re
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

import requests

from app.services.system_config import value
from app.devices.lcd_photos import inspection_photo_entries, lcd_image


logger = logging.getLogger(__name__)
logger.setLevel(logging.INFO)
DEFAULT_LINES = ('绿通司机请扫码', '请提交行驶证和货物照片')
DEFAULT_TIMEOUT = 60
RESULT_TIMEOUT = 86400  # 厂家协议支持以24小时秒数设置长时显示。
RESULT_TEXTS = {0: '检验合格，请通行', 1: '检验不合格，请缴费通行'}
PROMPTS = {
    1: '绿通司机请用微信扫码，自助拍摄并上传行驶证和货物照',
    3: '请拍 拖车行驶证',
    4: '请拍 挂车行驶证',
    5: '行驶证不清晰，请重拍',
    6: '检验合格，请通行',
}
MANUAL_PROMPTS = (3, 4, 5)
RETAKE_PROMPTS = {
    'license_main': '行驶证不清晰，请重新拍照',
    'license_trailer': '挂车证不清晰，请重新拍照',
    'goods': '货物照不清晰，请重新拍照',
}


class DisplayUnavailable(RuntimeError):
    pass


def normalize_result_image(image):
    if image is None or image == '':
        return ''
    if not isinstance(image, str) or len(image) > 2_000_100 or not image.startswith('data:image/jpeg;base64,'):
        raise ValueError('结果截图须为不超过1.5MB的JPEG图片')
    encoded = image.split(',', 1)[1]
    try:
        raw = base64.b64decode(encoded, validate=True)
    except ValueError as exc:
        raise ValueError('结果截图编码无效') from exc
    if not raw.startswith(b'\xff\xd8\xff') or not raw.endswith(b'\xff\xd9') or len(raw) > 1_500_000:
        raise ValueError('结果截图须为不超过1.5MB的JPEG图片')
    return encoded


class DriverIntakeDisplay:
    def __init__(self, sessions, device=None, reasons=None):
        self.sessions = sessions
        # 生产传入下屏 .133、上屏 .134；保留单设备入参以兼容既有调用。
        devices = device if isinstance(device, (list, tuple)) else [device]
        devices = [item for item in devices if isinstance(item, dict)] or [{}]
        device = devices[0]
        config = device.get('config')
        config = config if isinstance(config, dict) else {}
        host = device.get('ip_address')
        port = config.get('httpPort', device.get('port') or 7788)
        fallback_url = value('intake.displayUrl', '')
        self.urls = tuple(
            f"http://{item.get('ip_address')}:{((item.get('config') if isinstance(item.get('config'), dict) else {}).get('httpPort', item.get('port') or 7788))}/display"
            for item in devices if item.get('ip_address')
        ) or ((fallback_url,) if fallback_url else ())
        # 兼容 API 的可用性判断；实际下发始终遍历所有 urls。
        self.url = self.urls[0] if self.urls else ''
        self._lower_url = self.urls[0] if devices[0].get('ip_address') else ''
        self._upper_url = self.urls[-1] if len(devices) > 1 and devices[1].get('ip_address') else ''
        self.qr_content = config.get('qrContent', '')
        image_path = config.get('qrImagePath', 'assets/driver-board/mini-program-qrcode.png' if host else '')
        if not self.qr_content and image_path:
            try:
                image = (Path(__file__).resolve().parents[2] / image_path).read_bytes()
                if not image or len(image) > 1_500_000:
                    raise ValueError('二维码图片大小无效')
                self.qr_content = base64.b64encode(image).decode('ascii')
            except (OSError, ValueError, TypeError):
                logger.error('主板二维码图片读取失败，请核对 devices 中的 qrImagePath')
        if not self.qr_content and not image_path:
            self.qr_content = value('intake.displayQrContent', '')
        self.reason_names = {str(row['code']): row['value'] for row in (reasons or [])
                             if 'code' in row and isinstance(row.get('value'), str)}
        self.prompts = dict(PROMPTS)
        voice_prompts = config.get('voicePrompts')
        for key, text in (voice_prompts if isinstance(voice_prompts, dict) else {}).items():
            if str(key).isdigit() and int(key) in PROMPTS and isinstance(text, str) and text.strip():
                self.prompts[int(key)] = text.strip()
        self.default_lines = config.get('defaultLines', DEFAULT_LINES)
        if (not isinstance(self.default_lines, (list, tuple)) or len(self.default_lines) != 2
                or not all(isinstance(line, str) for line in self.default_lines)):
            self.default_lines = DEFAULT_LINES
        self.arrival_distance = (value('scheduler.workflow', {}) or {}).get('lcdArrivalDistanceMeters', 5)
        self._http = requests.Session()
        self._http.trust_env = False  # 控制板请求直接走现场网络。
        # 每个屏幕独立连接池，避免并发修改同一个 Session 的状态。
        self._screen_http = {}
        for url in self.urls[1:]:
            session = requests.Session()
            session.trust_env = False
            parts = urlsplit(url)
            self._screen_http[(parts.scheme, parts.netloc)] = session
        self._lock = threading.Lock()
        self._next_refresh = 0.0
        self._holding_result = False
        self._held_frames = {}
        self._held_refresh = {}
        self._last_frames = {}
        self._result_session_id = None
        self._arrival_played = False
        self._arrival_session_id = None
        self._arrival_lock = threading.Lock()
        self._stopped = threading.Event()
        self._thread = None
        self._presentation_key = None
        self._slide_index = 0
        self._last_slide_key = None
        self._photo_cache = {}
        self._qr_refresh = 0.0
        self._qr_notice_until = 0.0
        self._qr_notice = None

    @property
    def configured(self):
        return bool(self.url and self.qr_content)

    def start(self):
        if self.configured and self._thread is None:
            self._thread = threading.Thread(target=self._run, name='driver-intake-display', daemon=True)
            self._thread.start()

    def stop(self):
        self._stopped.set()

    def _frame_body(self, lines, timeout, *, qr=True, image=None):
        # Cmd 125 模板可将前两行文字与二维码同时显示。
        body = {
            'Cmd': 125,
            'DateTime': datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
            'info': {'line1': lines[0], 'line2': lines[1], 'line3': '', 'line4': '',
                     'qrcode': image if image is not None else self.qr_content if qr else '',
                     'picUrl': '', 'audio': '', 'timeout': timeout},
        }
        return body

    def _send(self, lines, timeout, *, qr=True, image=None, urls=None):
        body = self._frame_body(lines, timeout, qr=qr, image=image)
        accepted = self._post_all('/display', body, urls=urls)
        for url in accepted:
            self._last_frames[url] = copy.deepcopy(body)

    def _post(self, url, body):
        response = None
        try:
            parts = urlsplit(url)
            http = self._screen_http.get((parts.scheme, parts.netloc), self._http)
            response = http.post(url, json=body, timeout=(2, 2), allow_redirects=False)
            if response.status_code != 200:
                raise DisplayUnavailable('显示屏未返回成功回执，请稍后重试')
            reply = response.json()
        except (requests.RequestException, ValueError) as exc:
            raise DisplayUnavailable('未收到显示屏的有效回执，请检查连接后重试') from exc
        finally:
            if response is not None:
                response.close()
        result = reply.get('result') if isinstance(reply, dict) else None
        code = result.get('code') if isinstance(result, dict) else result
        if type(code) is not int:
            raise DisplayUnavailable('未收到显示屏的有效回执，请检查连接后重试')
        if code != 0:
            raise DisplayUnavailable('显示屏未接受提示，请稍后重试')

    def _post_all(self, path, body, *, urls=None):
        """同批并发下发，不等待一屏回执才启动另一屏；不重试播放命令。"""
        batch = uuid.uuid4().hex[:12]
        targets = self.urls if urls is None else tuple(urls)
        started = time.monotonic()

        def send(display_url):
            parts = urlsplit(display_url)
            sent = time.monotonic()
            logger.info('LCD batch=%s host=%s path=%s start offset_ms=%.1f',
                        batch, parts.hostname, path, (sent - started) * 1000)
            try:
                self._post(urlunsplit(parts._replace(path=path)), body)
            except DisplayUnavailable as exc:
                logger.warning('LCD batch=%s host=%s path=%s failed elapsed_ms=%.1f: %s',
                               batch, parts.hostname, path, (time.monotonic() - sent) * 1000, exc)
                return False
            logger.info('LCD batch=%s host=%s path=%s acknowledged elapsed_ms=%.1f',
                        batch, parts.hostname, path, (time.monotonic() - sent) * 1000)
            return True

        if len(targets) > 1:
            with ThreadPoolExecutor(max_workers=len(targets), thread_name_prefix='lcd-send') as pool:
                results = list(pool.map(send, targets))
        else:
            results = [send(url) for url in targets]
        if results and not any(results):
            raise DisplayUnavailable('所有显示屏均未收到有效回执，请检查连接后重试')
        return tuple(url for url, ok in zip(targets, results) if ok)

    def _play_text(self, text):
        self._post_all('/playText', {'soundText': text})

    def play_prompt(self, step):
        self.play_text(self.prompts[step])

    def play_text(self, text):
        if not self.url:
            raise DisplayUnavailable('主板尚未配置')
        if not isinstance(text, str) or not text.strip() or len(text) > 500 or re.search(r'[\x00-\x1f\x7f]', text):
            raise ValueError('请输入1至500字的播报文字')
        with self._lock:
            self._play_text(text.strip())

    def request_retake(self, kind):
        if not isinstance(kind, str) or kind not in RETAKE_PROMPTS:
            raise ValueError('请选择行驶证、挂车证或货物照')
        if not self.url:
            raise DisplayUnavailable('主板尚未配置')
        text = RETAKE_PROMPTS[kind]
        errors = []
        with self._lock:
            snapshot = self.sessions.snapshot()
            if snapshot.get('phase') != 'detecting' or self._holding_result:
                raise ValueError('请在当前检测流程中发送重拍提示')
            self._prepare_presentation(snapshot)
            try:
                self._send((text, self.default_lines[1]), DEFAULT_TIMEOUT,
                           urls=self._qr_targets(snapshot))
                self._qr_notice = (text, self.default_lines[1])
                self._qr_notice_until = time.monotonic() + DEFAULT_TIMEOUT
                self._qr_refresh = self._qr_notice_until
                if snapshot.get('phase') != 'detecting':
                    self._next_refresh = self._qr_notice_until
            except DisplayUnavailable as exc:
                errors.append(f'屏幕文字更新失败（{exc}）')
            try:
                self._play_text(text)
            except DisplayUnavailable as exc:
                errors.append(f'语音提示发送失败（{exc}）')
        if errors:
            raise DisplayUnavailable('，'.join(errors))
        return text

    def on_distance(self, distance):
        if not self.url or type(distance) not in (int, float) or not math.isfinite(distance) or distance < 0:
            return
        try:
            session = self.sessions.snapshot()
        except Exception:
            logger.exception('读取检测流程失败，跳过主板到车播报')
            return
        with self._arrival_lock:
            session_id = session.get('sessionId') if session.get('phase') == 'detecting' else None
            if session_id != self._arrival_session_id:
                self._arrival_session_id = session_id
                self._arrival_played = False
            if not session_id:
                return
            if distance == 0:
                return
            if self._arrival_played or distance > self.arrival_distance:
                return
            self._arrival_played = True
        self._background(self._play_arrival, session_id)

    def _play_arrival(self, session_id):
        with self._lock:
            session = self.sessions.snapshot()
            if session.get('phase') == 'detecting' and session.get('sessionId') == session_id:
                # 单次TTS请求内完整重复三遍，避免连续发三条被设备抢占/覆盖。
                self._play_text('。'.join([self.prompts[1].rstrip('。')] * 3) + '。')

    def after_submission(self, result_status, reason=None, image=''):
        if self.url:
            # Snapshot roles before the browser immediately resets the session.
            snapshot = self.sessions.snapshot()
            targets = self._qr_targets(snapshot)
            self._background(self._show_result, result_status, str(reason), image, targets, snapshot.get('sessionId'))

    def _show_result(self, result_status, reason, image='', targets=None, session_id=None):
        text = RESULT_TEXTS[1 if result_status == 1 else 0]
        with self._lock:
            current = self.sessions.snapshot()
            if session_id and current.get('phase') in ('detecting', 'submitted') and current.get('sessionId') != session_id:
                logger.info('LCD 丢弃旧会话排队结果 session=%s', session_id)
                return
            self._holding_result = True
            self._result_session_id = session_id
            self._held_frames = copy.deepcopy(self._last_frames)
            for url in targets or self._qr_targets(current):
                self._held_frames[url] = self._frame_body((text, ''), RESULT_TIMEOUT, image=image)
            for body in self._held_frames.values():
                body['info']['timeout'] = RESULT_TIMEOUT
            self._held_refresh = {}
            self._refresh_held()
            logger.info('LCD 结果播报 session=%s result=%s hosts=%s', session_id, result_status, self.urls)
            latest = self.sessions.snapshot()
            if latest.get('phase') == 'detecting' and latest.get('sessionId') != session_id:
                logger.info('LCD 跳过已结束会话的结果播报 session=%s', session_id)
                return
            # 屏显失败也继续独立播报；两屏同批发送，不自动重试音频。
            self._play_text(text)

    def _refresh_held(self):
        for url, body in self._held_frames.items():
            latest = self.sessions.snapshot()
            if latest.get('phase') == 'detecting' and latest.get('sessionId') != self._result_session_id:
                return
            if time.monotonic() < self._held_refresh.get(url, 0):
                continue
            try:
                payload = copy.deepcopy(body)
                payload['DateTime'] = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
                self._post_all('/display', payload, urls=(url,))
                self._last_frames[url] = copy.deepcopy(body)
                # 定期续期相同内容，不切换照片、不重复播报，避免一天后设备自行恢复。
                self._held_refresh[url] = time.monotonic() + RESULT_TIMEOUT / 2
            except DisplayUnavailable as exc:
                self._held_refresh[url] = time.monotonic() + 5
                logger.warning('LCD 结果画面保持失败 host=%s: %s', urlsplit(url).hostname, exc)
        self._next_refresh = min(self._held_refresh.values(), default=time.monotonic() + 2)

    def _qr_targets(self, snapshot):
        large = (snapshot.get('booking') or {}).get('vehicle_type') == 'large'
        target = self._upper_url if large else self._lower_url
        return (target,) if target else self.urls[:1]

    def _prepare_presentation(self, snapshot):
        key = (snapshot.get('sessionId'), (snapshot.get('booking') or {}).get('vehicle_type'))
        if key != self._presentation_key:
            self._presentation_key = key
            self._slide_index = 0
            self._last_slide_key = None
            self._photo_cache.clear()
            self._qr_refresh = self._qr_notice_until = 0
            self._next_refresh = 0
            logger.info('LCD 检测分屏 session=%s vehicle_type=%s qr=%s',
                        key[0], key[1], self._qr_targets(snapshot))

    def _refresh_detection(self, snapshot, now):
        self._prepare_presentation(snapshot)
        qr_targets = self._qr_targets(snapshot)
        photos_targets = tuple(url for url in self.urls if url not in qr_targets)
        if now >= self._qr_refresh:
            lines = self._qr_notice if now < self._qr_notice_until else self.default_lines
            try:
                self._send(lines, DEFAULT_TIMEOUT, urls=qr_targets)
                self._qr_refresh = time.monotonic() + 30
            except DisplayUnavailable:
                logger.warning('LCD 二维码屏下发失败，继续更新照片屏')
        if now < self._next_refresh:
            return
        self._next_refresh = time.monotonic() + 2  # Retry on failure; successful display gets a full 5 seconds.
        if not photos_targets:
            return
        photos = inspection_photo_entries(snapshot)
        keys = [key for key, _, _ in photos]
        self._slide_index = keys.index(self._last_slide_key) + 1 if self._last_slide_key in keys else 0
        # Keep only current refs, so live body/X-ray updates cannot grow memory indefinitely.
        refs = {ref for _, _, ref in photos}
        self._photo_cache = {ref: data for ref, data in self._photo_cache.items() if ref in refs}
        for offset in range(len(photos)):
            index = (self._slide_index + offset) % len(photos)
            key, name, ref = photos[index]
            try:
                encoded = self._photo_cache.get(ref)
                if encoded is None:
                    from app.services.panel_preview import run_image_task
                    encoded = run_image_task(lambda: lcd_image(ref, self.sessions.image_root))
                    self._photo_cache[ref] = encoded
            except (ValueError, OSError):
                logger.warning('LCD 跳过不可用检测图片 name=%s', name)
                continue
            current = self.sessions.snapshot()
            if (current.get('sessionId') != snapshot.get('sessionId') or current.get('phase') != 'detecting'
                    or (key, name, ref) not in inspection_photo_entries(current)):
                self._next_refresh = 0
                return
            self._send((name, '绿通快检查验结果'), DEFAULT_TIMEOUT,
                       image=encoded, urls=photos_targets)
            self._slide_index = index + 1
            self._last_slide_key = key
            self._next_refresh = time.monotonic() + 5
            return
        self._send(('等待检测照片', '绿通快检查验结果'), DEFAULT_TIMEOUT,
                   qr=False, urls=photos_targets)
        self._next_refresh = time.monotonic() + 5

    def _background(self, operation, *args):
        def run():
            try:
                operation(*args)
            except Exception:
                logger.exception('主板自动提示失败')

        threading.Thread(target=run, name='lcd-announcement', daemon=True).start()

    def refresh(self):
        with self._lock:
            now = time.monotonic()
            snapshot = self.sessions.snapshot()
            if (self._holding_result and snapshot.get('phase') == 'detecting'
                    and snapshot.get('sessionId') != self._result_session_id):
                self._holding_result = False
                self._held_frames.clear()
                self._held_refresh.clear()
                self._last_frames.clear()
                self._result_session_id = None
            if self._holding_result:
                self._refresh_held()
                return
            if snapshot.get('phase') == 'submitted':
                # 提交事件已落库、结果任务尚未取锁时，不能先把照片屏刷回空闲。
                return
            if snapshot.get('phase') == 'detecting':
                self._refresh_detection(snapshot, now)
                return
            if self._presentation_key is not None:
                self._presentation_key = None
                self._photo_cache.clear()
                self._next_refresh = 0
            if now >= self._next_refresh:
                self._next_refresh = now + 10
                self._send(self.default_lines, DEFAULT_TIMEOUT)
                self._next_refresh = time.monotonic() + 30

    def _run(self):
        while not self._stopped.is_set():
            try:
                self.refresh()
            except DisplayUnavailable as exc:
                logger.warning('司机资料显示屏刷新失败：%s', exc)
            except Exception:
                logger.exception('司机资料显示屏刷新异常')
            delay = max(0.05, min(2, self._next_refresh - time.monotonic()))
            self._stopped.wait(delay)
