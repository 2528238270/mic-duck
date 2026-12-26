"""MicDuck 入口：``--check`` 自检、``--console`` 调试、默认托盘常驻。

``import main`` 没有副作用：不打开音频、不建互斥体。真正做事的只有 ``main()``。
PIL / pystray 只在托盘相关函数里才导入，``--check`` 和 ``--console`` 不需要它们。
"""

from __future__ import annotations

import argparse
import ctypes
import dataclasses
import logging
import logging.handlers
import math
import os
import subprocess
import sys
import threading
import time
from ctypes import wintypes
from pathlib import Path
from typing import Any, Callable, Iterable, Optional

import audio_engine
from audio_engine import Config, DuckEngine, State

APP_TITLE = "MicDuck 说话自动降音乐"
TRAY_NAME = "micduck"
MUTEX_NAME = r"Local\MicDuck.SingleInstance"
ENV_CONFIG = "MIC_DUCK_CONFIG"

BASE_DIR = (
    Path(sys.executable).resolve().parent
    if getattr(sys, "frozen", False)
    else Path(__file__).resolve().parent
)
DEFAULT_CONFIG_PATH = BASE_DIR / "config.json"
LOCAL_CONFIG_PATH = BASE_DIR / "config.local.json"
LOG_PATH = BASE_DIR / "scratch" / "mic-duck.log"

STATE_LABELS = {
    State.IDLE: "监听",
    State.DUCKING: "压低中",
    State.HOLD: "保持压低",
    State.RELEASING: "恢复中",
}
MODE_LABELS = {"music_only": "仅音乐软件", "all_audio": "全部音频"}
TRIGGER_MODE_LABELS = {"mic_in_use": "仅在软件用麦时", "always_vad": "始终监听人声"}

ICON_COLORS = {
    "listening": (63, 185, 80),
    "ducking": (240, 136, 62),
    "paused": (139, 148, 158),
}
ICON_OUTLINE = (28, 32, 36, 255)
ICON_KINDS = ("listening", "ducking", "paused")
_ICON_SIZE = 256

_MB_ICONERROR = 0x00000010
_MB_ICONINFORMATION = 0x00000040
_ERROR_ALREADY_EXISTS = 183

# 单实例互斥体句柄放模块级全局保活：句柄一关，互斥体就没了
_mutex_handle: Optional[int] = None

log = logging.getLogger("micduck.main")


# ---------------------------------------------------------------------------
# Win32 小工具
# ---------------------------------------------------------------------------


def _enable_dpi_awareness() -> None:
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
    except (AttributeError, OSError):
        # Win7/8 没有 shcore；已经设置过会返回 E_ACCESSDENIED。都忽略
        pass


def _redirect_missing_streams() -> None:
    """pythonw.exe 下 sys.stdout / sys.stderr 是 None，第三方库一写就把进程弄崩。"""
    if sys.stdout is None:
        sys.stdout = open(os.devnull, "w", encoding="utf-8")
    if sys.stderr is None:
        sys.stderr = open(os.devnull, "w", encoding="utf-8")


def _make_streams_tolerant() -> None:
    """Windows 控制台多半是 GBK，遇到编不了的字符用 ? 顶替而不是抛异常。"""
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors="replace")
        except (AttributeError, ValueError):
            pass


def show_message(text: str, caption: str = APP_TITLE, flags: int = _MB_ICONINFORMATION) -> None:
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    user32.MessageBoxW.argtypes = [wintypes.HWND, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.UINT]
    user32.MessageBoxW.restype = ctypes.c_int
    user32.MessageBoxW(None, text, caption, flags)


def acquire_single_instance() -> bool:
    """True = 本进程拿到了单实例互斥体；False = 已有 MicDuck 在跑。

    两个实例会互相覆盖「原音量」缓存，把音量卡死在低值，所以第二次启动直接退出。
    """
    global _mutex_handle
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateMutexW.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_wchar_p]
    kernel32.CreateMutexW.restype = ctypes.c_void_p
    handle = kernel32.CreateMutexW(None, 0, MUTEX_NAME)
    if not handle:
        raise ctypes.WinError(ctypes.get_last_error())
    _mutex_handle = handle
    return ctypes.get_last_error() != _ERROR_ALREADY_EXISTS


