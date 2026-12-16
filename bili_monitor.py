#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""B 站直播间开播监听 + 自动录制。

工作方式：
1. 定时请求 B 站公开接口查询直播间状态；
2. live_status == 1（直播中）时取直播流地址，调用 ffmpeg 原样录制（不转码、不录屏幕）；
3. 下播后自动停止录制并继续监听；录制进程异常退出会自动重试。

依赖：Python 3.8+，ffmpeg（本项目自带 bin/ffmpeg，也可在 config.json 里指定其他路径）。
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime
from logging.handlers import TimedRotatingFileHandler
from pathlib import Path
from typing import Any, Optional

UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
LIVE_REFERER = "https://live.bilibili.com/"
ROOM_INFO_API = "https://api.live.bilibili.com/room/v1/Room/get_info?room_id={room_id}"
PLAY_INFO_API = (
    "https://api.live.bilibili.com/xlive/web-room/v2/index/getRoomPlayInfo"
    "?room_id={room_id}&protocol=0,1&format=0,1,2&codec=0,1&qn={qn}"
    "&platform=web&ptype=8"
)

STATUS_NAMES = {0: "未开播", 1: "直播中", 2: "轮播中"}

DEFAULTS = {
    "rooms": [],
    "poll_interval": 20,
    "quality": 10000,
    "output_dir": "recordings",
    "ffmpeg_path": "bin/ffmpeg",
    "cookie_file": "cookie.txt",
    "log_dir": "logs",
    "stall_timeout": 180,
}

log = logging.getLogger("bili-monitor")


# --------------------------------------------------------------------------- #
# 配置与工具函数
# --------------------------------------------------------------------------- #


def parse_room_id(value: str) -> int:
    """接受房间号、直播间链接、带 room_id 参数的链接。"""
    text = str(value).strip()
    if re.fullmatch(r"\d+", text):
        return int(text)
    match = re.search(
        r"(?:live\.bilibili\.com/(?:blanc/)?|/h5/|room_id=)(\d+)", text
    )
    if match:
        return int(match.group(1))
    raise ValueError(f"无法识别的直播间：{value}")


def safe_filename(name: str) -> str:
    cleaned = re.sub(r'[\\/:*?"<>|\x00-\x1f]+', "_", name).strip(" ._")
    return cleaned[:60] or "room"


def now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def unique_path(directory: Path, base: str, suffix: str) -> Path:
    path = directory / f"{base}{suffix}"
    index = 2
    while path.exists():
        path = directory / f"{base}-{index}{suffix}"
        index += 1
    return path


def resolve_ffmpeg(value: str, base_dir: Path) -> str:
    candidate = Path(value).expanduser()
    if not candidate.is_absolute():
        candidate = base_dir / candidate
    if candidate.is_file():
        return str(candidate)
    found = shutil.which(value)
    if found:
        return found
    raise SystemExit(
        f"找不到 ffmpeg：{value}\n"
        "请确认 bin/ffmpeg 存在，或在 config.json 里把 ffmpeg_path 改成 ffmpeg 的绝对路径。"
    )


def load_config(path: Path) -> dict[str, Any]:
    if not path.is_file():
        raise SystemExit(f"找不到配置文件：{path}")
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise SystemExit(f"配置文件不是有效的 JSON：{path}\n{exc}") from exc
    if not isinstance(raw, dict):
        raise SystemExit("配置文件顶层必须是一个 JSON 对象。")

    cfg: dict[str, Any] = {**DEFAULTS, **raw}
    base = path.parent.resolve()
    cfg["_base_dir"] = base
    cfg["_output_dir"] = (base / str(cfg["output_dir"])).resolve()
    cfg["_log_dir"] = (base / str(cfg["log_dir"])).resolve()
    cfg["_cookie_file"] = (base / str(cfg["cookie_file"])).resolve()
    cfg["_ffmpeg"] = resolve_ffmpeg(str(cfg["ffmpeg_path"]), base)

    try:
        cfg["poll_interval"] = max(5.0, float(cfg["poll_interval"]))
        cfg["quality"] = int(cfg["quality"])
        cfg["stall_timeout"] = max(0, int(cfg["stall_timeout"]))
    except (TypeError, ValueError) as exc:
        raise SystemExit(f"配置中的数字字段有误：{exc}") from exc
    return cfg


