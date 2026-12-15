import json
import base64
import hashlib
import hmac
import time
import unittest
from zlib import crc32
from types import SimpleNamespace
from unittest.mock import Mock, patch
from pathlib import Path

from flask import Flask
from requests import Timeout

from app.api.driver_intake import intake_api
from app.api.driver_intercom import board_events_api, intercom_api
from app.api.inspection import inspection_api
from app.devices.driver_intake_display import DEFAULT_LINES, PROMPTS, DriverIntakeDisplay, normalize_result_image
from app.devices.driver_intercom import DriverIntercom
from app.devices.driver_rtc import DriverRtc, RtcConfigurationError
from app.extensions.auth import create_token


class DriverBoardTests(unittest.TestCase):
    def setUp(self):
        device = {'ip_address': '192.0.2.131', 'port': 7788,
                  'config': {'serialNumber': 'test-board', 'mqttHost': 'broker.invalid',
                             'qrContent': 'https://example.invalid/qr'}}
        self.reasons = [
            {'code': '31', 'value': '《作业证》无效；'},
            {'code': '33', 'value': '车货总质量超限；'},
            {'code': '34', 'value': '外廓尺寸超限；'},
            {'code': '35', 'value': '收割机未悬挂正式号牌；'},
            {'code': '38', 'value': '混装其他物品（必要配件除外）；'},
            {'code': '39', 'value': '无《作业证》'},
            {'code': '40', 'value': '未提供行驶证原件（含电子证件）；'},
            {'code': '41', 'value': '提供的电子证件无法核定载质量；'},
        ]
        self.sessions = Mock()
        self.sessions.snapshot.return_value = {'sessionId': 'inspection-1', 'phase': 'detecting'}
        self.display = DriverIntakeDisplay(self.sessions, device, self.reasons)
        self.display._http.post = Mock(return_value=Mock(status_code=200, json=lambda: {'result': {'code': 0}}))
        self.display._background = lambda operation, *args: operation(*args)
        self.intercom = DriverIntercom(device, {'mqttUsername': 'pad', 'mqttPassword': 'dummy',
                                                'tokenUrl': 'https://rtc.invalid/token'})
        self.intercom.ready = True
        self.intercom.client = Mock()
        self.tokens = patch.object(self.intercom.rtc.http, 'post', return_value=Mock(status_code=200,
            json=lambda: {'appId': 'app-id', 'padToken': 'pad-token', 'deviceToken': 'device-token'}))
        self.token_api = self.tokens.start()
        self.addCleanup(self.tokens.stop)
        app = Flask(__name__)
        app.extensions.update(driver_intake_display=self.display, driver_intercom=self.intercom)
        for bp in (intake_api, inspection_api, intercom_api, board_events_api):
            app.register_blueprint(bp)
        self.web = app.test_client()
        self.headers = {'Authorization': 'Bearer ' + create_token({'username': 'operator'}),
                        'X-Inspection-Client': 'pad-1'}

    def test_arrival_at_five_meters_once_per_session_despite_zero_frames(self):
        for distance in (10, 5.1, 5, 4.8, 0, 0, 11, 4, 0, 0, 0, 0, 0, 4):
            self.display.on_distance(distance)
        sent = self.display._http.post.call_args_list
        self.assertEqual(len(sent), 1)
        self.assertTrue(all(call.args[0].endswith('/playText') for call in sent))
        self.assertEqual(sent[0].kwargs['json']['soundText'].count(PROMPTS[1]), 3)

    def test_arrival_only_plays_during_an_accepted_detection(self):
        for phase in ('idle', 'booking', 'submitted'):
            with self.subTest(phase=phase):
                self.sessions.snapshot.return_value = {'sessionId': 'inspection-1', 'phase': phase}
                self.display.on_distance(4)
                self.display._http.post.assert_not_called()
        self.sessions.snapshot.return_value = {'sessionId': 'inspection-1', 'phase': 'detecting'}
        self.display.on_distance(5)
        self.display.on_distance(4)
        self.assertEqual(self.display._http.post.call_count, 1)
        self.sessions.snapshot.return_value = {'sessionId': 'inspection-1', 'phase': 'submitted'}
        self.display.on_distance(7)
        self.assertEqual(self.display._http.post.call_count, 1)
        self.sessions.snapshot.return_value = {'sessionId': 'inspection-2', 'phase': 'detecting'}
        self.display.on_distance(4)
        self.assertEqual(self.display._http.post.call_count, 2)

    def test_queued_arrival_is_discarded_after_the_flow_ends_or_changes(self):
        self.display._background = Mock()
        self.display.on_distance(4)
        operation, session_id = self.display._background.call_args.args
        for session in ({'sessionId': 'inspection-1', 'phase': 'submitted'},
                        {'sessionId': 'inspection-2', 'phase': 'detecting'},
                        {'sessionId': 'inspection-1', 'phase': 'idle'}):
            with self.subTest(session=session):
                self.sessions.snapshot.return_value = session
                operation(session_id)
                self.display._http.post.assert_not_called()

    def test_unavailable_flow_state_does_not_trigger_arrival(self):
        self.sessions.snapshot.side_effect = RuntimeError('database unavailable')
        with self.assertLogs(level='ERROR'):
            self.display.on_distance(9)
        self.display._http.post.assert_not_called()

    def test_operator_can_choose_only_the_three_license_prompts(self):
        url = '/api/driver-intake/voice-prompts'
        self.assertEqual(self.web.get(url).status_code, 401)
        self.assertEqual([p['id'] for p in self.web.get(url, headers=self.headers).json['data']], [3, 4, 5])
        for step in (3, 4, 5):
            self.assertEqual(self.web.post(url, headers=self.headers, json={'id': step}).status_code, 200)
            self.assertEqual(self.display._http.post.call_args.kwargs['json'], {'soundText': PROMPTS[step]})
        self.assertEqual(self.web.post(url, headers=self.headers, json={'id': 2}).status_code, 400)
        self.display._http.post.side_effect = Timeout
        self.assertEqual(self.web.post(url, headers=self.headers, json={'id': 5}).status_code, 502)

    def test_results_replace_qr_and_remain_after_ten_seconds(self):
        cases = [(None, 0, '检验合格，请通行')]
        cases.extend((int(row['code']), 1, '检验不合格，请缴费通行')
                     for row in self.reasons)
        for code, result, text in cases:
            with self.subTest(code=code), patch('app.devices.driver_intake_display.time.monotonic') as now:
                self.display._http.post.reset_mock()
                now.return_value = 100
                self.display.after_submission(result, code, 'result-screenshot-base64')
                screen, voice = self.display._http.post.call_args_list
                info = screen.kwargs['json']['info']
                self.assertEqual(info['qrcode'], 'result-screenshot-base64')
                self.assertEqual(info['picUrl'], '')
                self.assertEqual(info['timeout'], 86400)
                self.assertEqual((info['line1'], info['line2']), (text, ''))
                self.assertEqual(voice.kwargs['json'], {'soundText': text})
                now.return_value = 109.99
                self.display.refresh()
                self.assertEqual(self.display._http.post.call_count, 2)
                now.return_value = 110
                self.display.refresh()
                self.assertEqual(self.display._http.post.call_count, 2)
                self.assertEqual(screen.kwargs['json']['info']['qrcode'], 'result-screenshot-base64')
        self.display._http.post.reset_mock()
        self.display.after_submission(1, 'missing-code')
        self.assertEqual(self.display._http.post.call_count, 2)
        self.assertEqual(self.display._http.post.call_args.kwargs['json'], {'soundText': '检验不合格，请缴费通行'})

    def test_free_text_uses_complete_sound_text_and_step_two_is_absent(self):
        path = '/api/driver-intake/voice-prompts'
        text = '司机您好，请将行驶证放平后重新拍摄。'
        self.assertEqual(self.web.post(path, headers=self.headers, json={'text': text}).status_code, 200)
        self.assertEqual(self.display._http.post.call_args.kwargs['json'], {'soundText': text})
        self.assertNotIn(2, self.display.prompts)
        for value in ('', ' ', 'a' * 501, '文字\n换行', None, 12):
            self.assertEqual(self.web.post(path, headers=self.headers, json={'text': value}).status_code, 400)

    def test_retake_displays_and_speaks_current_photo_type_without_early_refresh(self):
        path = '/api/driver-intake/retake'
        self.assertEqual(self.web.post(path, json={'kind': 'goods'}).status_code, 401)
        cases = {
            'license_main': '行驶证不清晰，请重新拍照',
            'license_trailer': '挂车证不清晰，请重新拍照',
            'goods': '货物照不清晰，请重新拍照',
        }
        self.display.default_lines = ('自定义标题', '自定义扫码说明')
        for kind, text in cases.items():
            with self.subTest(kind=kind), patch('app.devices.driver_intake_display.time.monotonic') as now:
                self.display._http.post.reset_mock()
                now.return_value = 100
                response = self.web.post(path, headers=self.headers, json={'kind': kind})
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.json['data']['text'], text)
                screen, voice = self.display._http.post.call_args_list
                self.assertEqual(screen.args[0], self.display.url)
                info = screen.kwargs['json']['info']
                self.assertEqual(info, {'line1': text, 'line2': '自定义扫码说明',
                    'line3': '', 'line4': '', 'qrcode': self.display.qr_content,
                    'picUrl': '', 'audio': '', 'timeout': 60})
                self.assertTrue(voice.args[0].endswith('/playText'))
                self.assertEqual(voice.kwargs['json'], {'soundText': text})
                now.return_value = 159
                self.display.refresh()
                self.assertEqual(self.display._http.post.call_count, 2)
                now.return_value = 160
                self.display.refresh()
                self.assertEqual(self.display._http.post.call_args.kwargs['json']['info']['line1'], '自定义标题')
        self.assertGreater(self.sessions.snapshot.call_count, 0)

    def test_retake_rejects_invalid_types_and_unconfigured_board(self):
        path = '/api/driver-intake/retake'
        for body in (None, [], {}, {'kind': []}, {'kind': None}, {'kind': 'unknown'},
                     {'kind': 'goods', 'text': '不能覆盖提示'}):
            with self.subTest(body=body):
                self.assertEqual(self.web.post(path, headers=self.headers, json=body).status_code, 400)
        self.display._http.post.assert_not_called()
        self.display.url = ''
        self.assertEqual(self.web.post(path, headers=self.headers, json={'kind': 'goods'}).status_code, 503)

    def test_retake_attempts_screen_and_voice_and_reports_partial_failure(self):
        path = '/api/driver-intake/retake'
        ok = Mock(status_code=200, json=lambda: {'result': 0})
        for responses, error in (([Timeout(), ok], '屏幕文字更新失败'),
                                 ([ok, Timeout()], '语音提示发送失败'),
                                 ([Timeout(), Timeout()], '屏幕文字更新失败')):
            with self.subTest(error=error):
                self.display._next_refresh = 0
                self.display._http.post.reset_mock()
                self.display._http.post.side_effect = responses
                response = self.web.post(path, headers=self.headers, json={'kind': 'goods'})
                self.assertEqual(response.status_code, 502)
                self.assertIn(error, response.json['message'])
                self.assertEqual(self.display._http.post.call_count, 2)
                if isinstance(responses[0], Timeout):
                    self.assertEqual(self.display._next_refresh, 0)

    def test_bundled_mini_program_code_is_sent_as_original_image_base64(self):
        device = {'ip_address': '192.0.2.131', 'port': 7788,
                  'config': {'qrImagePath': 'assets/driver-board/mini-program-qrcode.png'}}
        display = DriverIntakeDisplay(Mock(), device)
        image = Path(__file__).resolve().parents[1] / 'assets/driver-board/mini-program-qrcode.png'
        self.assertEqual(base64.b64decode(display.qr_content), image.read_bytes())
        display._post = Mock()
        display.refresh()
        info = display._post.call_args.args[1]['info']
        self.assertEqual(info['qrcode'], display.qr_content)
        self.assertEqual(info['picUrl'], '')

    def test_upper_and_lower_receive_identical_screen_and_voice_commands(self):
        devices = [
            {'ip_address': '192.0.2.133', 'port': 7788, 'config': {'qrContent': 'test-qr'}},
            {'ip_address': '192.0.2.134', 'port': 7788, 'config': {'qrContent': 'test-qr'}},
        ]
        display = DriverIntakeDisplay(self.sessions, devices, self.reasons)
        display._http.post = Mock(return_value=Mock(status_code=200, json=lambda: {'result': {'code': 0}}))
        for session in display._screen_http.values():
            session.post = display._http.post
        display._send(('第一行', '第二行'), 60)
        display.play_text('请扫码拍照')
        calls = display._http.post.call_args_list
        self.assertCountEqual([call.args[0] for call in calls], [
            'http://192.0.2.133:7788/display', 'http://192.0.2.134:7788/display',
            'http://192.0.2.133:7788/playText', 'http://192.0.2.134:7788/playText',
        ])
        self.assertEqual(calls[0].kwargs['json'], calls[1].kwargs['json'])
        self.assertEqual(calls[2].kwargs['json'], calls[3].kwargs['json'])

    def test_one_screen_failure_does_not_block_the_other(self):
        devices = [
            {'ip_address': '192.0.2.133', 'config': {'qrContent': 'test-qr'}},
            {'ip_address': '192.0.2.134', 'config': {'qrContent': 'test-qr'}},
        ]
        display = DriverIntakeDisplay(self.sessions, devices, self.reasons)
        display._http.post = Mock(side_effect=[Timeout(), Mock(status_code=200, json=lambda: {'result': 0})])
        for session in display._screen_http.values():
            session.post = display._http.post
        with self.assertLogs(level='WARNING'):
            display.play_text('请扫码拍照')
        self.assertEqual(display._http.post.call_count, 2)

    def test_result_uses_fixed_payment_prompt_for_all_reasons(self):
        self.display.reason_names = {'different-id': '重量体积未达标'}
        self.display.after_submission(1, 'different-id')
        self.assertEqual(self.display._http.post.call_args.kwargs['json'], {'soundText': '检验不合格，请缴费通行'})

    def test_legacy_result_prompt_config_cannot_override_result_text(self):
        device = {'ip_address': '192.0.2.131',
                  'config': {'qrContent': 'test-qr', 'resultPrompts': {'33': 7},
                             'voicePrompts': {'6': '旧的合格提示', '7': '车辆超重 付费通行'}}}
        display = DriverIntakeDisplay(Mock(), device, self.reasons)
        display._post = Mock()
        display._show_result(1, '33')
        self.assertEqual(display._post.call_args.args[1], {'soundText': '检验不合格，请缴费通行'})
        display._show_result(0, '')
        self.assertEqual(display._post.call_args.args[1], {'soundText': '检验合格，请通行'})
        self.assertEqual(set(display.prompts), {1, 3, 4, 5, 6})

    def test_display_accepts_both_reply_formats_and_rejects_invalid_codes(self):
        for reply in ({'result': 0}, {'result': {'code': 0}}):
            self.display._http.post.return_value.json = lambda: reply
            self.display.play_text('请扫码拍照')
        for reply in ({'result': False}, {'result': {'code': '0'}}, {}, {'result': 1}):
            self.display._http.post.return_value.json = lambda: reply
            self.assertEqual(self.web.post('/api/driver-intake/voice-prompts', headers=self.headers,
                                           json={'text': '请扫码拍照'}).status_code, 502)

    def test_submit_only_triggers_display_after_successful_write(self):
        self.display.after_submission = Mock()
        db = Mock()
        db.findRecentDuplicateId.return_value = None
        db.addInspection.side_effect = [-1, 123]
        with (
            patch('app.api.inspection.DBVehicle', return_value=db),
            patch('app.db.user.DBUser'),
            patch('app.services.inspection_session.get_store', return_value=None),
        ):
            payload = {'plate_number': 'TEST-BOARD', 'result_status': 1, 'no_pass_type': 33}
            self.assertEqual(self.web.post('/api/inspection/submit', headers=self.headers, json=payload).json['code'], 500)
            self.display.after_submission.assert_not_called()
            self.assertEqual(self.web.post('/api/inspection/submit', headers=self.headers, json=payload).json['code'], 0)
            self.display.after_submission.assert_called_once_with(1, 33, '')

    def test_result_image_is_validated_before_write_and_not_inserted_into_record(self):
        path = '/api/inspection/submit'
        self.display.after_submission = Mock()
        db = Mock()
        db.findRecentDuplicateId.return_value = None
        db.addInspection.return_value = 123
        jpeg = base64.b64encode(b'\xff\xd8\xff\xe0test-image\xff\xd9').decode()
        with (patch('app.api.inspection.DBVehicle', return_value=db),
              patch('app.db.user.DBUser'),
              patch('app.services.inspection_session.get_store', return_value=None)):
            for image in (12, [], 'http://example.invalid/pic.jpg', 'data:image/jpeg;base64,invalid',
                          'data:image/jpeg;base64,' + 'a' * 2_000_100,
                          'data:image/jpeg;base64,' + base64.b64encode(b'not-an-image').decode()):
                with self.subTest(image_type=type(image).__name__):
                    result = self.web.post(path, headers=self.headers, json={
                        'plate_number': 'TEST-BOARD', 'display_result_image': image})
                    self.assertEqual(result.status_code, 400)
            db.addInspection.assert_not_called()
            self.display.after_submission.assert_not_called()
            result = self.web.post(path, headers=self.headers, json={'plate_number': 'TEST-BOARD',
                'result_status': 0, 'display_result_image': 'data:image/jpeg;base64,' + jpeg})
            self.assertEqual(result.json['code'], 0)
            self.display.after_submission.assert_called_once_with(0, None, jpeg)
            self.assertNotIn('display_result_image', db.addInspection.call_args.args[0])
        self.assertEqual(normalize_result_image(None), '')

    def test_submitted_result_preempts_retake_and_holds_until_next_acceptance(self):
        with patch('app.devices.driver_intake_display.time.monotonic') as now:
            now.return_value = 100
            self.display.request_retake('goods')
            self.display._http.post.reset_mock()
            now.return_value = 105
            self.display.after_submission(0, None, 'result-image')
            now.return_value = 114.99
            self.display.refresh()
            self.assertEqual(self.display._http.post.call_count, 2)
            now.return_value = 115
            self.display.refresh()
            self.assertEqual(self.display._http.post.call_count, 2)
            self.assertEqual(self.display._http.post.call_args_list[0].kwargs['json']['info']['qrcode'], 'result-image')

    def test_refresh_loop_remains_responsive_while_holding_result(self):
        self.display._stopped = Mock()
        self.display._stopped.is_set.side_effect = [False, True]
        self.display._holding_result = True
        self.display._result_session_id = 'inspection-1'
        self.display._next_refresh = 110
        with patch('app.devices.driver_intake_display.time.monotonic', return_value=109):
            self.display._run()
        self.display._stopped.wait.assert_called_once_with(2)

    def test_duplicate_submission_does_not_repeat_result_announcement(self):
        self.display.after_submission = Mock()
        db = Mock()
        db.findRecentDuplicateId.return_value = 123
        with (patch('app.api.inspection.DBVehicle', return_value=db),
              patch('app.services.inspection_session.get_store', return_value=None)):
            result = self.web.post('/api/inspection/submit', headers=self.headers,
                                   json={'plate_number': 'TEST-BOARD', 'result_status': 0})
        self.assertTrue(result.json['data']['deduped'])
        self.display.after_submission.assert_not_called()

    def test_result_roles_are_captured_before_submitted_notification_resets_session(self):
        store = Mock(spec=['snapshot', 'mark_submitted', 'assert_current'])
        state = {'sessionId': 'one', 'phase': 'detecting', 'booking': {'vehicle_type': 'large'}, 'draft': {}}
        store.snapshot.side_effect = lambda: dict(state)
        def mark(*args):
            state['phase'] = 'submitted'
            return dict(state)
        store.mark_submitted.side_effect = mark
        def notified(snapshot):
            state.update(phase='idle', sessionId='reset', booking={})
        display = DriverIntakeDisplay(store, [{'ip_address': '192.0.2.133', 'config': {'qrContent': 'qr'}},
                                              {'ip_address': '192.0.2.134'}])
        pending = []
        display._background = lambda fn, *args: pending.append((fn, args))
        display._post = Mock()
        self.web.application.extensions['driver_intake_display'] = display
        db = Mock(); db.findRecentDuplicateId.return_value = None; db.addInspection.return_value = 123
        with patch('app.api.inspection.DBVehicle', return_value=db), \
             patch('app.services.inspection_session.get_store', return_value=store), \
             patch('app.db.user.DBUser', return_value=SimpleNamespace(getUserByUsername=lambda username: {})), \
             patch('app.services.inspection_session.broadcast', side_effect=notified):
            result = self.web.post('/api/inspection/submit', headers=self.headers,
                                   json={'plate_number': 'TEST-BOARD', 'result_status': 0, 'inspection_session_id': 'one'})
        self.assertEqual(result.status_code, 200)
        self.assertEqual(len(pending), 1)
        fn, args = pending[0]; fn(*args)
        screens = [c for c in display._post.call_args_list if c.args[0].endswith('/display')]
        self.assertEqual(len(screens), 1)
        self.assertIn('.134:', screens[0].args[0])

    def post_call(self, action, call_id=None, headers=None):
        return self.web.post('/api/driver-intercom', headers=headers or self.headers,
                             json={'action': action, 'callId': call_id})

    def mqtt_reply(self, kind, *, code=0, sn='test-board', retain=False):
        self.intercom._on_message(None, None, SimpleNamespace(retain=retain,
            payload=json.dumps({'sn': sn, 'type': kind, 'code': code})))

    def assert_audio_roundtrip(self, incoming=False):
        call_id = self.intercom.call['id'] if incoming else None
        prepared = self.post_call('answer' if incoming else 'dial', call_id).json['data']
        call_id = prepared['callId']
        self.assertNotIn('deviceToken', prepared)
        self.assertEqual(prepared['padToken'], 'pad-token')
        self.assertEqual(self.token_api.call_args.kwargs['json']['roomId'], prepared['roomId'])
        self.intercom.client.publish.assert_not_called()
        second = dict(self.headers, **{'X-Inspection-Client': 'pad-2'})
        self.assertEqual(self.post_call('connect', call_id, second).status_code, 409)
        self.assertEqual(self.post_call('connect', call_id).json['data']['call']['phase'], 'connecting')
        self.mqtt_reply('inoutRoom')
        self.assertEqual(self.post_call('active', call_id).json['data']['call']['phase'], 'active')
        self.assertIsNone(self.post_call('end', call_id).json['data']['call'])
        messages = [json.loads(call.args[1]) for call in self.intercom.client.publish.call_args_list]
        self.assertEqual([m['type'] for m in messages], ['connectStatus', 'inoutRoom', 'connectStatus', 'inoutRoom'])
        self.assertEqual(messages[1]['data'], {'inOut': 1, 'roomId': prepared['roomId'], 'token': 'device-token',
                                               'expireTmsec': 45, 'openVideo': 0, 'openRemoteVideo': 0})
        self.assertEqual(messages[-1]['data'], {'inOut': 2})

    def test_pad_dials_idle_board(self):
        self.assert_audio_roundtrip()

    def test_board_help_rings_then_pad_answers(self):
        self.mqtt_reply('help', sn='other-board')
        self.mqtt_reply('help', retain=True)
        self.assertIsNone(self.intercom.call)
        self.mqtt_reply('help')
        self.assertEqual(self.intercom.call['phase'], 'ringing')
        self.assert_audio_roundtrip(incoming=True)

    def test_http_help_requires_selected_transport_and_board_ip(self):
        data = {'devSn': 'test-board', 'timeStamp': '1728523699'}
        def send(ip):
            return self.web.post('/api/v1/help', json=data, environ_overrides={'REMOTE_ADDR': ip})

        self.assertEqual(send('192.0.2.131').status_code, 403)
        self.intercom.help_source = 'http'
        self.assertEqual(send('192.0.2.222').status_code, 403)
        self.assertEqual(send('192.0.2.131').json, {'code': 0, 'msg': 'success', 'data': {}})
        self.assertEqual(self.intercom.call['phase'], 'ringing')

    def test_token_failure_releases_call_and_device_rejection_is_visible(self):
        response = self.token_api.return_value
        response.status_code = 401
        self.assertEqual(self.post_call('dial').status_code, 502)
        self.assertIsNone(self.intercom.call)
        response.status_code = 200
        call_id = self.post_call('dial').json['data']['callId']
        self.assertEqual(self.post_call('connect', call_id).status_code, 200)
        self.mqtt_reply('inoutRoom', code=3)
        self.assertEqual(self.post_call('active', call_id).status_code, 409)
        self.assertEqual(self.intercom.call['phase'], 'failed')
        self.assertEqual(self.post_call('end', call_id).status_code, 200)

    def test_active_requires_device_acknowledgment(self):
        call_id = self.post_call('dial').json['data']['callId']
        self.post_call('connect', call_id)
        self.assertEqual(self.post_call('active', call_id).status_code, 409)
        self.mqtt_reply('inoutRoom')
        self.assertEqual(self.post_call('active', call_id).status_code, 200)

    def test_disconnected_hangup_is_retried_after_mqtt_recovers(self):
        call_id = self.post_call('dial').json['data']['callId']
        self.post_call('connect', call_id)
        self.intercom.ready = False
        with self.assertLogs(level='WARNING'):
            self.assertEqual(self.post_call('end', call_id).status_code, 503)
        self.assertIsNone(self.intercom.call)
        self.assertTrue(self.intercom.pending_hangup)
        self.intercom.client.publish.reset_mock()
        self.intercom.ready = True
        self.intercom.stopped = Mock()
        self.intercom.stopped.wait.side_effect = [False, True]
        self.intercom._reap()
        self.assertFalse(self.intercom.pending_hangup)
        commands = [json.loads(call.args[1]) for call in self.intercom.client.publish.call_args_list]
        self.assertEqual([(c['type'], c['data']) for c in commands],
                         [('connectStatus', {'status': 0}), ('inoutRoom', {'inOut': 2})])

    def test_active_call_uses_owner_heartbeat_instead_of_a_fixed_duration(self):
        call_id = self.post_call('dial').json['data']['callId']
        self.post_call('connect', call_id)
        self.mqtt_reply('inoutRoom')
        self.post_call('active', call_id)
        self.intercom.stopped = Mock()
        self.intercom.stopped.wait.side_effect = [False, True]
        now = self.intercom.call['seen'] + 600
        self.intercom.call['seen'] = now
        with patch('app.devices.driver_intercom.time.monotonic', return_value=now):
            self.intercom._reap()
        self.assertEqual(self.intercom.call['phase'], 'active')
        self.intercom.stopped.wait.side_effect = [False, True]
        with patch('app.devices.driver_intercom.time.monotonic', return_value=now + 16):
            self.intercom._reap()
        self.assertIsNone(self.intercom.call)

    def test_board_heartbeat_and_license_are_bound_to_device(self):
        body = {'devSn': 'test-board'}
        self.assertEqual(self.web.post('/api/v1/heartbeat', json=body).status_code, 403)
        env = {'REMOTE_ADDR': '192.0.2.131'}
        self.assertEqual(self.web.post('/api/v1/heartbeat', json=body, environ_overrides=env).json['code'], 0)
        self.assertTrue(self.intercom.status(('operator', 'pad-1'))['deviceOnline'])
        self.assertEqual(self.web.post('/api/v1/getLicense', json=body, environ_overrides=env).status_code, 503)
        self.intercom.rtc.settings = {'rtcMode': 'local', 'rtcAppId': 'a' * 32,
                                      'rtcAppCertificate': 'b' * 32, 'deviceLicense': 'device-license'}
        self.intercom.rtc.mode = 'local'
        result = self.web.post('/api/v1/getLicense', json=body, environ_overrides=env)
        self.assertEqual(result.json['data'], {'license': 'device-license', 'appId': 'a' * 32})
        self.assertEqual(result.headers['Cache-Control'], 'no-store')


