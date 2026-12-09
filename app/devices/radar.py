"""雷达数据读取器

现场组播（默认）:
  - $VMRMC,时间,物体个数,前端位置,前端速度  — 车辆距离
  - $VARMC,时间,数值                    — 独立空闲播报触发
  - $NTRMC,DEVICE,<cmdHex>,<statusHex>     — 开关状态（ST_* bit0 起；两段 cmd,status）
  - $NTRMC,XRAY160/XRAY200,<电压>,<电流>,<温度>
  - $NTRMC,XRSUP/XRSDOWN,<电压>,<电流>,<温度>  — 现场新代号（上/下光机，等同 200/160）
  - $NTRMC,DM200,<个数>,<温度…>

兼容旧版单播 JSON:
  - { "distance": float, "mode": int }
"""
from __future__ import annotations

import json
import math
import os
import socket
import struct
import threading
import time
from typing import Any, Callable

from app.devices.base import DeviceBase, DeviceStatus


def _guess_mcast_iface(preferred: str = '') -> str:
    """选择组播入组网卡。优先显式配置，否则选通往播发源的路由网卡。

    注意：若本机开了 VPN，默认路由可能把探测指到 10.x 等虚拟网卡，
    组播会加错口导致收不到 $VMRMC（小车不跑）。故优先与播发源同网段的地址。
    """
    if preferred:
        return preferred

    ranked: list[tuple[int, str]] = []
    for probe in ('192.168.0.188', '192.168.88.201'):
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            s.connect((probe, 1))
            ip = s.getsockname()[0]
            s.close()
        except OSError:
            continue
        if not ip or ip.startswith('127.'):
            continue
        probe_prefix = probe.rsplit('.', 1)[0]
        ip_prefix = ip.rsplit('.', 1)[0]
        same_subnet = 0 if ip_prefix == probe_prefix else 1
        vpn_like = 1 if ip.startswith(('10.', '172.16.', '172.17.', '172.18.', '172.19.',
                                       '172.2', '172.3', '100.')) else 0
        ranked.append((same_subnet + vpn_like, ip))

    if not ranked:
        return '0.0.0.0'
    ranked.sort(key=lambda x: (x[0], x[1]))
    return ranked[0][1]


def _bit(value: int, n: int) -> bool:
    return (value & (1 << n)) != 0


