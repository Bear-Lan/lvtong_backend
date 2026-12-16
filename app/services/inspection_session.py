"""同一车道的一份持久检测草稿。仅保存/广播数据，不派发设备命令。"""
from __future__ import annotations

import base64
import copy
import hashlib
import json
import math
import os
import threading
import time
import uuid
from contextlib import contextmanager
from pathlib import Path, PureWindowsPath
from urllib.parse import quote

from sqlalchemy import Column, Integer, MetaData, Table, Text, select, update
from app.services.ai_draft_policy import MANUAL_FIELDS, ai_change_allowed
from app.devices.lcd_photos import PHOTO_NAMES, put_completed_photo

metadata = MetaData()
MANUAL_PHOTO_FIELDS = {'head', 'tail', 'top', 'goods', 'evidence', 'license', 'passcode'}
session_table = Table('inspection_session', metadata,
                      Column('id', Integer, primary_key=True), Column('payload', Text, nullable=False))
_store = None


class SessionConflict(ValueError):
    pass


def _new_document(revision=0):
    return {'sessionId': uuid.uuid4().hex, 'revision': revision, 'phase': 'idle',
            'booking': {}, 'workflow': {}, 'draft': {}, 'geometryUrl': '',
            'updatedBy': '', 'submittedId': None, '_versions': {}, 'lcdPhotos': [], 'lcdCaptureTokens': {}}


def _sync_completed_photos(doc):
    """Single shots are final; 3D views are eligible only after geometry finishes."""
    if doc['phase'] != 'detecting':
        return
    draft = doc['draft']
    for key in ('head', 'tail', 'top'):
        put_completed_photo(doc, key, draft.get('captureThumbs', {}).get(key))
    geometry_ready = (doc.get('geometryCapture') or {}).get('state') in ('finished', 'ready')
    for key, field in (('3d', 'radarCloudImageUrl'), ('top', 'radarCloudTopImageUrl'),
                       ('side', 'radarCloudSideImageUrl')):
        put_completed_photo(doc, 'geometry:' + key, draft.get(field) if geometry_ready else '')


def _cloud_vehicle_size(geometry):
    """表单尺寸来自全部点云包络；仅调整录入宽度，保留原始测量数据。"""
    try:
        low, high = geometry['boundsMeters']['min'], geometry['boundsMeters']['max']
        if len(low) != 3 or len(high) != 3 or any(
                isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v)
                for v in [*low, *high]):
            return ''
        length, width, height = [b - a for a, b in zip(low, high)]
        if any(not math.isfinite(v) or v <= 0 for v in (length, width, height)):
            return ''
        return f'长{length:.2f}m|宽{min(width, 2.54):.2f}m|高{height:.2f}m'
    except (KeyError, TypeError, ValueError):
        return ''