# ---------------------------------------------------------------------------
# 日志与配置
# ---------------------------------------------------------------------------


def setup_logging(*, console: bool) -> None:
    LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
    formatter = logging.Formatter(
        "%(asctime)s %(levelname)s %(threadName)s %(name)s: %(message)s", "%Y-%m-%d %H:%M:%S"
    )
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    file_handler = logging.handlers.RotatingFileHandler(
        LOG_PATH, maxBytes=512 * 1024, backupCount=1, encoding="utf-8"
    )
    file_handler.setFormatter(formatter)
    root.addHandler(file_handler)
    if console:
        stream_handler = logging.StreamHandler(sys.stderr)
        stream_handler.setFormatter(formatter)
        root.addHandler(stream_handler)

    def _log_unhandled(exc_type: Any, exc_value: Any, exc_tb: Any) -> None:
        if issubclass(exc_type, KeyboardInterrupt):
            sys.__excepthook__(exc_type, exc_value, exc_tb)
            return
        log.critical("主线程未捕获异常", exc_info=(exc_type, exc_value, exc_tb))

    def _log_thread_unhandled(args: Any) -> None:
        if issubclass(args.exc_type, KeyboardInterrupt):
            return
        thread_name = args.thread.name if args.thread is not None else "unknown"
        log.critical(
            "线程 %s 未捕获异常", thread_name, exc_info=(args.exc_type, args.exc_value, args.exc_traceback)
        )

    sys.excepthook = _log_unhandled
    threading.excepthook = _log_thread_unhandled


def resolve_config_path(cli_path: Optional[str]) -> Path:
    """优先级：命令行 --config > 环境变量 MIC_DUCK_CONFIG > config.local.json（若存在）> config.json。"""
    if cli_path:
        return Path(cli_path).absolute()
    from_env = os.environ.get(ENV_CONFIG)
    if from_env:
        return Path(from_env).absolute()
    if LOCAL_CONFIG_PATH.exists():
        return LOCAL_CONFIG_PATH
    return DEFAULT_CONFIG_PATH


def load_config_for_start(cfg_path: Path) -> tuple[Config, list[str]]:
    """启动时读配置：文件缺失或解析不了不阻拦启动，用默认配置并把原因带回给界面提示。"""
    try:
        cfg, warnings = Config.load(cfg_path)
    except FileNotFoundError:
        log.warning("配置文件 %s 不存在，使用默认配置", cfg_path)
        return Config(), [f"找不到配置文件 {cfg_path.name}，已使用默认配置"]
    except Exception as exc:
        log.error("配置文件 %s 无法解析，使用默认配置：%s", cfg_path, exc)
        return Config(), [f"配置文件解析失败，已使用默认配置：{exc}"]
    for warning in warnings:
        log.warning("配置项回退默认值：%s", warning)
    return cfg, warnings


# ---------------------------------------------------------------------------
# --check
# ---------------------------------------------------------------------------


def _format_device(device: dict[str, Any]) -> str:
    return (
        f"{device['name']} | hostapi={device['hostapi_name']} | "
        f"默认采样率={device['default_samplerate']:.0f}Hz | 输入通道数={device['max_input_channels']}"
    )


def _match_label(name: str, cfg: Config) -> str:
    lowered = (name or "").lower()
    exclude = {str(item).strip().lower() for item in cfg.exclude_processes}
    music = {str(item).strip().lower() for item in cfg.music_processes}
    if lowered in exclude:
        return "excluded"
    if lowered in music:
        return "music"
    return "other"


