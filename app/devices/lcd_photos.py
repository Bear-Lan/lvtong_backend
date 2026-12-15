"""Read only current-session inspection photos for LCD presentation."""
import base64
from pathlib import Path
from urllib.parse import unquote, urlsplit


PHOTO_NAMES = {'head': '车头照片', 'tail': '车尾照片', 'top': '车顶照片',
               'body:1': '车身照片', 'transparent:1': '透视影像',
               'transparent:2': '透视影像', 'transparent:3': '透视影像',
               'geometry:3d': '三维长宽高截图', 'geometry:top': '三维俯视图',
               'geometry:side': '三维侧视图'}


def put_completed_photo(document, key, reference):
    """Append in completion order; replace the same category in place, never duplicate it."""
    if key not in PHOTO_NAMES:
        raise ValueError('不支持的LCD照片类别')
    photos = document.setdefault('lcdPhotos', [])
    existing = next((i for i, item in enumerate(photos) if item['key'] == key), None)
    if not reference:
        if existing is not None:
            photos.pop(existing)
        return
    photo = {'key': key, 'name': PHOTO_NAMES[key], 'url': reference}
    if existing is None:
        photos.append(photo)
    else:
        photos[existing] = photo


def inspection_photos(snapshot):
    # Do not fall back to progressive panel images, including old sessions from
    # before this version: the existence of a frame does not prove completion.
    return [(name, url) for _, name, url in inspection_photo_entries(snapshot)]


def inspection_photo_entries(snapshot):
    """Stable category IDs remain distinct even when several photos share a label."""
    return [(item['key'], PHOTO_NAMES[item['key']], item['url']) for item in snapshot.get('lcdPhotos', [])
            if item.get('key') in PHOTO_NAMES and isinstance(item.get('url'), str) and item['url']]


def lcd_image(reference, image_root):
    """No external HTTP fetches or arbitrary local paths from shared draft data."""
    path = urlsplit(reference).path
    if path.startswith('/api/images/'):
        root = Path(image_root).resolve()
        target = (root / unquote(path[len('/api/images/'):])).resolve()
        if not target.is_relative_to(root) or not target.is_file():
            raise ValueError('图片不在共享图片目录内或不存在')
        if target.stat().st_size > 32 * 1024**2:
            raise ValueError('图片过大')
        raw = target.read_bytes()
    elif path.startswith('/api/temp-images/'):
        from app.services.temp_image_cache import get
        entry = get(path.rsplit('/', 1)[-1])
        if entry is None:
            raise ValueError('图片缓存已失效')
        raw = entry.data
    else:
        raise ValueError('图片尚未保存到共享目录')
    import cv2
    import numpy as np
    image = cv2.imdecode(np.frombuffer(raw, dtype=np.uint8), cv2.IMREAD_COLOR)
    if image is None:
        raise ValueError('无法解码图片')
    height, width = image.shape[:2]
    scale = min(1, 1280 / max(width, height))
    if scale < 1:
        image = cv2.resize(image, (max(1, round(width * scale)), max(1, round(height * scale))))
    ok, encoded = cv2.imencode('.jpg', image, [cv2.IMWRITE_JPEG_QUALITY, 80])
    if not ok or encoded.nbytes > 1_500_000:
        raise ValueError('LCD 图片编码失败或过大')
    return base64.b64encode(encoded.tobytes()).decode('ascii')