class InspectionSessionStore:
    def __init__(self, engine, image_root):
        self.engine = engine
        self.image_root = Path(image_root).resolve()
        self.lock = threading.RLock()

    def initialize(self):
        session_table.create(self.engine, checkfirst=True)
        with self.lock, self.engine.begin() as conn:
            if conn.execute(select(session_table.c.id).where(session_table.c.id == 1)).first() is None:
                conn.execute(session_table.insert().values(id=1, payload=json.dumps(_new_document())))

    @contextmanager
    def transaction(self, include_connection=False):
        with self.lock, self.engine.begin() as conn:
            row = conn.execute(select(session_table.c.payload).where(session_table.c.id == 1).with_for_update()).scalar_one()
            doc = json.loads(row)
            yield (doc, conn) if include_connection else doc
            conn.execute(update(session_table).where(session_table.c.id == 1).values(
                payload=json.dumps(doc, ensure_ascii=False, allow_nan=False)))

    def snapshot(self):
        with self.lock, self.engine.connect() as conn:
            doc = json.loads(conn.execute(select(session_table.c.payload).where(session_table.c.id == 1)).scalar_one())
        doc.pop('_versions', None)
        return doc

    def assert_current(self, session_id):
        if session_id and self.snapshot()['sessionId'] != session_id:
            raise SessionConflict('本次检测已结束或切换，请刷新当前检测内容')

    def _touch(self, doc, actor=''):
        doc['revision'] += 1
        doc['updatedAt'] = int(time.time() * 1000)
        if actor:
            doc['updatedBy'] = actor

    def _share_image(self, reference):
        if not reference:
            return ''
        if not isinstance(reference, str):
            raise ValueError('图片引用必须是字符串')
        if reference.startswith('blob:'):
            raise ValueError('本地照片尚未上传，不能同步 blob 地址')
        raw = None
        if reference.startswith('data:image/'):
            if len(reference) > 48 * 1024 * 1024:
                raise ValueError('单张照片超过同步大小限制')
            raw = base64.b64decode(reference.split(',', 1)[1], validate=True)
        elif '/api/temp-images/' in reference:
            from app.services.temp_image_cache import get_for_persist, parse_temp_id
            entry = get_for_persist(parse_temp_id(reference))
            if entry is None:
                raise ValueError('图片缓存已失效，请重新拍摄或截图')
            raw = entry.data
        if raw is None:
            # 已上传的共享URL，去掉旧页面附加的时间戳。
            if '/api/images/' in reference:
                return '/api/images/' + reference.split('/api/images/', 1)[1].split('?', 1)[0]
            return reference
        return self._write_asset(raw, '.png' if raw.startswith(b'\x89PNG') else '.jpg')

    def _share_mobile_image(self, reference):
        """手机上传的磁盘路径转成所有终端都能读取的 URL，不回放采集命令。"""
        if not reference:
            return ''
        if reference.startswith(('/api/', 'http://', 'https://', 'data:', 'blob:')):
            return self._share_image(reference)
        path = Path(reference)
        if path.is_absolute() or PureWindowsPath(reference).is_absolute():
            try:
                relative = path.resolve().relative_to(self.image_root)
                return '/api/images/' + relative.as_posix()
            except ValueError:
                return '/api/image?path=' + quote(reference, safe='')
        return self._share_image(reference)

    def _write_asset(self, raw, suffix):
        digest = hashlib.sha256(raw).hexdigest()
        directory = self.image_root / 'session_assets'
        directory.mkdir(parents=True, exist_ok=True)
        target = directory / (digest + suffix)
        if not target.exists():
            temp = directory / (uuid.uuid4().hex + '.tmp')
            try:
                temp.write_bytes(raw)
                os.replace(temp, target)
            finally:
                temp.unlink(missing_ok=True)
        return '/api/images/session_assets/' + target.name

    def share_value(self, path, value):
        if path[0] == 'manualPhotos':
            if path[1] not in MANUAL_PHOTO_FIELDS or type(value) is not bool:
                raise ValueError('人工照片标记无效')
            return value
        if path[0] == 'manualFields':
            if path[1] not in MANUAL_FIELDS or type(value) is not bool:
                raise ValueError('人工字段标记无效')
            return value
        if path[0] == 'aiContext':
            if path[1] not in ('truck', 'license', 'load') or not isinstance(value, dict):
                raise ValueError('AI来源上下文无效')
            allowed = {'source', 'plateSource', 'stitchedSource', 'inputSource', 'hangSource', 'inputHangSource',
                       'ocrSource', 'hangOcrSource', 'container', 'strategy', 'wheelCount', 'baseRevision', 'ocrDone'}
            if set(value) - allowed:
                raise ValueError('AI来源字段无效')
            result = {}
            for key, entry in value.items():
                if key == 'strategy':
                    if path[1] != 'load' or entry not in ('scheme1_box', 'scheme2_other'):
                        raise ValueError('满载率策略无效')
                    result[key] = entry
                    continue
                if key == 'ocrDone':
                    if type(entry) is not bool: raise ValueError('OCR状态无效')
                    result[key] = entry
                    continue
                if key in ('wheelCount', 'baseRevision'):
                    if type(entry) is not int or entry < 0 or (key == 'wheelCount' and entry > 32):
                        raise ValueError('AI数值无效')
                    result[key] = entry
                else:
                    if not isinstance(entry, str): raise ValueError('AI图片来源无效')
                    result[key] = self._share_image(entry)
            return result
        if path[0] == 'aiMarks':
            if path[1] not in ('plate', 'truckType', 'containerType', 'goods', 'loadRate', 'weightRange', 'license', 'licenseGc') or not isinstance(value, str):
                raise ValueError('AI标记格式无效')
            if path[1] in ('license', 'licenseGc'):
                return self._share_image(value)
            if len(value) > 2048:
                raise ValueError('AI标记内容过长')
            return value
        if path[0] == 'panelImages':
            if path[1] not in ('body', 'transparent') or not isinstance(value, dict) or any(k not in ('1', '2', '3') for k in value):
                raise ValueError('面板图片字段无效')
            return {k: self._share_image(v) for k, v in value.items()}
        if path[0] in ('captureThumbs', 'licensePaths') or path[0] in ('radarHeadImageUrl', 'radarCloudImageUrl', 'radarCloudTopImageUrl', 'radarCloudSideImageUrl'):
            return self._share_image(value)
        if path == ['bookingDraft', 'radarImageUrl']:
            return self._share_image(value)
        if path[0] in ('captureLists', 'cropGoodsImages'):
            if not isinstance(value, list) or len(value) > 100:
                raise ValueError('照片列表无效或超过100张')
            return list(dict.fromkeys(self._share_image(v) for v in value if v))
        return copy.deepcopy(value)

    def _share_panel_image(self, reference):
        original = self._share_image(reference)
        if original.startswith('/api/images/session_assets/'):
            from app.services.panel_preview import ensure_preview
            from app.services.temp_image_cache import get, parse_temp_id
            entry = get(parse_temp_id(reference)) if reference.startswith('/api/temp-images/') else None
            ensure_preview(self.image_root, original.rsplit('/', 1)[1], entry.data if entry and entry.original_id and 0 < entry.preview_w <= 1600 and 0 < entry.preview_h <= 1600 else None)
        return original

    def patch(self, session_id, base_revision, changes, actor='', client_id=''):
        allowed = {'form', 'captureThumbs', 'captureLists', 'licensePaths', 'passcode',
                   'submitRemark', 'previousSelection', 'radarHeadImageUrl', 'radarCloudImageUrl', 'radarCloudTopImageUrl', 'radarCloudSideImageUrl', 'bookingDraft', 'cropGoodsImages', 'evidenceSourceKeys', 'panelImages', 'submissionDraft', 'aiMarks', 'manualFields', 'manualPhotos', 'aiContext'}
        if not isinstance(changes, list) or len(changes) > 100:
            raise ValueError('同步字段数量无效')
        with self.transaction() as doc:
            if doc['sessionId'] != session_id or doc['phase'] == 'submitted':
                raise SessionConflict('本次检测已结束或切换，请重新读取当前检测')
            if not isinstance(base_revision, int) or base_revision < 0 or base_revision > doc['revision']:
                raise ValueError('同步版本无效')
            prepared = []
            for change in changes:
                path = change.get('path')
                if (not isinstance(path, list) or len(path) not in (1, 2)
                        or path[0] not in allowed or any(not isinstance(k, str) or k.startswith('_') or k in ('__proto__', 'constructor', 'prototype') for k in path)):
                    raise ValueError('不支持的同步字段')
                key = '.'.join(path)
                containers = {'form', 'captureThumbs', 'captureLists', 'licensePaths', 'bookingDraft', 'panelImages', 'submissionDraft', 'aiMarks', 'manualFields', 'manualPhotos', 'aiContext'}
                if (path[0] in containers) != (len(path) == 2):
                    raise ValueError('同步字段结构无效')
                if path[0] in ('submitRemark', 'radarHeadImageUrl', 'radarCloudImageUrl', 'radarCloudTopImageUrl', 'radarCloudSideImageUrl') and not isinstance(change.get('value'), str):
                    raise ValueError('文本或图片字段格式无效')
                current = doc['draft']
                for k in path:
                    current = current.get(k) if isinstance(current, dict) else None
                value = self.share_value(path, change.get('value'))
                if change.get('origin') != 'ai' and doc['_versions'].get(key, 0) > base_revision and current != value:
                    raise SessionConflict('该内容已被其他设备修改，请刷新后核对再操作')
                prepared.append((path, key, value, change))
            contexts = {path[1]: value for path, _, value, _ in prepared if path[0] == 'aiContext'}
            wheels = contexts.get('truck', {}).get('wheelCount', 0)
            if wheels:
                # AI只识别轴数；业务车型始终使用服务器最新牌色，避免另一端改色的时序差。
                from app.services.truck_real_detect import wheel_count_to_truck_type
                latest_form = {**doc['draft'].get('form', {}), **{p[1]: v for p, _, v, c in prepared if p[0] == 'form' and c.get('origin') != 'ai'}}
                truck_type = wheel_count_to_truck_type(wheels, latest_form.get('plateColor', ''), latest_form.get('plate', ''))[0]
                prepared = [(p, k, truck_type, {**c, 'value': truck_type}) if c.get('origin') == 'ai' and p in (['form', 'truckType'], ['aiMarks', 'truckType']) else (p, k, v, c) for p, k, v, c in prepared]
            manual = doc['draft'].setdefault('manualFields', {})
            incoming_marks = {p[1]: v for p, _, v, _ in prepared if p[0] == 'aiMarks'}
            for path, _, value, change in prepared:
                if path[0] == 'manualFields' and value:
                    manual[path[1]] = True
                if path[0] == 'form' and path[1] in MANUAL_FIELDS and change.get('origin') != 'ai' and value not in ('', '--', None) and incoming_marks.get(path[1]) != value:
                    manual[path[1]] = True
            # 同次上传可以包含新透视图/货箱和AI结果，按即将保存的输入校验装载率来源。
            load_draft = {**doc['draft'], 'form': dict(doc['draft'].get('form', {})),
                          'panelImages': dict(doc['draft'].get('panelImages', {}))}
            for path, _, value, change in prepared:
                if (path in (['form', 'containerType'], ['panelImages', 'transparent'])
                        and (change.get('origin') != 'ai' or ai_change_allowed(doc, change, contexts))):
                    load_draft[path[0]][path[1]] = value
            load_doc = {**doc, 'draft': load_draft}
            load_strategy = None
            load_context = contexts.get('load') or doc['draft'].get('aiContext', {}).get('load', {})
            if ('strategy' in load_context
                    and any(c.get('origin') == 'ai' and c.get('aiGroup') == 'load' for _, _, _, c in prepared)):
                # 按服务器字典校验当前策略；同策略换类型不丢弃结果，异策略迟到结果不回填。
                code = load_draft['form'].get('containerType', '')
                name = ''
                if code:
                    from app.db.dictionary import DBDictionary
                    try:
                        name = next((r['type_name'] for r in DBDictionary().getAllContainerTypes()
                                     if str(r['type_code']) == str(code)), '')
                    except Exception:
                        name = None
                if name is not None:
                    from app.services.mask_loading_rate import is_box_container
                    load_strategy = 'scheme1_box' if is_box_container(name) else 'scheme2_other'
            prepared = [(p, k, v, c) for p, k, v, c in prepared
                        if c.get('origin') != 'ai' or ai_change_allowed(load_doc if c.get('aiGroup') == 'load' else doc, c, contexts, load_strategy)]
            self._touch(doc, actor)
            if client_id:
                doc['activeClientId'] = client_id
            original_license_paths = dict(doc['draft'].get('licensePaths', {}))
            for path, key, value, change in prepared:
                if path[0] == 'manualFields' and manual.get(path[1]): value = True
                if path[0] == 'manualPhotos' and doc['draft'].get('manualPhotos', {}).get(path[1]): value = True
                target = doc['draft']
                for k in path[:-1]:
                    target = target.setdefault(k, {})
                target[path[-1]] = value
                doc['_versions'][key] = doc['revision']
                if change.get('origin') != 'ai':
                    photo = path[1] if path[0] in ('captureThumbs', 'captureLists') else 'license' if path[0] == 'licensePaths' else None
                    if photo in MANUAL_PHOTO_FIELDS:
                        doc['draft'].setdefault('manualPhotos', {})[photo] = True
                        doc['_versions']['manualPhotos.' + photo] = doc['revision']
            # Keep adopted photo identity through accepted AI crop updates.
            # Manual replacements never inherit the old upload's identity.
            selection = doc.get('intakeSelection') or {}
            if selection.get('version') == 2:
                for path, _, value, change in prepared:
                    if change.get('origin') != 'ai' or path[0] != 'licensePaths' or path[1] not in ('license', 'licenseGc') or not value:
                        continue
                    kind = 'license_main' if path[1] == 'license' else 'license_trailer'
                    for photo in selection.get('photos', []):
                        if photo['kind'] == kind and original_license_paths.get(path[1]) in (photo['url'], photo.get('current_url', photo['url'])):
                            photo['current_url'] = value
            for field, protected in manual.items():
                if protected:
                    doc['draft'].setdefault('aiMarks', {})[field] = ''
                    doc['_versions']['manualFields.' + field] = doc['revision']
            # A stitched image is a completed user operation; streaming slots 1/2
            # must arrive through the capture-completed event instead.
            for path, _, value, _ in prepared:
                if path[0] == 'panelImages':
                    for slot in ('1', '2', '3'):
                        key = path[1] + ':' + slot
                        if key in PHOTO_NAMES and not value.get(slot):
                            put_completed_photo(doc, key, '')
                if path == ['panelImages', 'transparent']:
                    before = next((p['url'] for p in doc.get('lcdPhotos', [])
                                   if p['key'] == 'transparent:3'), '')
                    if value.get('3', '') != before:
                        put_completed_photo(doc, 'transparent:3', value.get('3', ''))
            _sync_completed_photos(doc)
        return self.snapshot()

    def record(self, event, data):
        with self.transaction() as doc:
            old_draft = copy.deepcopy(doc['draft'])
            if event in ('lcd_capture_started', 'lcd_capture_completed'):
                if doc['phase'] != 'detecting' or not data.get('sessionId') or data['sessionId'] != doc['sessionId']:
                    return
                key = data.get('key')
                if key not in PHOTO_NAMES or not data.get('token'):
                    return
                tokens = doc.setdefault('lcdCaptureTokens', {})
                if event == 'lcd_capture_started':
                    tokens[key] = data['token']
                elif tokens.get(key) == data['token']:
                    put_completed_photo(doc, key, self._share_panel_image(data['url']))
                else:
                    return
            elif event == 'booking_reset' or event == 'booking_rejected':
                revision = doc['revision']
                doc.clear()
                doc.update(_new_document(revision))
            elif event == 'booking_open':
                doc['phase'] = 'booking'
            elif event == 'booking_accepted':
                doc.setdefault('detectionStartedAt', int(time.time()))
                doc['phase'] = 'detecting'
                doc['workflow'] = {'step': 1, 'message': '', 'gateReleased': False, 'laneOccupied': True}
            elif event == 'detection_step':
                doc['workflow'].update({'step': data['step'], 'message': data.get('message', '')})
                if data.get('gateReleased'):
                    doc['workflow'].update(gateReleased=True, laneOccupied=False)
            elif event == 'lane_occupied':
                doc['workflow']['laneOccupied'] = bool(data.get('occupied'))
            elif event == 'image_ready':
                if doc['phase'] != 'detecting':
                    return
                if data.get('sessionId') and data['sessionId'] != doc['sessionId']:
                    return
                kind = data.get('imageType')
                if data.get('url') and kind in ('head', 'tail', 'top', 'goods', 'evidence', 'license'):
                    if data.get('origin') != 'manual' and doc['draft'].get('manualPhotos', {}).get(kind):
                        return
                    if data.get('origin') == 'manual':
                        doc['draft'].setdefault('manualPhotos', {})[kind] = True
                    doc['draft'].setdefault('captureThumbs', {})[kind] = self._share_image(data['url'])
                elif kind in ('body', 'transparent') and data.get('urls'):
                    image_group = doc.setdefault('images', {}).setdefault(kind, {})
                    for k, v in data['urls'].items():
                        if v:
                            image_group[str(k)] = self._share_panel_image(v)
                    doc['draft'].setdefault('panelImages', {})[kind] = copy.deepcopy(image_group)
            elif event == 'geometry':
                if doc['phase'] != 'detecting':
                    return
                shared = copy.deepcopy(data)
                if shared.get('capture') is not None:
                    doc['geometryCapture'] = copy.deepcopy(shared['capture'])
                for view in shared.get('views', {}).values():
                    view['imageUrl'] = self._share_image(view['imageUrl'])
                doc['geometryUrl'] = self._write_asset(json.dumps(shared, ensure_ascii=False, allow_nan=False).encode(), '.json')
                size = _cloud_vehicle_size(shared.get('geometry'))
                if size:
                    doc['draft'].setdefault('form', {})['size'] = size
                doc['draft']['radarCloudImageUrl'] = '' # 新点云不能提交上一帧的3D截图。
                # 与本帧三维坐标同源的正交视图，不依赖终端当前旋转角度。
                for view, field in (('top', 'radarCloudTopImageUrl'), ('side', 'radarCloudSideImageUrl')):
                    doc['draft'][field] = shared.get('views', {}).get(view, {}).get('imageUrl', '')
            elif event == 'geometry_status':
                doc['geometryCapture'] = data.get('capture')
            elif event == 'mobile_upload':
                data = dict(data)
                for field in ('head_image_path', 'body_image_path', 'tail_image_path', 'top_image_path',
                              'passcode_image_path', 'license_image_path1', 'license_image_path2'):
                    if data.get(field):
                        data[field] = self._share_mobile_image(data[field])
                for field in ('goods_image_path', 'evidences_image_path'):
                    if data.get(field):
                        data[field] = '|'.join(self._share_mobile_image(ref) for ref in data[field].split('|') if ref)
                if data.get('body_image_path'):
                    body_image = self._share_panel_image(data['body_image_path'])
                    doc.setdefault('images', {}).setdefault('body', {})['1'] = body_image
                    doc['draft'].setdefault('panelImages', {}).setdefault('body', {})['1'] = body_image
                    if doc['phase'] == 'detecting':
                        put_completed_photo(doc, 'body:1', body_image)
                for source, target in (('head_image_path', 'head'), ('tail_image_path', 'tail'), ('top_image_path', 'top'), ('passcode_image_path', 'passcode')):
                    if data.get(source):
                        doc['draft'].setdefault('manualPhotos', {})[target] = True
                        doc['draft'].setdefault('captureThumbs', {})[target] = data[source]
                for source, target in (('goods_image_path', 'goods'), ('evidences_image_path', 'evidence')):
                    if data.get(source):
                        doc['draft'].setdefault('manualPhotos', {})[target] = True
                        lists = doc['draft'].setdefault('captureLists', {})
                        lists[target] = list(dict.fromkeys(lists.get(target, []) + data[source].split('|')))
                        doc['draft'].setdefault('captureThumbs', {})[target] = lists[target][-1]
                for source, target in (('license_image_path1', 'license'), ('license_image_path2', 'licenseGc')):
                    if data.get(source):
                        doc['draft'].setdefault('manualPhotos', {})['license'] = True
                        doc['draft'].setdefault('licensePaths', {})[target] = data[source]
                        doc['draft']['licensePaths']['licenseStitched'] = ''
                        doc['draft'].setdefault('captureThumbs', {})['license'] = data[source]
                for source, target in (('phone', 'phone'), ('plate_number_gc', 'plateGc'), ('goods_type', 'goodsProductCode')):
                    if data.get(source):
                        doc['draft'].setdefault('form', {})[target] = data[source]
                if data.get('passcode', {}).get('valid'):
                    pc = data['passcode']
                    doc['draft']['passcode'] = copy.deepcopy(pc)
                    form = doc['draft'].setdefault('form', {})
                    form.update(plate=pc.get('vehicleDisplayId', ''), plateColor=pc.get('vehicleColorName', ''), weight=pc.get('exWeight', ''))
            if data.get('booking') is not None:
                doc['booking'] = copy.deepcopy(data['booking'])
            if data.get('activeClientId') and event in ('booking_open', 'booking_accepted'):
                doc['activeClientId'] = data['activeClientId']
            _sync_completed_photos(doc)
            self._touch(doc)
            for field, value in doc['draft'].items():
                old_value = old_draft.get(field)
                if isinstance(value, dict) and field in ('form', 'captureThumbs', 'licensePaths', 'captureLists', 'bookingDraft', 'panelImages', 'submissionDraft'):
                    for key, entry in value.items():
                        if not isinstance(old_value, dict) or old_value.get(key) != entry:
                            doc['_versions'][field + '.' + key] = doc['revision']
                elif old_value != value:
                    doc['_versions'][field] = doc['revision']
        return self.snapshot()

    def mark_submitted(self, session_id, record_id):
        with self.transaction(include_connection=True) as (doc, conn):
            if doc['sessionId'] != session_id:
                raise SessionConflict('检测会话已切换')
            if doc.get('intakeSelection'):
                from app.services.driver_intake import finalize_binding
                finalize_binding(conn, doc, record_id)
            doc['phase'], doc['submittedId'] = 'submitted', record_id
            self._touch(doc)
        return self.snapshot()


def configure_store(store):
    global _store
    _store = store


def get_store():
    return _store


def broadcast(snapshot):
    if snapshot:
        from app.websocket.handler import socketio
        socketio.emit('message', {'type': 'inspection_session', 'timestamp': int(time.time() * 1000), 'data': snapshot}, to='inspection_sessions')


def record_event(event, data=None):
    if _store is None:
        return
    import logging
    try:
        payload = dict(data or {})
        from app.api.booking import get_booking_state
        payload['booking'] = dict(get_booking_state())
        broadcast(_store.record(event, payload))
    except Exception:
        logging.getLogger(__name__).exception('检测会话保存失败：%s', event)
