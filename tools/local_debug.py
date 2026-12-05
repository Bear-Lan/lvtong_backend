"""启动本机后端及 Pad 开发页面，使用本机私有配置。"""
import argparse
import json
import os
from pathlib import Path
import shutil
import signal
import socket
import subprocess
import sys
import time
import urllib.request
import webbrowser


ROOT = Path(__file__).resolve().parents[1]
FRONTEND = ROOT.parent / 'lvtong_pad'
LOCAL = ROOT / '.local-dev'


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--check', action='store_true', help='仅检查本机运行条件')
    args = parser.parse_args()
    env_file = LOCAL / 'backend.json'
    env = dict(os.environ)
    env.update({key: str(value) for key, value in json.loads(env_file.read_text()).items()})
    if env.get('DB_HOST', '127.0.0.1') not in ('localhost', '127.0.0.1', '::1'):
        raise RuntimeError('本机调试需要使用本机数据库，请核对 .local-dev/backend.json')
    node = shutil.which('node')
    if not node:
        bundled = Path.home() / '.cache/codex-runtimes/codex-primary-runtime/dependencies/node/bin/node'
        if bundled.is_file():
            node = str(bundled)
    if not node or not (FRONTEND / 'node_modules/vite/bin/vite.js').is_file():
        raise RuntimeError('缺少 Node.js 或前端依赖，请先安装开发环境依赖')
    env.update(HOST='127.0.0.1', PORT='8080', HTTPS_PORT='8082',
               CORS_ORIGINS='http://127.0.0.1:5174,http://localhost:5174',
               IMAGE_STORAGE_ROOT=str(LOCAL / 'images'), LOCAL_DEBUG_HTTP='true',
               VITE_USE_MOCK='false', VITE_API_BASE_URL='/api', VITE_WS_URL='/socket.io')
    for port in (8080, 8082, 5174):
        with socket.socket() as probe:
            if probe.connect_ex(('127.0.0.1', port)) == 0:
                raise RuntimeError(f'端口 {port} 已占用，请先关闭上一次本机调试')
    subprocess.run([sys.executable, str(ROOT / 'tools/migrate_driver_board.py'),
                    '--env-file', str(env_file)], cwd=ROOT, env=env, check=True)
    subprocess.run([sys.executable, '-c',
                    'import flask, gevent, paho.mqtt.client, agora_token_builder'],
                   cwd=ROOT, env=env, check=True)
    print('本机数据库及主板配置已同步，前后端依赖检查通过。', flush=True)
    if args.check:
        return
    print('本机将接入现场设备。完整后端调试时，请在本机与 202 后端中选择一个运行，避免重复设备指令。', flush=True)
    print('页面地址为 http://127.0.0.1:5174，按 Ctrl+C 结束本次调试。', flush=True)
    children = []
    logs = []
    try:
        for command, cwd, name in (
            ([sys.executable, 'main.py'], ROOT, 'backend'),
            ([node, 'node_modules/vite/bin/vite.js', '--host', '127.0.0.1',
              '--port', '5174', '--strictPort'], FRONTEND, 'frontend'),
        ):
            log = (LOCAL / f'{name}.log').open('a')
            logs.append(log)
            children.append(subprocess.Popen(command, cwd=cwd, env=env, stdout=log,
                                             stderr=subprocess.STDOUT, start_new_session=True))
        deadline = time.monotonic() + 90
        opened = False
        while True:
            for child in children:
                if child.poll() is not None:
                    raise RuntimeError('本机服务已退出，请查看 .local-dev/backend.log 和 frontend.log')
            if not opened:
                try:
                    for url in ('http://127.0.0.1:8080/api/health', 'http://127.0.0.1:5174/'):
                        with urllib.request.urlopen(url, timeout=1):
                            pass
                    webbrowser.open('http://127.0.0.1:5174/')
                    opened = True
                    print('前后端已启动。', flush=True)
                except OSError:
                    if time.monotonic() >= deadline:
                        raise RuntimeError('启动等待超时，请查看 .local-dev 中的服务日志')
            time.sleep(1)
    except KeyboardInterrupt:
        print('正在结束本机调试。', flush=True)
    finally:
        for child in children:
            if child.poll() is None:
                os.killpg(child.pid, signal.SIGTERM)
        for child in children:
            try:
                child.wait(timeout=10)
            except subprocess.TimeoutExpired:
                os.killpg(child.pid, signal.SIGKILL)
                child.wait()
        for log in logs:
            log.close()


if __name__ == '__main__':
    try:
        main()
    except (OSError, ValueError, RuntimeError, subprocess.CalledProcessError) as exc:
        print(f'本机调试启动失败，{exc}', file=sys.stderr)
        raise SystemExit(1) from None