def run_check(cfg_path: Path) -> int:
    """自检：设备 -> 采集 300ms -> 配置摘要 -> 会话枚举。退出码 0 正常，2 麦克风打不开，3 会话枚举失败。"""
    print(f"MicDuck 自检    配置文件: {cfg_path}")
    sd = audio_engine.load_sounddevice()

    print("[1/4] 默认输入设备")
    try:
        system_default = audio_engine.describe_device(sd, int(sd.query_devices(kind="input")["index"]))
        print(f"系统默认输入设备: {_format_device(system_default)} (index {system_default['index']})")
    except Exception as exc:
        print(f"没有可用的默认输入设备，退出码 2：{exc}")
        return 2
    candidates = audio_engine.candidate_input_devices(sd)
    if not candidates:
        print("找不到任何输入设备，退出码 2")
        return 2
    order = " -> ".join(f"{item['index']}([{item['hostapi_name']}])" for item in candidates)
    print(f"实际会用的设备 index: {candidates[0]['index']}（优先 WASAPI 默认输入，打不开再退到系统默认）")
    print(f"候选顺序: {order}")

    print("[2/4] 打开 16kHz 单声道流，读取约 300ms")
    expected_frames = audio_engine.SAMPLE_RATE * 3 // 10
    stream = None
    device: dict[str, Any] = {}
    data: Any = None
    notes: list[str] = []
    try:
        stream, device = audio_engine.open_input_stream(sd, notes=notes)
        stream.start()
        data, _overflowed = stream.read(expected_frames)
    except Exception as exc:
        print(f"麦克风打不开，退出码 2：{exc}")
        return 2
    finally:
        if stream is not None:
            audio_engine._close_quietly(stream)
    for note in notes:
        print(f"    候选设备打不开：{note}")
    frames = int(data.shape[0])
    if frames < audio_engine.FRAME_SIZE:
        print(f"只收到 {frames} 帧（应有 {expected_frames}），麦克风没有数据，退出码 2")
        return 2
    squares = 0.0
    bands = 0.0
    chunks = 0
    for start in range(0, frames - frames % audio_engine.FRAME_SIZE, audio_engine.FRAME_SIZE):
        chunk_rms, chunk_band = audio_engine.frame_features(data[start:start + audio_engine.FRAME_SIZE, 0])
        squares += chunk_rms * chunk_rms
        bands += chunk_band
        chunks += 1
    print(f"实际使用设备 index: {device['index']}    {_format_device(device)}")
    print(f"收到帧数: {frames}（应有 {expected_frames}）    平均 RMS: {math.sqrt(squares / chunks):.5f}    人声频段占比: {bands / chunks:.2f}")

    print("[3/4] 生效配置")
    cfg, notices = load_config_for_start(cfg_path)
    for notice in notices:
        print(f"    提示: {notice}")
    print(f"    模式: {cfg.mode}（{MODE_LABELS.get(cfg.mode, cfg.mode)}）    启用: {'是' if cfg.enabled else '否（已暂停）'}")
    print(f"    触发方式: {cfg.trigger_mode}（{TRIGGER_MODE_LABELS.get(cfg.trigger_mode, cfg.trigger_mode)}）    忽略占麦进程: {', '.join(cfg.ignore_capture_processes) or '(无)'}")
    print(f"    灵敏度阈值 rms_threshold: {cfg.rms_threshold}    频段占比阈值 voice_band_ratio_min: {cfg.voice_band_ratio_min}")
    print(f"    压低比例 duck_ratio: {cfg.duck_ratio}（说话时保留原音量的 {cfg.duck_ratio * 100:.0f}%）")
    print(f"    压低用时 {cfg.attack_ms}ms / 静默保持 {cfg.release_delay_ms}ms / 恢复用时 {cfg.release_ms}ms")

    print("[4/4] 当前 WASAPI 音频会话")
    try:
        with audio_engine.com_apartment():
            raw_sessions = audio_engine.load_audio_utilities().GetAllSessions()
            sessions = []
            for raw in raw_sessions:
                try:
                    sessions.append(audio_engine.PycawSession(raw))
                except Exception as exc:
                    print(f"    (跳过一个读不出信息的会话: {exc})")
            print(f"共 {len(sessions)} 个会话:")
            for session in sessions:
                display = session.name or "(系统声音)"
                try:
                    state = "active" if session.active else "inactive"
                    volume = session.get_volume() * 100
                    muted = "是" if session.muted else "否"
                except Exception as exc:
                    print(f"    {display:<30} pid={session.pid:<6} 读取失败: {exc}")
                    continue
                print(
                    f"    {display:<30} pid={session.pid:<6} {state:<8} "
                    f"音量={volume:5.1f}%  静音={muted}  匹配={_match_label(session.name, cfg)}"
                )
            capture_sessions = audio_engine.default_capture_enumerator()
            ignore_set = {str(item).strip().lower() for item in cfg.ignore_capture_processes}
            own_pid = os.getpid()
            print(f"当前麦克风占用会话 ({len(capture_sessions)} 个):")
            for cap in capture_sessions:
                display = cap.name or "(系统)"
                cap_state = "active" if cap.active else "inactive"
                if not cap.active:
                    tag = "未激活"
                elif cap.pid == 0:
                    tag = "系统"
                elif cap.pid == own_pid:
                    tag = "本进程"
                elif cap.name in ignore_set:
                    tag = "已忽略"
                else:
                    tag = "触发"
                print(f"    {display:<30} pid={cap.pid:<6} {cap_state:<8} 状态={tag}")
            # 离开 with 之前先放掉 COM 指针
            del sessions, raw_sessions
    except Exception as exc:
        print(f"枚举音频会话失败，退出码 3：{exc}")
        return 3

    print("自检通过，退出码 0")
    return 0


