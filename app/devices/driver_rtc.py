"""RTC credentials for the LCD, issued locally or obtained from the vendor."""
import hashlib
import re
import secrets
import time
from urllib.parse import urlsplit

import requests


class RtcConfigurationError(ValueError):
    pass


class DriverRtc:
    def __init__(self, settings):
        self.settings = settings
        self.mode = settings.get('rtcMode', 'external')
        self.http = requests.Session()
        self.http.trust_env = False

    @staticmethod
    def _url(value):
        try:
            parsed = urlsplit(value)
            return (parsed.scheme in ('http', 'https') and bool(parsed.hostname)
                    and parsed.username is None and parsed.password is None and not parsed.fragment)
        except (TypeError, ValueError):
            return False

    @property
    def configuration_error(self):
        cfg = self.settings
        if self.mode == 'external':
            if not self._url(cfg.get('tokenUrl', '')):
                return '尚未配置通话凭证接口'
        elif self.mode == 'vendor':
            if not self._url(cfg.get('tokenUrl', '')) or not cfg.get('platformAppId') or not cfg.get('platformAppSecret'):
                return '尚未配置厂商 Token 地址及签名凭据'
            if not self._url(cfg.get('padTokenUrl', '')) and not self._valid_project():
                return '尚未配置网页坐席 Token 接口或同项目声网证书'
        elif self.mode == 'local':
            if not self._valid_project():
                return '尚未配置声网 App ID 和 App 证书'
            if not cfg.get('deviceLicense'):
                return '尚未配置主板声网 License'
        else:
            return '主板 RTC 授权模式无效'
        try:
            pad_uid = int(cfg.get('padUid', '1000000001'))
            device_uid = int(cfg.get('deviceUid', '0'))
            if not 1 <= pad_uid <= 4294967295 or not 0 <= device_uid <= 4294967295 or pad_uid == device_uid:
                raise ValueError
        except (TypeError, ValueError):
            return '主板或网页坐席 UID 无效'
        return ''

    def _valid_project(self):
        return all(isinstance(self.settings.get(key), str) and
                   re.fullmatch(r'[a-fA-F0-9]{32}', self.settings[key])
                   for key in ('rtcAppId', 'rtcAppCertificate'))

    def _post(self, url, payload, headers=None):
        response = self.http.post(url, json=payload, headers=headers or {},
                                  timeout=(3, 5), allow_redirects=False)
        try:
            if response.status_code != 200:
                raise RtcConfigurationError('通话凭证接口返回失败')
            body = response.json()
            if not isinstance(body, dict):
                raise RtcConfigurationError('通话凭证回执格式无效')
            return body
        finally:
            response.close()

    def _local_token(self, app_id, room, uid):
        from agora_token_builder import RtcTokenBuilder
        return RtcTokenBuilder.buildTokenWithUid(app_id, self.settings['rtcAppCertificate'],
                                                room, uid, 1, int(time.time()) + 600)

    def credentials(self, serial_number, room):
        if self.configuration_error:
            raise RtcConfigurationError(self.configuration_error)
        cfg = self.settings
        uid = int(cfg.get('padUid', '1000000001'))
        if self.mode == 'external':
            headers = {'Authorization': 'Bearer ' + cfg['tokenKey']} if cfg.get('tokenKey') else {}
            data = self._post(cfg['tokenUrl'], {'serialNumber': serial_number, 'roomId': room, 'padUid': uid}, headers)
        elif self.mode == 'local':
            app_id = cfg['rtcAppId']
            data = {'appId': app_id, 'padToken': self._local_token(app_id, room, uid),
                    'deviceToken': self._local_token(app_id, room, int(cfg.get('deviceUid', '0')))}
        else:
            headers = {'appid': cfg['platformAppId'], 'nonce': secrets.token_hex(12),
                       'timestamp': str(int(time.time() * 1000))}
            source = ''.join(key + '=' + headers[key] + '&' for key in sorted(headers))
            source += 'appSecret=' + cfg['platformAppSecret']
            headers['signature'] = hashlib.md5(source.encode()).hexdigest().upper()
            reply = self._post(cfg['tokenUrl'], {'roomId': room}, headers)
            vendor = reply.get('data')
            if type(reply.get('code')) is not int or reply['code'] != 0 or not isinstance(vendor, dict):
                raise RtcConfigurationError('厂商未签发有效的设备 Token')
            app_id = vendor.get('appId')
            if cfg.get('padTokenUrl'):
                auth = {'Authorization': 'Bearer ' + cfg['padTokenKey']} if cfg.get('padTokenKey') else {}
                pad = self._post(cfg['padTokenUrl'], {'roomId': room, 'uid': uid, 'appId': app_id}, auth)
                if pad.get('appId') != app_id:
                    raise RtcConfigurationError('设备与网页坐席不属于同一个声网项目')
                pad_token = pad.get('token')
            else:
                if app_id != cfg['rtcAppId']:
                    raise RtcConfigurationError('设备与网页坐席不属于同一个声网项目')
                pad_token = self._local_token(app_id, room, uid)
            data = {'appId': app_id, 'padToken': pad_token, 'deviceToken': vendor.get('token')}
        if not all(isinstance(data.get(key), str) and data[key] for key in ('appId', 'padToken', 'deviceToken')):
            raise RtcConfigurationError('通话凭证字段不完整')
        return {**{key: data[key] for key in ('appId', 'padToken', 'deviceToken')}, 'roomId': room, 'padUid': uid}

    def device_license(self):
        if self.mode != 'local' or self.configuration_error:
            raise RtcConfigurationError('尚未配置自有设备授权')
        return {'appId': self.settings['rtcAppId'], 'license': self.settings['deviceLicense']}