def build_rooms(cfg: dict[str, Any], overrides: list[str]) -> list[tuple[int, str]]:
    entries: list[tuple[Any, str]] = []
    if overrides:
        entries = [(rid, "") for rid in overrides]
    else:
        for item in cfg.get("rooms") or []:
            if isinstance(item, dict):
                raw_id = item.get("room_id") or item.get("url") or ""
                entries.append((raw_id, str(item.get("name") or "")))
            else:
                entries.append((item, ""))

    rooms: list[tuple[int, str]] = []
    seen: set[int] = set()
    for raw_id, name in entries:
        try:
            room_id = parse_room_id(str(raw_id))
        except ValueError as exc:
            raise SystemExit(str(exc)) from exc
        if room_id in seen:
            continue
        seen.add(room_id)
        rooms.append((room_id, name.strip() or f"room_{room_id}"))
    return rooms


def read_cookie(path: Path) -> str:
    try:
        text = path.read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        return ""
    except OSError as exc:
        log.warning("读取 Cookie 文件失败：%s", exc)
        return ""

    lines = []
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        lines.append(line)
    cookie = "; ".join(lines)
    # 只粘贴 SESSDATA 的值也可以
    if cookie and "=" not in cookie:
        cookie = f"SESSDATA={cookie}"
    return cookie


def setup_logging(log_dir: Path, verbose: bool) -> None:
    log_dir.mkdir(parents=True, exist_ok=True)
    log.setLevel(logging.DEBUG if verbose else logging.INFO)
    formatter = logging.Formatter("%(asctime)s %(levelname)s %(message)s", "%Y-%m-%d %H:%M:%S")

    file_handler = TimedRotatingFileHandler(
        log_dir / "monitor.log",
        when="midnight",
        backupCount=14,
        encoding="utf-8",
    )
    file_handler.setLevel(logging.INFO)
    file_handler.setFormatter(formatter)

    stream_handler = logging.StreamHandler(sys.stdout)
    stream_handler.setLevel(logging.DEBUG if verbose else logging.INFO)
    stream_handler.setFormatter(formatter)

    log.handlers[:] = [file_handler, stream_handler]
    log.propagate = False


# --------------------------------------------------------------------------- #
# B 站接口
# --------------------------------------------------------------------------- #


class BiliApi:
    def __init__(self, cookie: str = "") -> None:
        self.cookie = cookie

    def _get_json(self, url: str) -> dict[str, Any]:
        headers = {
            "User-Agent": UA,
            "Referer": LIVE_REFERER,
            "Accept": "application/json, text/plain, */*",
        }
        if self.cookie:
            headers["Cookie"] = self.cookie
        request = urllib.request.Request(url, headers=headers)
        try:
            with urllib.request.urlopen(request, timeout=15) as response:
                body = response.read()
        except urllib.error.HTTPError as exc:
            raise RuntimeError(f"HTTP {exc.code}") from exc
        except urllib.error.URLError as exc:
            raise RuntimeError(f"网络错误：{exc.reason}") from exc
        except TimeoutError as exc:
            raise RuntimeError("请求超时") from exc

        try:
            payload = json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise RuntimeError("接口返回的不是有效 JSON") from exc
        if not isinstance(payload, dict):
            raise RuntimeError("接口返回格式异常")
        return payload

    def room_info(self, room_id: int) -> dict[str, Any]:
        payload = self._get_json(ROOM_INFO_API.format(room_id=room_id))
        if payload.get("code") != 0:
            raise RuntimeError(
                f"查询直播间失败：code={payload.get('code')} "
                f"{payload.get('message') or payload.get('msg') or ''}".strip()
            )
        return payload.get("data") or {}

    def play_info(self, room_id: int, qn: int) -> dict[str, Any]:
        payload = self._get_json(PLAY_INFO_API.format(room_id=room_id, qn=qn))
        if payload.get("code") != 0:
            raise RuntimeError(
                f"获取直播流失败：code={payload.get('code')} "
                f"{payload.get('message') or payload.get('msg') or ''}".strip()
            )
        return payload.get("data") or {}