class RadarReader(DeviceBase):

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._distance = 0.0
        self._mode = 1
        self._speed = 0.0
        self._object_count = 0
        self._running = False
        self._thread = None
        self._sock: socket.socket | None = None
        self._distance_callback = None
        self._idle_announce_callback: Callable[[dict], Any] | None = None
        self._plc_status_callback = None
        self._xray_callback: Callable[[str, float, float, float], Any] | None = None
        self._dm_callback: Callable[[list[float]], Any] | None = None
        self._radiometer_callback: Callable[[float], Any] | None = None
        self._last_plc_sig: tuple | None = None
        self._last_plc_emit_time = 0.0
        self._last_gate_feedback = None
        self._transport = 'multicast'
        self._iface_ip = '0.0.0.0'

    @property
    def distance(self) -> float:
        return self._distance

    @property
    def speed(self) -> float:
        return self._speed

    def set_distance_callback(self, cb):
        self._distance_callback = cb

    def set_idle_announce_callback(self, cb):
        """独立VARMC入口，不改写VMRMC距离、目标及采集调度。"""
        self._idle_announce_callback = cb

    def set_plc_status_callback(self, cb):
        """注册 PLC/DEV 状态回调 cb(parsed: dict)"""
        self._plc_status_callback = cb

    def set_xray_status_callback(self, cb):
        """cb(xray_type: '160'|'200', current_ma, voltage_kv, temperature)"""
        self._xray_callback = cb

    def set_dm_temp_callback(self, cb):
        """cb(temps: list[float])"""
        self._dm_callback = cb

    def set_radiometer_callback(self, cb):
        """cb(原始读数)：协议未明确单位时不推断单位或阈值。"""
        self._radiometer_callback = cb

    def initialize(self) -> bool:
        # 启动时config表已覆盖默认值；未启用参数库的独立工具仍兼容环境变量。
        from app.services.system_config import get_store as get_config_store
        db_configured = get_config_store() is not None
        try:
            from config import (
                RADAR_TRANSPORT,
                MCAST_GROUP,
                MCAST_PORT,
                MCAST_IFACE_IP,
                MCAST_RECV_IFACE_IP,
            )
        except ImportError:
            RADAR_TRANSPORT, MCAST_GROUP, MCAST_PORT, MCAST_IFACE_IP, MCAST_RECV_IFACE_IP = (
                'multicast', '224.0.0.100', 9000, '', ''
            )

        self._transport = (
            (None if db_configured else os.environ.get('RADAR_TRANSPORT'))
            or RADAR_TRANSPORT
            or 'multicast'
        ).lower()

        if self._transport == 'unicast':
            udp_port = int(self.port or os.environ.get('RADAR_UDP_PORT') or 0)
            if not udp_port:
                self.status = DeviceStatus.Online
                return True
            ok = self._start_unicast_listen(udp_port)
        else:
            group = MCAST_GROUP
            port = int(
                (None if db_configured else os.environ.get('MCAST_PORT'))
                or MCAST_PORT
                or 9000
            )
            iface = MCAST_RECV_IFACE_IP or MCAST_IFACE_IP or ''
            self._iface_ip = _guess_mcast_iface(iface)
            ok = self._start_multicast_listen(group, port, self._iface_ip)
            if ok:
                print(
                    f'[雷达] {self.device_id}: 组播监听 {group}:{port} '
                    f'iface={self._iface_ip}',
                    flush=True,
                )

        self.status = DeviceStatus.Online if ok else DeviceStatus.Offline
        if not ok:
            self._last_error = '雷达监听启动失败'
        return ok

    def health_check(self) -> bool:
        return self._running

    def reconnect(self) -> bool:
        self.shutdown()
        return self.initialize()

    def stop(self):
        self._running = False
        sock = self._sock
        self._sock = None
        if sock:
            try:
                sock.close()
            except OSError:
                pass

    def shutdown(self):
        self.stop()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=2.0)
        self._thread = None

    # ---- 解析 ----

    @staticmethod
    def parse_varmc(text: str) -> dict | None:
        """解析用户指定的 $VARMC,时间,数值；字段尚未定义为距离。"""
        try:
            parts = [part.strip() for part in text.strip().split(',')]
            if len(parts) not in (3, 4) or parts[0] != '$VARMC':
                return None
            timestamp, value = float(parts[1]), float(parts[2])
            if not math.isfinite(timestamp) or not math.isfinite(value):
                return None
            if len(parts) == 4 and not math.isfinite(float(parts[3])):
                return None
            return {'timestamp': timestamp, 'value': value}
        except (ValueError, IndexError):
            return None

    @staticmethod
    def parse_vmrmc(text: str) -> dict | None:
        """解析 $VMRMC,时间,物体个数,前端位置,前端速度"""
        try:
            parts = text.strip().split(',')
            if len(parts) < 5 or not parts[0].startswith('$VMRMC'):
                return None
            return {
                'timestamp': float(parts[1]),
                'object_count': int(float(parts[2])),
                'distance': float(parts[3]),
                'speed': float(parts[4]),
            }
        except (ValueError, IndexError):
            return None

    @staticmethod
    def parse_dev_bits(value: int) -> dict:
        """新协议 DEVICE 位表（bit0 起，与中间件 ST_* 一致）→ plc_status。

        ST_RED_LIGHT=0 … ST_BACK_LED_DISPLAY=19；bit20暂不解释。
        本表无伺服状态位；xraymotorreset 仅作控制键，反馈字段置 False。
        """
        return {
            'protocol': 'dev',
            'raw': int(value) & 0xFFFFFFFF,
            # 0–3 灯
            'redLightCmd': _bit(value, 0),       # ST_RED_LIGHT
            'yellowLightCmd': _bit(value, 1),    # ST_YELLOW_LIGHT
            'greenLightCmd': _bit(value, 2),     # ST_GREEN_LIGHT
            'createLightCmd': _bit(value, 3),    # ST_FILL_LIGHT
            # 4–8
            'urgentStopCmd': _bit(value, 4),
            'urgentStopStatus': _bit(value, 4),  # ST_URGENT_STOP
            'bookingStatus': _bit(value, 5),     # ST_APPOINTMENT
            'stickDownStatus': _bit(value, 6),   # ST_BOOM_BARRIER
            'groundSensorStatus': _bit(value, 7),  # ST_LOOP_DETECTOR
            'lightScreenStatus': _bit(value, 8),   # ST_LIGHT_CURTAIN
            # 9–12 光源 / 光闸
            'lightSource200Status': _bit(value, 9),   # ST_XRAY_SOURCE_200
            'lightSource160Status': _bit(value, 10),  # ST_XRAY_SOURCE_160
            'lightGate200Status': _bit(value, 11),    # ST_XRAY_GATE_200
            'lightGate160Status': _bit(value, 12),    # ST_XRAY_GATE_160
            'xrayGate200Cmd': _bit(value, 11),
            'xrayGate160Cmd': _bit(value, 12),
            # 13–15 内锁 / 声报（无伺服反馈位）
            'interlock200Cmd': _bit(value, 13),  # ST_INTERLOCK_200
            'interlock160Cmd': _bit(value, 14),  # ST_INTERLOCK_160
            'soundalarmCmd': _bit(value, 15),    # ST_SOUND_ALARM
            'frontVoiceAnnounceStatus': _bit(value, 16),  # ST_FRONT_VOICE_ANNOUNCE
            'backVoiceAnnounceStatus': _bit(value, 17),   # ST_BACK_VOICE_ANNOUNCE
            'frontLedDisplayStatus': _bit(value, 18),    # ST_FRONT_LED_DISPLAY
            'backLedDisplayStatus': _bit(value, 19),     # ST_BACK_LED_DISPLAY
            'gateMotor200Status': False,
            'gateMotor160Status': False,
            'xrayMotorRest200Cmd': False,
            'xrayMotorRest160Cmd': False,
        }

    @classmethod
    def parse_ntrmc_dev(cls, text: str) -> dict | None:
        """DEVICE前段为动作状态，后段为独立在线位；单段报文无在线信息。"""
        try:
            parts = [p.strip() for p in text.strip().split(',')]
            if len(parts) not in (3, 4) or parts[0].upper() != '$NTRMC' or parts[1].upper() != 'DEVICE':
                return None
            words = [int(word, 16) for word in parts[2:]]
            if any(word < 0 or word > 0xffffffff for word in words):
                return None
            state = words[0]
            online = words[1] if len(words) == 2 else None
            parsed = cls.parse_dev_bits(state)
            parsed.update(ntrmcKind='DEVICE', stateRaw=state, cmdRaw=state,
                          onlineRaw=online, raw=online if online is not None else state)
            # bit20含义暂未确认，保留原始字而不参与业务/设备在线判定。
            channels = (
                ('red_light', '红灯', 'redLightCmd'),
                ('yellow_light', '黄灯', 'yellowLightCmd'),
                ('green_light', '绿灯', 'greenLightCmd'),
                ('fill_light', '补光灯', 'createLightCmd'),
                ('urgent_stop', '急停', 'urgentStopStatus'),
                ('appointment', '预约按钮', 'bookingStatus'),
                ('boom_barrier', '栏杆机', 'stickDownStatus'),
                ('loop_detector', '地感', 'groundSensorStatus'),
                ('light_curtain', '光幕', 'lightScreenStatus'),
                ('xray_source_200', '200光源', 'lightSource200Status'),
                ('xray_source_160', '160光源', 'lightSource160Status'),
                ('xray_gate_200', '200光闸', 'lightGate200Status'),
                ('xray_gate_160', '160光闸', 'lightGate160Status'),
                ('xray_inlock_200', '200内锁', 'interlock200Cmd'),
                ('xray_inlock_160', '160内锁', 'interlock160Cmd'),
                ('sound_alarm', '声音报警', 'soundalarmCmd'),
                ('front_voice', '前语音', 'frontVoiceAnnounceStatus'),
                ('back_voice', '后语音', 'backVoiceAnnounceStatus'),
                ('front_led', '前显示屏', 'frontLedDisplayStatus'),
                ('back_led', '后显示屏', 'backLedDisplayStatus'),
            )
            parsed['sensors'] = [
                {'deviceId': 'middleware_' + key, 'deviceName': name, 'bit': bit,
                 'state': parsed[field], 'online': _bit(online, bit) if online is not None else None}
                for bit, (key, name, field) in enumerate(channels)
            ]
            return parsed
        except (ValueError, IndexError):
            return None

    @staticmethod
    def parse_xray_status(text: str) -> dict | None:
        """解析 X 光遥测。

        兼容：
          $NTRMC,XRAY160|XRAY200,<电压>,<电流>,<温度>
          $NTRMC,XRSUP|XRSDOWN,<电压>,<电流>,<温度>   # 现场中间件新代号
        映射：XRSUP→200（上光机），XRSDOWN→160（下光机）
        """
        try:
            parts = [p.strip() for p in text.strip().split(',')]
            if len(parts) < 5:
                return None
            kind = parts[1].upper()
            if kind in ('XRAY160', 'XRSDOWN'):
                xray_type = '160'
            elif kind in ('XRAY200', 'XRSUP'):
                xray_type = '200'
            else:
                return None
            return {
                'type': xray_type,
                'kind': kind,
                'voltage': float(parts[2]),
                'current': float(parts[3]),
                'temperature': float(parts[4]),
            }
        except (ValueError, IndexError):
            return None

    @staticmethod
    def parse_dm200(text: str) -> dict | None:
        """解析 $NTRMC,DM200,<个数>,<温度…>"""
        try:
            parts = [p.strip() for p in text.strip().split(',')]
            if len(parts) < 3 or parts[1].upper() != 'DM200':
                return None
            count = int(float(parts[2]))
            temps = [float(x) for x in parts[3:3 + max(0, count)]]
            if not temps and len(parts) > 3:
                temps = [float(x) for x in parts[3:]]
            return {'count': count, 'temperatures': temps}
        except (ValueError, IndexError):
            return None

    def _emit_plc(self, parsed: dict) -> None:
        if not self._plc_status_callback or parsed is None:
            return
        if type(parsed.get('stickDownStatus')) is bool:
            gate_online = next((row.get('online') for row in parsed.get('sensors', [])
                                if row.get('bit') == 6), None)
            gate_feedback = (parsed['stickDownStatus'], gate_online)
            if gate_feedback != self._last_gate_feedback:
                self._last_gate_feedback = gate_feedback
                print(
                    f"[GATE-FEEDBACK] bit6={int(gate_feedback[0])} online={gate_online} "
                    f"stateRaw={parsed.get('stateRaw')} onlineRaw={parsed.get('onlineRaw')} "
                    f"protocol={parsed.get('protocol')} "
                    f"reported={'raised' if gate_feedback[0] else 'lowered'}",
                    flush=True,
                )
        # DEVICE 心跳很密：相同寄存器不重复推 WS
        sig = (parsed.get('protocol'), parsed.get('raw'), parsed.get('cmdRaw'))
        now = time.monotonic()
        if sig == self._last_plc_sig and now - self._last_plc_emit_time < 1.0:
            return
        self._last_plc_emit_time = now
        first = self._last_plc_sig is None
        self._last_plc_sig = sig
        if first:
            print(
                f"[RADAR] PLC/DEVICE 状态首包 protocol={parsed.get('protocol')} "
                f"raw=0x{int(parsed.get('raw') or 0):08x} "
                f"cmdRaw={parsed.get('cmdRaw')}"
            )
        self._plc_status_callback(parsed)

    @staticmethod
    def parse_radiometer(text: str) -> float | None:
        """解析已观测的 $NTRMC,RADIOMETER,<数值>；不转换或补造单位。"""
        try:
            parts = [part.strip() for part in text.strip().split(',')]
            if len(parts) != 3 or parts[0].upper() != '$NTRMC' or parts[1].upper() != 'RADIOMETER':
                return None
            value = float(parts[2])
            return value if math.isfinite(value) else None
        except (ValueError, IndexError):
            return None

    def _dispatch(self, text: str) -> None:
        if text.startswith('$VARMC'):
            parsed = self.parse_varmc(text)
            if parsed is not None and self._idle_announce_callback:
                self._idle_announce_callback(parsed)
            return
        if text.startswith('$VMRMC'):
            parsed = self.parse_vmrmc(text)
            if not parsed:
                return
            self._distance = parsed['distance']
            self._speed = parsed['speed']
            self._object_count = parsed['object_count']
            # 物体个数>0 即有车 → mode=1（兼容旧 JSON mode）
            self._mode = 1 if self._object_count > 0 else 0
            if self._distance_callback:
                self._distance_callback(self._distance, self._mode, self._object_count)
            return

        upper = text.upper()
        if upper.startswith('$NTRMC,RADIOMETER,'):
            value = self.parse_radiometer(text)
            if value is not None and self._radiometer_callback:
                self._radiometer_callback(value)
            return
        if upper.startswith('$NTRMC,DEVICE,'):
            parsed = self.parse_ntrmc_dev(text)
            if parsed is not None:
                self._emit_plc(parsed)
            return

        if (
            upper.startswith('$NTRMC,XRAY160,')
            or upper.startswith('$NTRMC,XRAY200,')
            or upper.startswith('$NTRMC,XRSUP,')
            or upper.startswith('$NTRMC,XRSDOWN,')
        ):
            parsed = self.parse_xray_status(text)
            if parsed and self._xray_callback:
                self._xray_callback(
                    parsed['type'],
                    parsed['current'],
                    parsed['voltage'],
                    parsed['temperature'],
                )
            return

        if upper.startswith('$NTRMC,DM200,'):
            parsed = self.parse_dm200(text)
            if parsed and self._dm_callback:
                self._dm_callback(parsed['temperatures'])
            return

        if text.startswith('{'):
            try:
                payload = json.loads(text)
                self._distance = float(payload.get('distance', 0))
                self._mode = int(payload.get('mode', 1))
                intrusion = None
                if 'monitorFlag' in payload:
                    mf = int(payload.get('monitorFlag', 0))
                    intrusion = mf >= 1
                    self._object_count = 2 if intrusion else (1 if self._mode > 0 else 0)
                elif 'object_count' in payload or 'objectCount' in payload:
                    self._object_count = int(
                        payload.get('object_count', payload.get('objectCount', 0))
                    )
                else:
                    self._object_count = 1 if self._mode > 0 else 0
                if self._distance_callback:
                    # 兼容 (d, mode) / (d, mode, count) / 关键字 intrusion
                    try:
                        self._distance_callback(
                            self._distance,
                            self._mode,
                            self._object_count,
                            intrusion=intrusion,
                        )
                    except TypeError:
                        self._distance_callback(
                            self._distance, self._mode, self._object_count,
                        )
            except (json.JSONDecodeError, TypeError, ValueError):
                pass
            return

    # ---- 监听 ----

    def _start_multicast_listen(self, group: str, port: int, iface_ip: str) -> bool:
        if self._running:
            return True
        try:
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                sock.setsockopt(
                    socket.IPPROTO_IP,
                    socket.IP_MULTICAST_IF,
                    socket.inet_aton(iface_ip),
                )
            except OSError:
                pass
            sock.bind(('', port))
            mreq = struct.pack(
                '4s4s',
                socket.inet_aton(group),
                socket.inet_aton(iface_ip),
            )
            sock.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP, mreq)
            sock.settimeout(1.0)
        except OSError as e:
            self._last_error = str(e)
            print(f'[雷达] {self.device_id}: 组播启动失败: {e}', flush=True)
            return False

        self._sock = sock
        self._running = True
        self._thread = threading.Thread(
            target=self._listen_loop, args=(sock,), daemon=True, name=f'radar-mcast-{self.device_id}'
        )
        self._thread.start()
        return True

    def _start_unicast_listen(self, port: int) -> bool:
        if self._running:
            return True
        try:
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            sock.settimeout(1.0)
            sock.bind(('0.0.0.0', port))
        except OSError as e:
            self._last_error = str(e)
            print(f'[雷达] {self.device_id}: 单播启动失败: {e}', flush=True)
            return False

        self._sock = sock
        self._running = True
        self._thread = threading.Thread(
            target=self._listen_loop, args=(sock,), daemon=True, name=f'radar-udp-{self.device_id}'
        )
        self._thread.start()
        print(f'[雷达] {self.device_id}: 单播监听 0.0.0.0:{port}', flush=True)
        return True

    def _listen_loop(self, sock: socket.socket) -> None:
        while self._running:
            try:
                data, _ = sock.recvfrom(4096)
                if not data:
                    continue
                text = data.decode('utf-8', errors='ignore').strip()
                if text:
                    self._dispatch(text)
            except socket.timeout:
                continue
            except OSError:
                if self._running:
                    break
            except Exception as e:
                print(f'[雷达] {self.device_id}: 收包异常: {e}', flush=True)
                break
        self._running = False