# ---------------------------------------------------------------------------
# --console
# ---------------------------------------------------------------------------


def _format_status_line(engine: DuckEngine) -> str:
    state = engine.state
    if engine.cfg.trigger_mode == "mic_in_use":
        capturers = ",".join(engine.active_capturers) if engine.active_capturers else "无"
        return (
            f"[{time.strftime('%H:%M:%S')}] 触发=软件用麦 占麦={capturers} "
            f"状态={state.name}({STATE_LABELS[state]}) "
            f"factor={engine.factor:.3f} 受控会话={len(engine.controller.cached)}"
        )
    features = engine.last_features
    if features is None:
        rms_text, band_text, extra = "-", "-", "  (还没收到麦克风数据)"
    else:
        rms_text, band_text = f"{features[0]:.4f}", f"{features[1]:.2f}"
        extra = "  (麦克风数据已过期)" if features[2] > engine.FEATURE_STALE_S else ""
    return (
        f"[{time.strftime('%H:%M:%S')}] rms={rms_text} 频段={band_text} "
        f"判定={'是' if engine.voice else '否'} 状态={state.name}({STATE_LABELS[state]}) "
        f"factor={engine.factor:.3f} 受控会话={len(engine.controller.cached)}{extra}"
    )


def run_console(cfg_path: Path) -> int:
    """引擎 + 每 250ms 一行实时状态。Ctrl+C 恢复音量后退出，退出码 0。"""
    cfg, notices = load_config_for_start(cfg_path)
    print_lock = threading.Lock()
    last = {"state": None, "mic_ok": True}

    def emit(line: str) -> None:
        with print_lock:
            print(line, file=sys.stderr, flush=True)

    def on_event(state: State, factor: float, voice: bool, rms: float, band_ratio: float) -> None:
        # 回调在引擎线程里跑，每次 factor 变化都会来一次；这里只打印状态切换和麦克风状态变化
        mic_ok = engine.capture_error is None
        if mic_ok != last["mic_ok"]:
            last["mic_ok"] = mic_ok
            emit("麦克风已恢复" if mic_ok else f"麦克风不可用：{engine.capture_error}")
        if state is not last["state"]:
            previous = STATE_LABELS.get(last["state"], str(last["state"])) if last["state"] else "启动"
            emit(
                f"状态 {previous} -> {state.name}({STATE_LABELS[state]})  "
                f"rms={rms:.4f} 频段={band_ratio:.2f} factor={factor:.3f} 受控会话={len(engine.controller.cached)}"
            )
            last["state"] = state

    engine = DuckEngine(cfg, mic=True, on_event=on_event)
    handle = audio_engine.register_restore(engine)
    emit(
        f"MicDuck 控制台模式  配置: {cfg_path}  模式: {cfg.mode}  触发方式: {cfg.trigger_mode}  灵敏度: {cfg.rms_threshold}  "
        f"频段阈值: {cfg.voice_band_ratio_min}  压低比例: {cfg.duck_ratio}  启用: {cfg.enabled}"
    )
    for notice in notices:
        emit(f"提示: {notice}")
    emit("按 Ctrl+C 退出。")
    engine.start()
    try:
        next_line = time.monotonic() + 0.25
        while True:
            time.sleep(max(0.0, next_line - time.monotonic()))
            next_line = time.monotonic() + 0.25
            emit(_format_status_line(engine))
    except KeyboardInterrupt:
        emit("收到 Ctrl+C，正在恢复音量并退出…")
    finally:
        engine.stop()
        handle.unregister()
    return 0