# 优先 FLV(H.264) 便于直接用播放器/ffmpeg 处理，其次 HLS。
STREAM_PREFERENCE = (
    ("http_stream", "flv", "avc"),
    ("http_stream", "flv", "hevc"),
    ("http_hls", "ts", "avc"),
    ("http_hls", "ts", "hevc"),
    ("http_hls", "fmp4", "avc"),
    ("http_hls", "fmp4", "hevc"),
)


class StreamInfo:
    def __init__(self, url: str, mode: str, qn: Optional[int], accept_qn: list[int]) -> None:
        self.url = url
        self.mode = mode  # "flv" 或 "hls"
        self.qn = qn
        self.accept_qn = accept_qn


def choose_stream(playurl: dict[str, Any]) -> Optional[StreamInfo]:
    streams = playurl.get("stream") or []
    for protocol, format_name, codec_name in STREAM_PREFERENCE:
        for stream in streams:
            if stream.get("protocol_name") != protocol:
                continue
            for fmt in stream.get("format") or []:
                if fmt.get("format_name") != format_name:
                    continue
                for codec in fmt.get("codec") or []:
                    if codec.get("codec_name") != codec_name:
                        continue
                    url_infos = codec.get("url_info") or []
                    if not url_infos:
                        continue
                    base_url = str(codec.get("base_url") or "")
                    if not base_url:
                        continue
                    url_info = url_infos[0]
                    host = str(url_info.get("host") or "").rstrip("/")
                    extra = str(url_info.get("extra") or "").lstrip("?")
                    separator = "" if base_url.endswith(("?", "&")) else "?"
                    url = f"{host}{base_url}{separator}{extra}"
                    return StreamInfo(
                        url=url,
                        mode="flv" if protocol == "http_stream" else "hls",
                        qn=codec.get("current_qn"),
                        accept_qn=list(codec.get("accept_qn") or []),
                    )
    return None


# --------------------------------------------------------------------------- #
# 单个直播间的监控与录制
# --------------------------------------------------------------------------- #


