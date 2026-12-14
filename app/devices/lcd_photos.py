"""Read only current-session inspection photos for LCD presentation."""
import base64
from pathlib import Path
from urllib.parse import unquote, urlsplit


def inspection_photos(snapshot):
    draft = snapshot.get('draft') or {}
    thumbs = draft.get('captureThumbs') or {}
    panels = draft.get('panelImages') or {}
    photos = [(label, thumbs.get(key)) for key, label in
              (('head', '车头照片'), ('tail', '车尾照片'))]
    photos += [('车身照片', (panels.get('body') or {}).get('1')),
               ('车顶照片', thumbs.get('top')),
               ('三维长宽高截图', draft.get('radarCloudImageUrl'))]
    for key, label in (('radarCloudTopImageUrl', '三维俯视图'),
                       ('radarCloudSideImageUrl', '三维侧视图')):
        photos.append((label, draft.get(key)))
    photos += [('透视图 ' + str(key), ref) for key, ref in
               sorted((panels.get('transparent') or {}).items())]
    return [(name, ref) for name, ref in photos if isinstance(ref, str) and ref]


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
