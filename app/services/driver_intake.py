"""本站司机资料缓存、增量同步和人工关联。仅通过内网连接 AI 接收服务。"""
from __future__ import annotations
import copy
import hashlib
import json
import os
from pathlib import Path
import re
import threading
import time
import uuid

import requests
from sqlalchemy import Column, Integer, MetaData, String, Table, Text, select, update, delete
from app.services.inspection_session import SessionConflict
from app.services.system_config import value

metadata = MetaData()
records = Table('driver_intake_record', metadata,
    Column('key', String(140), primary_key=True), Column('station_id', String(64), nullable=False),
    Column('uuid', String(36), nullable=False), Column('received_at', Integer, nullable=False),
    Column('payload', Text, nullable=False))
sync_state = Table('driver_intake_sync', metadata,
    Column('station_id', String(64), primary_key=True), Column('source_id', String(36), nullable=False),
    Column('cursor', Integer, nullable=False), Column('last_success', Integer), Column('last_error', Text, nullable=False))
bindings = Table('driver_intake_binding', metadata,
    Column('key', String(140), primary_key=True), Column('session_id', String(64), nullable=False),
    Column('submitted_id', Integer), Column('actor', String(128), nullable=False))
audit = Table('driver_intake_audit', metadata,
    Column('id', String(36), primary_key=True), Column('session_id', String(64), nullable=False),
    Column('payload', Text, nullable=False))


def record_key(station, rid):
    return station + ':' + rid


def normalized_plate(plate):
    # Whitespace/case only: do not silently guess OCR character substitutions.
    return re.sub(r'\s+', '', str(plate or '')).upper()


def finalize_binding(conn, doc, record_id):
    if not doc.get('intakeSelection'):
        return
    selection = doc['intakeSelection']
    if selection.get('version') == 2:
        keys = {record_key(p['station_id'], p['uuid']) for p in selection.get('photos', [])
                if photo_in_draft(doc['draft'], p)}
        conn.execute(delete(bindings).where(bindings.c.session_id == doc['sessionId'],
            bindings.c.submitted_id.is_(None), bindings.c.key.not_in(keys)))
    conn.execute(update(bindings).where(bindings.c.session_id == doc['sessionId']).values(submitted_id=record_id))


def photo_in_draft(draft, photo):
    url = photo['url']
    if photo['kind'] == 'goods':
        return url in draft.get('captureLists', {}).get('goods', []) or url == draft.get('captureThumbs', {}).get('goods')
    slot = 'license' if photo['kind'] == 'license_main' else 'licenseGc'
    return draft.get('licensePaths', {}).get(slot) in (url, photo.get('current_url', url))


class IntakeClient:
    def __init__(self, base, key, ca=True):
        from urllib.parse import urlsplit
        p = urlsplit(base)
        if p.scheme not in ('http', 'https') or not p.hostname or p.username or p.password or p.query or p.fragment:
            raise ValueError('AI接收服务地址无效')
        if len(key) < 32:
            raise ValueError('尚未配置AI接收服务只读凭证')
        self.base, self.key, self.ca = base.rstrip('/'), key, ca

    def get(self, path, stream=False):
        with requests.Session() as session:
            session.trust_env = False
            response = session.get(self.base + path, headers={'Authorization': 'Bearer ' + self.key},
                timeout=(5, 20), allow_redirects=False, verify=self.ca, stream=stream)
        if response.status_code == 409:
            response.close()
            raise SourceReset()
        if response.status_code != 200:
            response.close()
            raise RuntimeError('AI接收服务HTTP ' + str(response.status_code))
        return response

    def changes(self, source, cursor):
        from urllib.parse import urlencode
        with self.get('/api/v1/changes?' + urlencode({'source_id': source, 'cursor': cursor, 'limit': 100})) as response:
            body = response.json()
        if body.get('code') != 'OK' or not isinstance(body.get('data'), dict):
            raise ValueError('接收服务响应无效')
        return body['data']

    def photo(self, rid, photo_id):
        return self.get(f'/api/v1/records/{rid}/photos/{photo_id}', stream=True)


class SourceReset(Exception):
    pass


