# B 站直播自动录制

监听指定直播间：检测到开播就自动录制直播流，下播自动停止并继续监听。

它直接录制 B 站下发的视频/音频流（不转码、不抓屏幕），比录屏清晰、省资源。已验证可以正常录制 720P 和 1080P 原画（H.264/AAC）直播流。

## 快速开始

先准备 ffmpeg 和配置文件：

```bash
bash setup_ffmpeg.sh                 # 下载 ffmpeg 到 bin/ffmpeg（约 20MB）
cp config.example.json config.json   # 再编辑 config.json
```

`setup_ffmpeg.sh` 从 PyPI 上的 `imageio-ffmpeg` 下载 ffmpeg 可执行文件（Apple Silicon 上验证过版本 9.0）。如果已有 ffmpeg，可以跳过这一步，把 `config.json` 里的 `ffmpeg_path` 改成 `ffmpeg` 或 ffmpeg 的绝对路径。

仓库不包含 `cookie.txt`、`config.json`、`recordings/`、`logs/` 和 `bin/ffmpeg`，避免上传登录凭证、录制内容和大文件。

1. 编辑 `config.json`，填入房间号和名字：

   ```json
   {
     "rooms": [
       {"room_id": 123456, "name": "某主播"}
     ],
     "poll_interval": 20,
     "quality": 10000,
     "output_dir": "recordings",
     "ffmpeg_path": "bin/ffmpeg",
     "cookie_file": "cookie.txt",
     "log_dir": "logs",
     "stall_timeout": 180
   }
   ```

   `room_id` 也可以直接填直播间链接（如 `https://live.bilibili.com/123456`）。

2. 先确认能读到状态：

   ```bash
   python3 bili_monitor.py --check
   ```

   输出类似 `[某主播] 直播中 | 标题：...`。

3. 开始监听：

   ```bash
   python3 bili_monitor.py
   ```

   按 `Ctrl+C` 退出。开播后的文件在 `recordings/`，录制开始会打印一行日志。

临时监听某个房间、不改配置：

```bash
python3 bili_monitor.py --room 123456
```

测试（如果正在直播，会实际录一小段后自动退出）：

```bash
python3 bili_monitor.py --room 123456 --duration 30
```

## 画质与 Cookie

默认请求原画（`quality: 10000`）。未登录时 B 站通常只下发 720P（qn=250），日志会给出提示。

想尝试原画，把浏览器的登录 Cookie 放进 `cookie.txt`：

1. 在浏览器登录 `live.bilibili.com`，打开开发者工具（⌥⌘I）；
2. 切到 Network，刷新页面，任选一个 `api.live.bilibili.com` 请求；
3. 在 Request Headers 里找到 `Cookie`，复制整行，粘贴到 `cookie.txt`；
4. 保存后重启监控。

只粘贴 `SESSDATA` 的值也可以。Cookie 等同于登录凭证，请勿泄露或上传；过期后重新复制即可。

`quality` 可填的 qn 常见值：10000 原画、400 蓝光、250 超清、150 高清、80 流畅。实际能拿到什么画质取决于账号权限和主播设置。

## 输出文件

- `recordings/<名字>_<房间号>_<开始时间>.flv`：直连 FLV 流；如果只能走 HLS 则输出 `.ts`。IINA、VLC、ffmpeg 都能直接播放。
- 同名 `.meta.json`：标题、UID、开播时间、实际 qn、开始/结束时间、停止原因等。
- 同名 `.flv.ffmpeg.log`：ffmpeg 日志，正常时为空，排错时看它。
- 需要 MP4 可无损转封装：

  ```bash
  ./bin/ffmpeg -i recordings/xxx.flv -c copy recordings/xxx.mp4
  ```

## 后台常驻

先把 `rooms` 填好，然后：

```bash
bash service.sh install    # 安装为 LaunchAgent，登录后自动启动，异常退出自动拉起
bash service.sh status
bash service.sh uninstall
```

日志在 `logs/`。注意：Mac 睡眠时监听和录制都会暂停，直播内容会漏录；如果要长时间挂机，请保持系统唤醒，例如手动用 `caffeinate -i python3 bili_monitor.py` 运行（合上笔记本盖子仍会睡眠）。

## 工作原理与限制

- 每 `poll_interval` 秒请求 `get_info`；只认 `live_status == 1`，轮播（2）不录。
- 发现开播后请求 `getRoomPlayInfo` 取流，用 `ffmpeg -c copy` 直接封装录制。最多延迟一个轮询周期才开始，开头几秒可能录不到。
- 下播后发 `q` 让 ffmpeg 正常收尾；ffmpeg 异常退出会在下一轮重试；文件 180 秒不增长视为卡住，自动重启并另起一个文件。
- 查询接口临时失败时会保留当前录制，不会误停。
- 未登录只能录到免登录画质；Cookie 失效后会退回低画质，重新更新 Cookie 并重启即可。
- 不录弹幕。需要弹幕、更完善的断线续录或切片，可以看看 BililiveRecorder、bililive-go 这类现成工具。
- 请只录制你有权录制的内容，并遵守平台规则和著作权要求。