class DriverRtcTests(unittest.TestCase):
    def test_external_credentials_require_a_valid_pad_uid(self):
        for uid in ('invalid', '0', '4294967296'):
            rtc = DriverRtc({'tokenUrl': 'https://rtc.invalid/token', 'padUid': uid})
            self.assertTrue(rtc.configuration_error)
            with self.assertRaises(RtcConfigurationError):
                rtc.credentials('board', 'test-room')

    def test_local_credentials_have_valid_signatures_and_distinct_uids(self):
        from agora_token_builder.AccessToken import unPackContent, unPackMessages
        rtc = DriverRtc({'rtcMode': 'local', 'rtcAppId': 'a' * 32, 'rtcAppCertificate': 'b' * 32,
                         'deviceLicense': 'license', 'deviceUid': '0', 'padUid': '1000000001'})
        creds = rtc.credentials('board', 'test-room')
        for token, uid in ((creds['deviceToken'], ''), (creds['padToken'], '1000000001')):
            self.assertEqual(token[:35], '006' + 'a' * 32)
            signature, channel_crc, uid_crc, message = unPackContent(base64.b64decode(token[35:]))
            expected = hmac.new(('b' * 32).encode(), (('a' * 32) + 'test-room' + uid).encode() + message, hashlib.sha256).digest()
            self.assertEqual(signature, expected)
            self.assertEqual(channel_crc, crc32(b'test-room') & 0xffffffff)
            self.assertEqual(uid_crc, crc32(uid.encode()) & 0xffffffff)
            privileges = unPackMessages(message)[2]
            self.assertIn(2, privileges)
            self.assertGreater(privileges[2], time.time() + 580)

    def test_vendor_request_matches_documented_signature_and_project(self):
        settings = {'rtcMode': 'vendor', 'tokenUrl': 'https://vendor.invalid/api/v1/getToken',
                    'platformAppId': 'platform-id', 'platformAppSecret': 'platform-secret',
                    'padTokenUrl': 'https://pad.invalid/token'}
        rtc = DriverRtc(settings)
        replies = [Mock(status_code=200, json=lambda: {'code': 0, 'data': {'appId': 'rtc-project', 'token': 'device-token'}}),
                   Mock(status_code=200, json=lambda: {'appId': 'rtc-project', 'token': 'pad-token'})]
        with patch.object(rtc.http, 'post', side_effect=replies) as post:
            creds = rtc.credentials('board', 'test-room')
        headers = post.call_args_list[0].kwargs['headers']
        text = ''.join(key + '=' + headers[key] + '&' for key in ('appid', 'nonce', 'timestamp')) + 'appSecret=platform-secret'
        self.assertEqual(headers['signature'], hashlib.md5(text.encode()).hexdigest().upper())
        self.assertEqual(post.call_args_list[0].kwargs['json'], {'roomId': 'test-room'})
        self.assertEqual(creds['deviceToken'], 'device-token')
        self.assertEqual(creds['padToken'], 'pad-token')
        replies[1].json = lambda: {'appId': 'other-project', 'token': 'pad-token'}
        with patch.object(rtc.http, 'post', side_effect=replies), self.assertRaises(RtcConfigurationError):
            rtc.credentials('board', 'test-room')
