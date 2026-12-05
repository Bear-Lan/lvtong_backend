"""Prepare MQTT accounts on 202 before starting the independent broker."""
import json
import os
from pathlib import Path
import secrets
import subprocess


ROOT = Path(__file__).resolve().parent
RUNTIME = ROOT / 'runtime'
IMAGE = 'eclipse-mosquitto:2.0'
SERIAL = '4e60d8b05bda'


def save_private(path, body):
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), 'w') as output:
        json.dump(body, output, ensure_ascii=False, indent=2)
        output.write('\n')


def main():
    RUNTIME.mkdir(mode=0o700, exist_ok=True)
    backend_file = RUNTIME / 'driver-intercom.local.json'
    device_file = RUNTIME / 'device-connection.json'
    if backend_file.exists() != device_file.exists():
        raise SystemExit('检测到未完成的账号准备，请保留已有凭据并核对 runtime 目录。')
    if backend_file.exists():
        backend = json.loads(backend_file.read_text())
        device = json.loads(device_file.read_text())
    else:
        backend = {'mqttUsername': 'whds-pad', 'mqttPassword': secrets.token_urlsafe(32),
                   'rtcMode': 'external', 'tokenUrl': ''}
        device = {'host': '192.168.88.202', 'port': 1883, 'serialNumber': SERIAL,
                  'username': 'whds-board-' + SERIAL, 'password': secrets.token_urlsafe(32)}
        save_private(backend_file, backend)
        save_private(device_file, device)
    subprocess.run(['docker', 'image', 'inspect', IMAGE], check=True, stdout=subprocess.DEVNULL)
    temporary = RUNTIME / 'passwords.next'
    try:
        for create, username, password in ((True, backend['mqttUsername'], backend['mqttPassword']),
                                            (False, device['username'], device['password'])):
            command = ['docker', 'run', '--rm', '--user', str(os.getuid()) + ':' + str(os.getgid()),
                       '-v', str(RUNTIME) + ':/work', '--entrypoint', 'mosquitto_passwd', IMAGE, '-b']
            if create:
                command.append('-c')
            subprocess.run(command + ['/work/passwords.next', username, password], check=True)
        os.chmod(temporary, 0o644)
        temporary.replace(RUNTIME / 'passwords')
    finally:
        temporary.unlink(missing_ok=True)
    (RUNTIME / 'acl').write_text(
        'user ' + backend['mqttUsername'] + '\n'
        'topic write dmp/pub/' + SERIAL + '\n'
        'topic read dmp/sub/' + SERIAL + '\n\n'
        'user ' + device['username'] + '\n'
        'topic read dmp/pub/' + SERIAL + '\n'
        'topic write dmp/sub/' + SERIAL + '\n')
    print('账号配置已准备，已有密码保持不变。')
    print('主板连接信息保存在 runtime/device-connection.json。')
    print('后端私有配置保存在 runtime/driver-intercom.local.json。')


if __name__ == '__main__':
    main()