class DriverIntake:
    def __init__(self, sessions, image_root, settings=None, client=None):
        self.sessions, self.engine = sessions, sessions.engine
        self.root = Path(image_root).resolve() / 'driver-intake'
        self.root.mkdir(parents=True, exist_ok=True)
        self.cfg = settings or {'enabled': value('intake.enabled', False), 'station_id': value('intake.station_id', ''),
            'base_url': value('intake.base_url', ''), 'window_seconds': value('intake.windowSeconds', 480),
            'poll_seconds': value('intake.pollIntervalSec', 2)}
        self.client = client
        self.stop_event = threading.Event()
        self.thread = None
        self.lock = threading.RLock()
        metadata.create_all(self.engine)
        station = self.cfg['station_id']
        if station:
            with self.engine.begin() as conn:
                if conn.execute(select(sync_state).where(sync_state.c.station_id == station)).first() is None:
                    conn.execute(sync_state.insert().values(station_id=station, source_id='', cursor=0, last_error=''))

    def connection(self):
        if self.client is None:
            secret_file = Path(os.environ.get('INTAKE_CONNECTION_FILE',
                str(Path(__file__).resolve().parents[2] / 'config/intake.local.json')))
            secret = json.loads(secret_file.read_text()) if secret_file.exists() else {}
            self.client = IntakeClient(self.cfg['base_url'], os.environ.get('INTAKE_READ_KEY', secret.get('read_key', '')),
                os.environ.get('INTAKE_CA_BUNDLE', secret.get('ca_bundle', '')) or True)
        return self.client

    def photo_path(self, item, photo):
        return self.root / item['station_id'] / item['uuid'] / (photo['id'] + '.jpg')

    def photo_url(self, item, photo):
        relative = self.photo_path(item, photo).relative_to(self.sessions.image_root)
        return '/api/images/' + relative.as_posix()

    def valid_photo(self, item, photo):
        p = self.photo_path(item, photo)
        return p.is_file() and p.stat().st_size == photo['size'] and hashlib.sha256(p.read_bytes()).hexdigest() == photo['sha256']

    def materialize(self, item, photos=None):
        for photo in item['photos'] if photos is None else photos:
            if self.valid_photo(item, photo):
                continue
            path = self.photo_path(item, photo)
            path.parent.mkdir(parents=True, exist_ok=True)
            temp = path.with_name(photo['id'] + '-' + uuid.uuid4().hex + '.part')
            digest, count = hashlib.sha256(), 0
            try:
                with self.connection().photo(item['uuid'], photo['id']) as response, temp.open('wb') as output:
                    started = time.monotonic()
                    for chunk in response.iter_content(65536):
                        count += len(chunk)
                        if count > photo['size'] or time.monotonic() - started > 90:
                            raise ValueError('照片下载超限')
                        digest.update(chunk)
                        output.write(chunk)
                    if count != photo['size'] or digest.hexdigest() != photo['sha256']:
                        raise ValueError('照片完整性校验失败')
                    output.flush()
                    os.fsync(output.fileno())
                os.replace(temp, path)
                if os.name != 'nt':
                    directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
                    try:
                        os.fsync(directory)
                    finally:
                        os.close(directory)
            finally:
                temp.unlink(missing_ok=True)

    def snapshot_photo(self, item, photo, session_id):
        # A physical, immutable copy keeps adopted photos independent of the
        # upload cache, including when the same phone uploads again.
        raw = self.photo_path(item, photo).read_bytes()
        if len(raw) != photo['size'] or hashlib.sha256(raw).hexdigest() != photo['sha256']:
            raise ValueError('照片完整性校验失败')
        session_key = hashlib.sha256(session_id.encode()).hexdigest()
        folder = self.root / item['station_id'] / 'adopted' / session_key / item['uuid']
        folder.mkdir(parents=True, exist_ok=True)
        target = folder / (photo['id'] + '-' + photo['sha256'] + '.jpg')
        temp = folder / (uuid.uuid4().hex + '.part')
        try:
            with temp.open('wb') as output:
                output.write(raw)
                output.flush()
                os.fsync(output.fileno())
            os.replace(temp, target)
            if os.name != 'nt':
                directory = os.open(folder, os.O_RDONLY | os.O_DIRECTORY)
                try:
                    os.fsync(directory)
                finally:
                    os.close(directory)
        finally:
            temp.unlink(missing_ok=True)
        return '/api/images/' + target.relative_to(self.sessions.image_root).as_posix()

    def validate_record(self, item):
        if not isinstance(item, dict) or item.get('station_id') != self.cfg['station_id']:
            raise ValueError('接收资料站点不一致')
        if str(uuid.UUID(item['uuid'])) != item['uuid'] or type(item['received_at']) is not int or item['received_at'] < 0:
            raise ValueError('接收资料标识或时间无效')
        if not isinstance(item.get('phone'), str) or not re.fullmatch(r'1[3-9]\d{9}', item['phone']):
            raise ValueError('手机号无效')
        photos = item.get('photos')
        if not isinstance(photos, list) or not 2 <= len(photos) <= 10 or len({p['id'] for p in photos}) != len(photos):
            raise ValueError('照片列表无效')
        kinds = [p.get('kind') for p in photos]
        if kinds.count('license_main') != 1 or kinds.count('license_trailer') > 1 or 'goods' not in kinds:
            raise ValueError('行驶证或货物照不完整')
        for p in photos:
            if str(uuid.UUID(p['id'])) != p['id'] or p.get('kind') not in ('license_main', 'license_trailer', 'goods'):
                raise ValueError('照片标识无效')
            if type(p['size']) is not int or not 0 < p['size'] <= 16*1024**2 or not re.fullmatch(r'[a-f0-9]{64}', p['sha256']):
                raise ValueError('照片校验字段无效')
        return item

    def tick(self):
        snap = self.sessions.snapshot()
        if not self.cfg['enabled'] or snap['phase'] != 'detecting':
            return False
        lower = snap.get('detectionStartedAt', int(time.time())) - self.cfg['window_seconds']
        station = self.cfg['station_id']
        # A shared DB row serializes sync across backend processes; browser count
        # never changes the number of upstream polls. Each page commits atomically.
        with self.lock, self.engine.begin() as conn:
            state = conn.execute(select(sync_state).where(sync_state.c.station_id == station).with_for_update(skip_locked=True)).mappings().first()
            if state is None:
                return False
            if state['last_success'] and state['last_success'] + self.cfg['poll_seconds'] > time.time():
                return False
            client = self.connection()
            try:
                page = client.changes(state['source_id'], state['cursor'])
            except SourceReset:
                # Existing cache/bindings remain; the replacement source replays
                # from zero. UUIDs stay immutable and deduplicated.
                conn.execute(update(sync_state).where(sync_state.c.station_id == station).values(source_id='', cursor=0, last_success=None))
                return True
            if page.get('station_id') != station or not isinstance(page.get('items'), list):
                raise ValueError('接收服务站点或增量格式无效')
            if not isinstance(page.get('source_id'), str) or str(uuid.UUID(page['source_id'])) != page['source_id']:
                raise ValueError('接收服务来源无效')
            if state['source_id'] and page['source_id'] != state['source_id']:
                raise ValueError('增量来源改变')
            previous = state['cursor']
            for event in page['items']:
                if type(event.get('seq')) is not int or event['seq'] <= previous:
                    raise ValueError('增量序号无效')
                previous = event['seq']
                item = self.validate_record(event['record'])
                key = record_key(station, item['uuid'])
                old = conn.execute(select(records.c.payload).where(records.c.key == key)).scalar_one_or_none()
                if old:
                    old = json.loads(old)
                    if any(old[k] != item[k] for k in ('station_id', 'uuid', 'received_at', 'phone', 'photos')):
                        raise ValueError('上传记录的原始内容发生变化')
                if item['received_at'] >= lower:
                    self.materialize(item)
                # Preserve original arrival order on late OCR updates/replays.
                item['_local_order'] = old.get('_local_order', 0) if old else time.time_ns()
                if old is None:
                    conn.execute(records.insert().values(key=key, station_id=station, uuid=item['uuid'], received_at=item['received_at'], payload=json.dumps(item, ensure_ascii=False)))
                else:
                    conn.execute(update(records).where(records.c.key == key).values(payload=json.dumps(item, ensure_ascii=False)))
            if type(page.get('cursor')) is not int or page['cursor'] != previous:
                raise ValueError('增量游标无效')
            conn.execute(update(sync_state).where(sync_state.c.station_id == station).values(
                source_id=page['source_id'], cursor=page['cursor'], last_success=None if page.get('has_more') else int(time.time()), last_error=''))
        return bool(page.get('has_more'))

    def run_once(self):
        try:
            return self.tick()
        except Exception as exc:
            # No raw URLs/headers/payloads in status: they can contain credentials.
            with self.engine.begin() as conn:
                conn.execute(update(sync_state).where(sync_state.c.station_id == self.cfg['station_id']).values(last_error=type(exc).__name__))
            return False

    def start(self):
        if not self.cfg['enabled'] or self.thread:
            return
        def loop():
            while not self.stop_event.is_set():
                more = self.run_once()
                self.stop_event.wait(.05 if more else self.cfg['poll_seconds'])
        self.thread = threading.Thread(target=loop, name='driver-intake-sync', daemon=True)
        self.thread.start()

    def get(self, rid):
        with self.engine.connect() as conn:
            payload = conn.execute(select(records.c.payload).where(records.c.key == record_key(self.cfg['station_id'], rid))).scalar_one_or_none()
        if payload is None:
            raise KeyError('资料不存在或不属于本站')
        return json.loads(payload)

    def selection_photos(self, doc):
        selection = doc.get('intakeSelection') or {}
        photos = selection.get('photos')
        if photos is None and selection.get('uuid'):
            # Pre-upgrade drafts reference immutable per-upload cache files.
            # Keep these usable until their photos are replaced or canceled.
            item = self.get(selection['uuid'])
            photos = [{'uuid': item['uuid'], 'station_id': item['station_id'],
                       'photo_id': p['id'], 'kind': p['kind'], 'url': self.photo_url(item, p), 'plate':item.get('plate', '')}
                      for p in item['photos']]
            context = doc['draft'].get('aiContext', {}).get('license', {})
            for photo in photos:
                before, after = ('inputSource', 'source') if photo['kind'] == 'license_main' else ('inputHangSource', 'hangSource')
                if photo['kind'] != 'goods' and context.get(before) == photo['url'] and context.get(after):
                    photo['current_url'] = context[after]
        return [copy.deepcopy(p) for p in photos or [] if photo_in_draft(doc['draft'], p)]

    def candidates(self, query='', earlier=False, offset=0, limit=50):
        snap = self.sessions.snapshot()
        lower = snap.get('detectionStartedAt', int(time.time())) - self.cfg['window_seconds']
        scan = snap.get('draft', {}).get('passcode', {})
        plate = normalized_plate(scan.get('vehicleDisplayId') or snap.get('draft', {}).get('form', {}).get('plate'))
        with self.engine.connect() as conn:
            rows = conn.execute(select(records).where(records.c.station_id == self.cfg['station_id'])).mappings().all()
            used = {r['key']: dict(r) for r in conn.execute(select(bindings)).mappings()}
            state = conn.execute(select(sync_state).where(sync_state.c.station_id == self.cfg['station_id'])).mappings().first()
        # Collapse by phone before search/window/pagination. Late OCR must never
        # make an earlier upload reappear as that phone's current record.
        latest, by_id = {}, {}
        def upload_order(item):
            return item['received_at'], item.get('_local_order', 0), item['uuid']
        for row in rows:
            item = json.loads(row['payload'])
            by_id[item['uuid']] = item
            if item['phone'] not in latest or upload_order(item) > upload_order(latest[item['phone']]):
                latest[item['phone']] = item
        selected = self.selection_photos(snap)
        for photo in selected:
            photo['plate'] = by_id.get(photo['uuid'], {}).get('plate', photo.get('plate', ''))
        selected_ids = {(p['uuid'], p['photo_id']) for p in selected}
        selected_records = {p['uuid'] for p in selected}
        items = []
        for item in latest.values():
            if not earlier and item['received_at'] < lower:
                continue
            if query and not any(query.upper() in str(item.get(k, '')).upper() for k in ('uuid', 'plate', 'phone', 'trailer_plate')):
                continue
            recognized = normalized_plate(item.get('plate'))
            item['recommendation'] = 'match' if plate and recognized == plate else 'mismatch' if plate and recognized else 'pending'
            use = used.get(record_key(item['station_id'], item['uuid']))
            item['usage'] = 'current' if item['uuid'] in selected_records else 'used' if use and use['submitted_id'] is not None else 'available'
            ordered_photos = sorted(item['photos'], key=lambda p: {'license_main':0, 'license_trailer':1, 'goods':2}[p['kind']])
            item['photos'] = [{**p, 'url': f"/api/driver-intake/records/{item['uuid']}/photos/{p['id']}",
                               'adopted': (item['uuid'], p['id']) in selected_ids} for p in ordered_photos]
            item.pop('_local_order', None)
            items.append(item)
        items.sort(key=lambda x: ({'match': 0, 'pending': 1, 'mismatch': 2}[x['recommendation']], -x['received_at'], x['uuid']))
        selection = {**snap['intakeSelection'], 'photos': selected} if selected else None
        return {'items': items[offset:offset+limit], 'total': len(items), 'sessionId': snap['sessionId'],
            'revision': snap['revision'], 'phase': snap['phase'], 'selection': selection,
            'plate': plate, 'window_seconds': self.cfg['window_seconds'], 'window_start': lower,
            'enabled': self.cfg['enabled'], 'station_id': self.cfg['station_id'], 'sync': dict(state) if state else None}

    def associate(self, rid, session_id, revision, actor, replace=False, allow_mismatch=False):
        return self._select(rid, None, bool(rid), session_id, revision, actor, replace, allow_mismatch)

    def select_photo(self, rid, photo_id, adopted, session_id, revision, actor, allow_mismatch=False):
        return self._select(rid, photo_id, adopted, session_id, revision, actor, True, allow_mismatch)

    @staticmethod
    def assert_revision(doc, session_id, revision):
        if doc['phase'] != 'detecting' or doc['sessionId'] != session_id or doc['revision'] != revision:
            raise SessionConflict('本次检测或版本已变化，请刷新后重新选择')

    @staticmethod
    def remove_photo(draft, photo):
        url = photo['url']
        thumbs = draft.setdefault('captureThumbs', {})
        if photo['kind'] == 'goods':
            goods = draft.setdefault('captureLists', {}).get('goods', [])
            draft['captureLists']['goods'] = [p for p in goods if p != url]
            if thumbs.get('goods') == url:
                thumbs['goods'] = next(iter(draft['captureLists']['goods']), '')
            present = bool(draft['captureLists']['goods'] or thumbs.get('goods'))
            if not present:
                draft.setdefault('manualPhotos', {})['goods'] = False
        else:
            paths = draft.setdefault('licensePaths', {})
            slot = 'license' if photo['kind'] == 'license_main' else 'licenseGc'
            if paths.get(slot) in (url, photo.get('current_url', url)):
                removed_url = paths[slot]
                old_stitched = paths.get('licenseStitched')
                paths[slot] = ''
                paths['licenseStitched'] = ''
                if thumbs.get('license') in (url, removed_url, old_stitched):
                    thumbs['license'] = paths.get('license') or paths.get('licenseGc') or ''
            if not any(paths.get(k) for k in ('license', 'licenseGc', 'licenseStitched')) and not thumbs.get('license'):
                draft.setdefault('manualPhotos', {})['license'] = False

    def _select(self, rid, photo_id, adopted, session_id, revision, actor, replace, allow_mismatch):
        self.assert_revision(self.sessions.snapshot(), session_id, revision)
        item = self.get(rid) if rid else None
        chosen = [p for p in item['photos'] if photo_id is None or p['id'] == photo_id] if item else []
        if photo_id is not None and not chosen:
            raise KeyError('照片不存在')
        snapshots = []
        if item and adopted:
            self.materialize(item, chosen)  # Network I/O stays outside the session lock.
            snapshots = [{'uuid': rid, 'station_id': item['station_id'], 'photo_id': p['id'],
                          'kind': p['kind'], 'url': self.snapshot_photo(item, p, session_id), 'plate':item.get('plate', '')} for p in chosen]
        with self.sessions.transaction(include_connection=True) as (doc, conn):
            self.assert_revision(doc, session_id, revision)
            before = copy.deepcopy(doc['draft'])
            draft = doc['draft']
            previous = doc.get('intakeSelection') or {}
            selected = self.selection_photos(doc)
            if item and adopted:
                use = conn.execute(select(bindings).where(bindings.c.key == record_key(item['station_id'], rid))).mappings().first()
                if use and use['submitted_id'] is not None:
                    raise SessionConflict('资料已用于已提交的检测')
                current_plate = normalized_plate(draft.get('passcode', {}).get('vehicleDisplayId') or draft.get('form', {}).get('plate'))
                if current_plate and item.get('plate') and normalized_plate(item['plate']) != current_plate and not allow_mismatch:
                    raise SessionConflict('车牌与当前检测不一致，请核对后明确确认')
                if photo_id is None:
                    if not replace and (previous or draft.get('form', {}).get('phone') or
                            any(draft.get('licensePaths', {}).get(k) for k in ('license', 'licenseGc')) or
                            draft.get('captureLists', {}).get('goods') or draft.get('captureThumbs', {}).get('goods')):
                        raise SessionConflict('当前已有手机号或照片，请确认替换对应资料')
                    selected = []
                    draft.setdefault('licensePaths', {}).update(license='', licenseGc='', licenseStitched='')
                    draft.setdefault('captureLists', {})['goods'] = []
                    draft.setdefault('captureThumbs', {}).update(license='', goods='')
                for photo in snapshots:
                    kind, url = photo['kind'], photo['url']
                    if kind == 'goods':
                        goods = draft.setdefault('captureLists', {}).setdefault('goods', [])
                        existing_thumb = draft.setdefault('captureThumbs', {}).get('goods')
                        if not goods and existing_thumb:
                            goods.append(existing_thumb)
                        if url not in goods:
                            if len(goods) >= 100:
                                raise ValueError('货物照最多100张，请先移除不需要的照片')
                            goods.append(url)
                        if not existing_thumb:
                            draft['captureThumbs']['goods'] = goods[0]
                        draft.setdefault('manualPhotos', {})['goods'] = True
                    else:
                        selected = [p for p in selected if p['kind'] != kind]
                        paths = draft.setdefault('licensePaths', {})
                        paths['license' if kind == 'license_main' else 'licenseGc'] = url
                        paths['licenseStitched'] = ''
                        draft.setdefault('captureThumbs', {})['license'] = paths.get('license') or paths.get('licenseGc') or ''
                        draft.setdefault('manualPhotos', {})['license'] = True
                    selected = [p for p in selected if (p['uuid'], p['photo_id']) != (rid, photo['photo_id'])]
                    selected.append(photo)
                # Canceling an adopted photo deliberately leaves this phone intact.
                draft.setdefault('form', {})['phone'] = item['phone']
                previous = {'uuid': rid, 'station_id': item['station_id'], 'phone': item['phone'],
                    'plate': item.get('plate', ''), 'selectedBy': actor, 'selectedAt': int(time.time())}
            else:
                removing = [p for p in selected if rid is None or (p['uuid'] == rid and p['photo_id'] == photo_id)]
                for photo in removing:
                    self.remove_photo(draft, photo)
                selected = [p for p in selected if p not in removing]
            selected = [p for p in selected if photo_in_draft(draft, p)]
            if selected:
                doc['intakeSelection'] = {**previous, 'version': 2, 'photos': selected}
            else:
                doc.pop('intakeSelection', None)
            # Bind only records whose adopted photos are still in this draft.
            conn.execute(delete(bindings).where(bindings.c.session_id == session_id, bindings.c.submitted_id.is_(None)))
            for station, selected_rid in {(p['station_id'], p['uuid']) for p in selected}:
                key = record_key(station, selected_rid)
                use = conn.execute(select(bindings).where(bindings.c.key == key)).mappings().first()
                if use and use['submitted_id'] is not None:
                    raise SessionConflict('资料已用于已提交的检测')
                if use:
                    conn.execute(delete(bindings).where(bindings.c.key == key))
                conn.execute(bindings.insert().values(key=key, session_id=session_id, actor=actor))
            self.sessions._touch(doc, actor)
            for group in ('form', 'licensePaths', 'captureThumbs', 'captureLists', 'manualPhotos'):
                for field in set(before.get(group, {})) | set(draft.get(group, {})):
                    if before.get(group, {}).get(field) != draft.get(group, {}).get(field):
                        doc['_versions'][group+'.'+field] = doc['revision']
            conn.execute(audit.insert().values(id=str(uuid.uuid4()), session_id=session_id,
                payload=json.dumps({'action': 'adopt' if adopted else 'remove', 'uuid': rid,
                    'photo_id': photo_id, 'actor': actor, 'allow_mismatch': allow_mismatch,
                    'replace': replace, 'at': int(time.time())})))
        return self.sessions.snapshot()
