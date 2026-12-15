# 周界左AI视频

2026-12-15现场确认：本轮仅将周界左的原相机画面替换为AI服务的处理后画面，右侧保持现状。

链路：Pad周界左窗口 → 带JWT的同源 `GET /api/device/perimeter/left/stream` → `http://192.168.188.151:8765/stream.mjpg`。后端按流转发，不录制、转码或重新识别，保留AI服务画面中的检测框；无音频。不直接在HTTPS页面嵌入HTTP地址，不将登录令牌放进URL。

本轮不读取153的状态，不增加红黄区报警或设备联动；区域编辑仍在AI方网页进行。原相机设备配置、其他视频窗口及右侧WHEP链路不变。AI断流时显示提示，8秒收不到可显示的帧则清除可见旧画面并重连，关闭窗口终止连接，不回退原相机画面。

## 现场升级

需要一起部署后端及Pad构建产物，仅替换其中一个不能生效。无需数据库结构迁移、LCD定点配置脚本或重配相机。

新配置 `middleware.PERIMETER_LEFT_BASE_URL` 在正常启动时按现有系统参数机制补入数据库，默认 `http://192.168.188.151:8765`。已有配置值优先，系统参数中可修改服务根地址，重启后端生效；空值停用。不填写 `/stream.mjpg` 路径，不填153的状态地址。参数与其他业务AI的8891端口和凭据独立。

202主机须能访问151的8765端口。升级后打开周界监控，确认左图带AI检测框、右图仍走原链路；关闭窗口后确认AI流请求停止。开发隔离测试不能替代现场图像及连通性验收。

## 验证与提交说明

后端测试：`python -m unittest discover -s tests -p test_perimeter_video.py`，以及 `test_system_config.py`。

Pad测试：`node --test tests/video/mjpeg.test.ts`、`node tests/video/perimeter-ai.browser.cjs`、`npm run build`。浏览器测试使用本机MJPEG样例、阻断全部现场网络，验证绘制、鉴权、断流重试、关闭释放和右侧链路保留。

建议Git提交说明：`fix(perimeter): 将周界左画面替换为AI处理视频`