# ---------------------------------------------------------------------------
# 托盘
# ---------------------------------------------------------------------------


def render_icon(kind: str) -> Any:
    """256x256 RGBA 透明底，正中一个带 2px 深色描边的填充圆点。

    4 倍超采样画完再缩小，边缘才不毛糙。启动时三种各渲染一次缓存，不要每帧重画。
    """
    from PIL import Image, ImageDraw

    if kind not in ICON_COLORS:
        raise ValueError(f"未知图标类别: {kind!r}")
    scale = 4
    size = _ICON_SIZE * scale
    image = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    draw = ImageDraw.Draw(image)
    margin = 24 * scale
    draw.ellipse(
        (margin, margin, size - margin, size - margin),
        fill=ICON_COLORS[kind] + (255,),
        outline=ICON_OUTLINE,
        width=2 * scale,
    )
    return image.resize((_ICON_SIZE, _ICON_SIZE), Image.Resampling.LANCZOS)


def _import_pystray() -> Any:
    import pystray

    return pystray


def _near(value: float, target: float) -> bool:
    return abs(float(value) - float(target)) < 1e-9


def _notify(icon: Any, text: str) -> None:
    notify = getattr(icon, "notify", None)
    if notify is None:
        return
    try:
        notify(text)
    except Exception:
        log.exception("托盘气泡提示失败")