class RoomMonitor:
    def __init__(
        self,
        room_id: int,
        name: str,
        api: BiliApi,
        *,
        ffmpeg: str,
        output_dir: Path,
        quality: int,
        stall_timeout: int,
    ) -> None:
        self.room_id = room_id
        self.name = name
        self.api = api
        self.ffmpeg = ffmpeg
        self.output_dir = output_dir
        self.quality = quality
        self.stall_timeout = stall_timeout

        self.last_status: Optional[int] = None
        self.warned_quality = False
        self.proc: Optional[subprocess.Popen[bytes]] = None
        self.rec_path: Optional[Path] = None
        self.rec_meta: Optional[dict[str, Any]] = None
        self.rec_meta_path: Optional[Path] = None
        self.rec_log: Optional[Any] = None
        self.last_size = 0
        self.last_growth = 0.0

    @property
    def label(self) -> str:
        return f"{self.name}({self.room_id})"

    # ---- 状态轮询 --------------------------------------------------------- #

    def tick(self) -> None:
        try:
            info = self.api.room_info(self.room_id)
        except Exception as exc:  # noqa: BLE001 - 单次失败不应退出整个监控
            log.warning("[%s] 查询状态失败：%s", self.label, exc)
            return

        status = info.get("live_status")
        if status == 1:
            if self.last_status != 1:
                title = info.get("title") or "(无标题)"
                log.info("[%s] 检测到开播：%s", self.label, title)
            self._handle_live(info)
        elif status in (0, 2):
            if self.proc is not None:
                reason = "直播间已下播" if status == 0 else "直播间处于轮播"
                self._stop_recording(reason)
            if self.last_status == 1:
                log.info("[%s] 已下播，继续监听。", self.label)
            elif self.last_status is None:
                state = "当前未开播" if status == 0 else "当前未开播（轮播中）"
                log.info("[%s] %s，继续监听。", self.label, state)
        else:
            log.warning("[%s] 未知 live_status=%r，保持当前状态。", self.label, status)
        self.last_status = status

    def shutdown(self) -> None:
        if self.proc is not None:
            self._stop_recording("监控程序退出")

    # ---- 直播中 ----------------------------------------------------------- #

    def _handle_live(self, info: dict[str, Any]) -> None:
        if self.proc is not None:
            return_code = self.proc.poll()
            if return_code is None:
                self._check_stall()
            else:
                log.warning(
                    "[%s] 录制进程已退出（code=%s），直播间仍在线，重新开始录制。",
                    self.label,
                    return_code,
                )
                self._stop_recording(f"ffmpeg 退出 code={return_code}")

        if self.proc is None:
            self._start_recording(info)

    def _start_recording(self, info: dict[str, Any]) -> None:
        try:
            data = self.api.play_info(self.room_id, self.quality)
            playurl = (data.get("playurl_info") or {}).get("playurl") or {}
            stream = choose_stream(playurl)
            if stream is None:
                raise RuntimeError("接口没有返回可用的直播流")
        except Exception as exc:  # noqa: BLE001
            log.warning("[%s] 获取直播流失败：%s", self.label, exc)
            return

        if (
            stream.qn is not None
            and self.quality
            and stream.qn < self.quality
            and not self.warned_quality
        ):
            self.warned_quality = True
            log.warning(
                "[%s] 请求画质 qn=%s，B 站实际下发 qn=%s（未登录通常只能拿到高清）。"
                "如需原画：把浏览器里的登录 Cookie 写入 cookie.txt 后重启监控。",
                self.label,
                self.quality,
                stream.qn,
            )

        try:
            self.output_dir.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            log.error("[%s] 创建录制目录失败：%s", self.label, exc)
            return

        timestamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        base = f"{safe_filename(self.name)}_{self.room_id}_{timestamp}"
        extension = ".flv" if stream.mode == "flv" else ".ts"
        path = unique_path(self.output_dir, base, extension)
        ffmpeg_log_path = path.with_name(path.name + ".ffmpeg.log")

        try:
            ffmpeg_log = open(ffmpeg_log_path, "wb")
        except OSError as exc:
            log.error("[%s] 无法创建 ffmpeg 日志：%s", self.label, exc)
            return

        command = [
            self.ffmpeg,
            "-hide_banner",
            "-loglevel",
            "warning",
            "-y",
            "-user_agent",
            UA,
            "-headers",
            f"Referer: {LIVE_REFERER}\r\nOrigin: https://live.bilibili.com\r\n",
            "-reconnect",
            "1",
            "-reconnect_streamed",
            "1",
            "-reconnect_delay_max",
            "5",
            "-i",
            stream.url,
            "-c",
            "copy",
            "-dn",
            "-sn",
            "-f",
            "flv" if stream.mode == "flv" else "mpegts",
            str(path),
        ]
        try:
            proc = subprocess.Popen(
                command,
                stdin=subprocess.PIPE,
                stdout=subprocess.DEVNULL,
                stderr=ffmpeg_log,
            )
        except OSError as exc:
            ffmpeg_log.close()
            log.error("[%s] 启动 ffmpeg 失败：%s", self.label, exc)
            return

        meta = {
            "room_id": self.room_id,
            "name": self.name,
            "title": info.get("title") or "",
            "uid": info.get("uid"),
            "live_time": info.get("live_time"),
            "requested_qn": self.quality,
            "recorded_qn": stream.qn,
            "format": stream.mode,
            "started_at": now_iso(),
            "ended_at": None,
            "stop_reason": None,
            "file": path.name,
            "size_bytes": None,
        }

        self.proc = proc
        self.rec_path = path
        self.rec_meta = meta
        self.rec_meta_path = path.with_name(path.stem + ".meta.json")
        self.rec_log = ffmpeg_log
        self.last_size = 0
        self.last_growth = time.monotonic()
        self._save_meta()

        log.info("[%s] 开始录制：%s（qn=%s）", self.label, path, stream.qn)

    def _check_stall(self) -> None:
        if self.proc is None or self.rec_path is None:
            return
        try:
            size = self.rec_path.stat().st_size
        except OSError:
            size = 0
        now = time.monotonic()
        if size != self.last_size:
            self.last_size = size
            self.last_growth = now
            return
        if self.stall_timeout and now - self.last_growth >= self.stall_timeout:
            log.warning(
                "[%s] 录制文件已 %s 秒没有增长，可能卡住了，重启录制。",
                self.label,
                int(now - self.last_growth),
            )
            self._stop_recording("录制卡住，自动重启")

    # ---- 录制收尾 --------------------------------------------------------- #

    def _stop_recording(self, reason: str) -> None:
        proc = self.proc
        if proc is not None:
            log.info("[%s] 停止录制：%s", self.label, reason)
            if proc.poll() is None:
                try:
                    if proc.stdin is not None:
                        proc.stdin.write(b"q\n")
                        proc.stdin.flush()
                        proc.stdin.close()
                except (BrokenPipeError, OSError, ValueError):
                    pass
                try:
                    proc.wait(timeout=20)
                except subprocess.TimeoutExpired:
                    log.warning("[%s] ffmpeg 未在 20 秒内退出，强制结束。", self.label)
                    proc.terminate()
                    try:
                        proc.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                        proc.wait(timeout=5)
            else:
                try:
                    if proc.stdin is not None:
                        proc.stdin.close()
                except (BrokenPipeError, OSError, ValueError):
                    pass

        self._finalize(reason)

    def _finalize(self, reason: str) -> None:
        if self.rec_meta is not None:
            meta = self.rec_meta
            meta["ended_at"] = now_iso()
            meta["stop_reason"] = reason
            size: Optional[int] = None
            if self.rec_path is not None and self.rec_path.exists():
                try:
                    size = self.rec_path.stat().st_size
                except OSError:
                    size = None
                if size is not None:
                    meta["size_bytes"] = size
                    if size == 0:
                        meta["empty_file_removed"] = True
                        try:
                            self.rec_path.unlink()
                        except OSError:
                            pass
            self._save_meta()
            log.info(
                "[%s] 录制结束：%s（%s，%s 字节）",
                self.label,
                meta.get("file"),
                reason,
                size if size is not None else "?",
            )

        if self.rec_log is not None:
            try:
                self.rec_log.close()
            except OSError:
                pass

        self.proc = None
        self.rec_path = None
        self.rec_meta = None
        self.rec_meta_path = None
        self.rec_log = None
        self.last_size = 0
        self.last_growth = 0.0

    def _save_meta(self) -> None:
        if self.rec_meta is None or self.rec_meta_path is None:
            return
        tmp_path = self.rec_meta_path.with_name(self.rec_meta_path.name + ".tmp")
        try:
            tmp_path.write_text(
                json.dumps(self.rec_meta, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            os.replace(tmp_path, self.rec_meta_path)
        except OSError as exc:
            log.warning("[%s] 写入录制元数据失败：%s", self.label, exc)
            try:
                tmp_path.unlink()
            except OSError:
                pass


# --------------------------------------------------------------------------- #
# 入口
# --------------------------------------------------------------------------- #


def check_rooms(rooms: list[tuple[int, str]], api: BiliApi) -> None:
    for room_id, name in rooms:
        try:
            info = api.room_info(room_id)
        except Exception as exc:  # noqa: BLE001
            log.error("[%s] 查询失败：%s", name, exc)
            continue
        status = info.get("live_status")
        label = name if name != f"room_{room_id}" else f"room_{room_id}"
        log.info(
            "[%s] %s | 标题：%s",
            label,
            STATUS_NAMES.get(status, f"未知状态({status})"),
            info.get("title") or "(无标题)",
        )


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="监听 B 站直播间，开播后自动用 ffmpeg 录制直播流。"
    )
    parser.add_argument(
        "-c",
        "--config",
        default=str(Path(__file__).with_name("config.json")),
        help="配置文件路径（默认：脚本同目录的 config.json）",
    )
    parser.add_argument(
        "--room",
        action="append",
        default=[],
        help="临时指定直播间（房间号或链接），可重复；指定后忽略配置文件里的 rooms",
    )
    parser.add_argument(
        "--duration",
        type=int,
        default=0,
        help="运行指定秒数后自动退出（测试用，0 表示一直运行）",
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="只查询一次开播状态，不录制",
    )
    parser.add_argument("--verbose", action="store_true", help="输出更详细的日志")
    args = parser.parse_args(argv)

    config_path = Path(args.config).expanduser().resolve()
    cfg = load_config(config_path)
    rooms = build_rooms(cfg, args.room)
    if not rooms:
        raise SystemExit(
            "还没有配置直播间。\n"
            "请编辑 config.json 的 rooms，或临时用：python3 bili_monitor.py --room 房间号"
        )

    setup_logging(cfg["_log_dir"], args.verbose)
    cookie = read_cookie(cfg["_cookie_file"])
    if cookie:
        log.info("已加载登录 Cookie，将用于提高可录制画质。")
    else:
        log.info("未配置登录 Cookie（只能录制免登录画质）。")
    api = BiliApi(cookie)

    if args.check:
        check_rooms(rooms, api)
        return 0

    monitors = [
        RoomMonitor(
            room_id,
            name,
            api,
            ffmpeg=cfg["_ffmpeg"],
            output_dir=cfg["_output_dir"],
            quality=cfg["quality"],
            stall_timeout=cfg["stall_timeout"],
        )
        for room_id, name in rooms
    ]

    stop_event = threading.Event()

    def handle_signal(signum: int, _frame: Any) -> None:
        stop_event.set()

    for signum in (signal.SIGINT, signal.SIGTERM):
        try:
            signal.signal(signum, handle_signal)
        except (ValueError, OSError):
            pass

    log.info(
        "开始监听 %s，轮询间隔 %s 秒，输出目录 %s",
        "、".join(m.label for m in monitors),
        cfg["poll_interval"],
        cfg["_output_dir"],
    )
    deadline = time.monotonic() + args.duration if args.duration > 0 else None

    try:
        while not stop_event.is_set():
            for monitor in monitors:
                if stop_event.is_set():
                    break
                monitor.tick()
                if stop_event.is_set():
                    break
                stop_event.wait(0.5)

            if deadline is not None and time.monotonic() >= deadline:
                log.info("已运行 %s 秒，准备退出。", args.duration)
                break

            wait_seconds = cfg["poll_interval"]
            if deadline is not None:
                wait_seconds = min(wait_seconds, max(0.0, deadline - time.monotonic()))
            if wait_seconds > 0:
                stop_event.wait(wait_seconds)
            if deadline is not None and time.monotonic() >= deadline:
                log.info("已运行 %s 秒，准备退出。", args.duration)
                break
    except KeyboardInterrupt:
        pass
    finally:
        for monitor in monitors:
            monitor.shutdown()
        log.info("监控已退出。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
