"""周界左AI MJPEG只读转发，不调用相机控制或区域状态接口。"""
import logging
import re
from urllib.parse import urlsplit

import requests

log = logging.getLogger(__name__)


def validate_base(value):
    if not isinstance(value, str) or re.search(r'[\s\x00-\x1f\x7f]', value):
        raise ValueError('周界AI地址须为HTTP/HTTPS服务根地址')
    if not value:
        return ''
    p = urlsplit(value)
    if (p.scheme not in ('http', 'https') or not p.hostname or p.username or p.password
            or p.path not in ('', '/') or p.query or p.fragment or p.port == 0):
        raise ValueError('周界AI地址须为不含口令的HTTP/HTTPS服务根地址')
    return value.rstrip('/')


def service_base():
    from app.services.system_config import value
    import config
    key = 'PERIMETER_LEFT_BASE_URL'
    return validate_base(value('middleware.' + key, getattr(config, key, '')))


def _session():
    session = requests.Session()
    session.trust_env = False
    return session


def open_stream():
    base = service_base()
    if not base:
        raise ValueError('尚未配置此路周界AI服务')
    session, response = _session(), None
    try:
        response = session.get(base + '/stream.mjpg', stream=True, timeout=(2, 8), allow_redirects=False)
        content_type = response.headers.get('Content-Type', '')
        if response.status_code != 200 or not re.match(r'^multipart/x-mixed-replace\s*;', content_type, re.I):
            raise ValueError('周界AI未返回MJPEG视频流')
        boundary = re.search(r'boundary\s*=\s*(?:"([^"\r\n]+)"|([^;"\s]+))', content_type, re.I)
        if not boundary or len(boundary.group(1) or boundary.group(2)) > 200:
            raise ValueError('周界AI视频流缺少boundary')
        if '\r' in content_type or '\n' in content_type:
            raise ValueError('视频类型无效')
    except Exception:
        if response is not None:
            response.close()
        session.close()
        raise

    closed = False

    def close():
        nonlocal closed
        if not closed:
            closed = True
            response.close()
            session.close()

    def chunks():
        try:
            for chunk in response.iter_content(chunk_size=8192):
                if chunk:
                    yield chunk
        except requests.RequestException:
            log.warning('周界左AI视频流中断')
        finally:
            close()
    return content_type, chunks(), close