class TrayApp:
    """托盘界面的全部状态：配置、引擎、三张缓存图标、当前显示的图标类别。"""

    def __init__(
        self,
        cfg_path: Path,
        cfg: Config,
        notices: Iterable[str] = (),
        *,
        session_enumerator: Optional[Callable[[], Iterable[Any]]] = None,
        capture_enumerator: Optional[Callable[[], Iterable[Any]]] = None,
    ) -> None:
        self.cfg_path = cfg_path
        self.cfg = cfg
        self.notices = list(notices)
        self.engine = DuckEngine(
            cfg,
            session_enumerator=session_enumerator,
            capture_enumerator=capture_enumerator,
            mic=True,
            on_event=self.on_engine_event,
        )
        self.icon: Any = None
        self._icons = {kind: render_icon(kind) for kind in ICON_KINDS}
        self._kind: Optional[str] = None
        self._lock = threading.Lock()
        self._icon_lock = threading.RLock()

    # -- 图标 ------------------------------------------------------------

    def current_kind(self) -> str:
        engine = self.engine
        if not engine.enabled or engine.capture_error is not None:
            return "paused"
        if engine.state in (State.DUCKING, State.HOLD, State.RELEASING):
            return "ducking"
        return "listening"

    def refresh_icon(self, force: bool = False) -> None:
        """仅在图标类别变化时更新托盘图标。_kind 记录的是「托盘上实际显示的类别」，没推成功就不记。"""
        kind = self.current_kind()
        with self._icon_lock:
            if kind == self._kind and not force:
                return
            if self._push_icon(kind):
                self._kind = kind

    def _push_icon(self, kind: str) -> bool:
        """把缓存好的图标交给 pystray。返回 False 表示图标窗口还没就绪，这次跳过。调用方需持有 _icon_lock。"""
        icon = self.icon
        if icon is None:
            return False
        # pystray 的 icon 赋值在调用线程里直接发 NIM_MODIFY，所以放在引擎回调线程里做没问题；
        # 但窗口没就绪时跳过，setup 回调就绪后会补一次
        if not (getattr(icon, "_running", False) and icon.visible):
            return False
        icon.icon = self._icons[kind]
        return True

    def on_engine_event(self, state: State, factor: float, voice: bool, rms: float, band_ratio: float) -> None:
        self.refresh_icon()

    def _setup(self, icon: Any) -> None:
        with self._icon_lock:
            icon.visible = True
        self.refresh_icon(force=True)
        for notice in self.notices:
            _notify(icon, notice)

    # -- 菜单动作 --------------------------------------------------------

    def commit(self, **changes: Any) -> None:
        """改一项配置：先让引擎应用（含恢复旧压低），再写回配置文件（其他键原样保留）。"""
        new_cfg = dataclasses.replace(self.cfg, **changes)
        try:
            self.engine.apply_config(new_cfg)
        except Exception:
            log.exception("应用新配置失败：%r", changes)
            return
        self.cfg = new_cfg
        try:
            new_cfg.save(self.cfg_path)
        except OSError as exc:
            log.error("写回配置文件失败：%s", exc)
        self.refresh_icon()

    def open_config_file(self) -> None:
        try:
            subprocess.Popen(["notepad.exe", str(self.cfg_path)])
        except OSError as exc:
            log.error("打开配置文件失败：%s", exc)

    def reload_config(self, icon: Any) -> None:
        try:
            new_cfg, warnings = Config.load(self.cfg_path)
        except Exception as exc:
            log.error("重新加载配置失败，保留当前配置：%s", exc)
            _notify(icon, f"配置文件解析失败，已保留当前配置：{exc}")
            return
        self.engine.apply_config(new_cfg)
        self.cfg = new_cfg
        self.refresh_icon()
        suffix = f"（{len(warnings)} 项不合法已回退默认）" if warnings else ""
        _notify(icon, f"配置已重新加载{suffix}")

    # -- 运行 ------------------------------------------------------------

    def run(self) -> int:
        pystray = _import_pystray()
        with self._lock:
            initial = self._kind or self.current_kind()
        icon = pystray.Icon(TRAY_NAME, self._icons[initial], title=APP_TITLE, menu=build_menu(self))
        self.icon = icon
        self.engine.start()
        handle = audio_engine.register_restore(self.engine)
        try:
            icon.run(setup=self._setup)
        finally:
            self.engine.stop()
            handle.unregister()
        return 0


def build_menu(app: TrayApp) -> Any:
    """托盘右键菜单。多选一用子菜单 + 单选勾，开关用勾选，不做「点一下循环切换」。"""
    pystray = _import_pystray()

    def pick(field: str, value: Any) -> Callable[[Any, Any], None]:
        def action(icon: Any, item: Any) -> None:
            app.commit(**{field: value})

        return action

    def single_choice(text: str, field: str, value: Any, is_current: Callable[[], bool]) -> Any:
        return pystray.MenuItem(text, pick(field, value), checked=lambda item: is_current(), radio=True)

    def toggle_enabled(icon: Any, item: Any) -> None:
        app.commit(enabled=not app.cfg.enabled)

    def open_config(icon: Any, item: Any) -> None:
        app.open_config_file()

    def reload(icon: Any, item: Any) -> None:
        app.reload_config(icon)

    def quit_app(icon: Any, item: Any) -> None:
        icon.stop()

    return pystray.Menu(
        pystray.MenuItem("启用（说话时自动压低）", toggle_enabled, checked=lambda item: app.cfg.enabled),
        pystray.MenuItem(
            "模式",
            pystray.Menu(
                single_choice("仅音乐软件", "mode", "music_only", lambda: app.cfg.mode == "music_only"),
                single_choice("全部音频", "mode", "all_audio", lambda: app.cfg.mode == "all_audio"),
            ),
        ),
        pystray.MenuItem(
            "触发方式",
            pystray.Menu(
                single_choice("仅在软件用麦时（推荐）", "trigger_mode", "mic_in_use", lambda: app.cfg.trigger_mode == "mic_in_use"),
                single_choice("始终监听人声", "trigger_mode", "always_vad", lambda: app.cfg.trigger_mode == "always_vad"),
            ),
        ),
        pystray.MenuItem(
            "灵敏度",
            pystray.Menu(
                single_choice("高（0.002）", "rms_threshold", 0.002, lambda: _near(app.cfg.rms_threshold, 0.002)),
                single_choice("中（0.003）", "rms_threshold", 0.003, lambda: _near(app.cfg.rms_threshold, 0.003)),
                single_choice("低（0.006）", "rms_threshold", 0.006, lambda: _near(app.cfg.rms_threshold, 0.006)),
            ),
        ),
        pystray.MenuItem(
            "压低比例",
            pystray.Menu(
                single_choice("压到 15%", "duck_ratio", 0.15, lambda: _near(app.cfg.duck_ratio, 0.15)),
                single_choice("压到 25%", "duck_ratio", 0.25, lambda: _near(app.cfg.duck_ratio, 0.25)),
                single_choice("压到 40%", "duck_ratio", 0.40, lambda: _near(app.cfg.duck_ratio, 0.40)),
            ),
        ),
        pystray.Menu.SEPARATOR,
        pystray.MenuItem("打开配置文件", open_config),
        pystray.MenuItem("重新加载配置", reload),
        pystray.Menu.SEPARATOR,
        pystray.MenuItem("退出", quit_app),
    )


def run_tray(cfg_path: Path) -> int:
    cfg, notices = load_config_for_start(cfg_path)
    log.info("MicDuck 托盘启动，配置文件 %s", cfg_path)
    return TrayApp(cfg_path, cfg, notices).run()


# ---------------------------------------------------------------------------
# 入口
# ---------------------------------------------------------------------------


def parse_args(argv: Optional[list[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="micduck", description="MicDuck：说话时自动平滑压低音乐/音频，静默后恢复原音量。"
    )
    parser.add_argument("--check", action="store_true", help="检测麦克风、打印配置与当前音频会话后退出")
    parser.add_argument("--console", action="store_true", help="在终端打印实时状态，方便调灵敏度")
    parser.add_argument(
        "--config",
        metavar="PATH",
        help="配置文件路径（默认 main.py 同目录的 config.json，也可用环境变量 MIC_DUCK_CONFIG 覆盖）",
    )
    return parser.parse_args(argv)


def main(argv: Optional[list[str]] = None) -> int:
    args = parse_args(argv)
    _redirect_missing_streams()
    _make_streams_tolerant()
    _enable_dpi_awareness()
    setup_logging(console=args.console)
    cfg_path = resolve_config_path(args.config)

    if args.check:
        return run_check(cfg_path)

    if not acquire_single_instance():
        log.info("已有 MicDuck 实例在运行，本次启动退出")
        if args.console:
            print("MicDuck 已在运行，请看系统托盘。", file=sys.stderr)
        else:
            show_message("MicDuck 已在运行，请看系统托盘。")
        return 0

    if args.console:
        return run_console(cfg_path)

    try:
        return run_tray(cfg_path)
    except Exception as exc:
        log.exception("MicDuck 启动失败")
        show_message(f"MicDuck 启动失败\n\n{type(exc).__name__}: {exc}", flags=_MB_ICONERROR)
        return 1


if __name__ == "__main__":
    sys.exit(main())
