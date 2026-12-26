"""main.py 里不碰音频的部分：菜单结构、图标、配置路径、单实例互斥体、启动配置回退。

不启动引擎线程、不打开音频、不建托盘窗口。
"""

from __future__ import annotations

import dataclasses
import json
import signal
import sys
import threading
import types
from pathlib import Path

import pytest

import audio_engine
import main
from audio_engine import Config, State
from test_ducking import VOICE, FakeSD, wait_until


class DummyIcon:
    def __init__(self) -> None:
        self.stopped = False
        self.notes: list[str] = []

    def stop(self) -> None:
        self.stopped = True

    def notify(self, text: str) -> None:
        self.notes.append(text)


class RecordingIcon:
    """只有最小接口的托盘假对象：记录被赋过的图标。"""

    def __init__(self) -> None:
        self._running = False
        self.visible = False
        self.pushes = []

    @property
    def icon(self):
        return self.pushes[-1] if self.pushes else None

    @icon.setter
    def icon(self, value) -> None:
        self.pushes.append(value)


def make_app(tmp_path: Path, cfg: Config | None = None) -> main.TrayApp:
    return main.TrayApp(
        tmp_path / "config.json",
        cfg or Config(),
        ["启动提示"],
        session_enumerator=lambda: [],
        capture_enumerator=lambda: [],
    )


def find_item(menu, text: str):
    for item in menu:
        if item.text == text:
            return item
    raise AssertionError(f"菜单里没有「{text}」：{menu}")


def submenu_texts(menu, title: str) -> list[str]:
    return [item.text for item in find_item(menu, title).submenu]


def test_import_has_no_side_effects():
    # import main / audio_engine 不该加载音频、COM、托盘相关模块，也不该建互斥体
    assert main._mutex_handle is None
    for module in ("sounddevice", "comtypes", "pycaw", "PIL", "pystray"):
        assert module not in sys.modules, module
    assert audio_engine._sounddevice is None
    assert audio_engine._comtypes is None
    assert audio_engine._audio_utilities is None


def test_build_menu_has_every_required_item(tmp_path):
    app = make_app(tmp_path)
    menu = main.build_menu(app)
    assert [item.text for item in menu] == [
        "启用（说话时自动压低）",
        "模式",
        "触发方式",
        "灵敏度",
        "压低比例",
        "- - - -",
        "打开配置文件",
        "重新加载配置",
        "- - - -",
        "退出",
    ]
    assert submenu_texts(menu, "模式") == ["仅音乐软件", "全部音频"]
    assert submenu_texts(menu, "触发方式") == ["仅在软件用麦时（推荐）", "始终监听人声"]
    assert submenu_texts(menu, "灵敏度") == ["高（0.002）", "中（0.003）", "低（0.006）"]
    assert submenu_texts(menu, "压低比例") == ["压到 15%", "压到 25%", "压到 40%"]

    enable = find_item(menu, "启用（说话时自动压低）")
    assert enable.checked is True and enable.radio is False  # 开关用勾选

    # 多选一用子菜单 + 单选勾；默认配置下勾的是 仅音乐软件 / 仅在软件用麦时（推荐） / 中 / 25%
    for title in ("模式", "触发方式", "灵敏度", "压低比例"):
        items = list(find_item(menu, title).submenu)
        assert all(item.radio is True for item in items)
        checked = [item.text for item in items if item.checked]
        assert checked == {
            "模式": ["仅音乐软件"],
            "触发方式": ["仅在软件用麦时（推荐）"],
            "灵敏度": ["中（0.003）"],
            "压低比例": ["压到 25%"],
        }[title]


def test_menu_actions_apply_to_engine_and_write_back_config(tmp_path):
    app = make_app(tmp_path)
    menu = main.build_menu(app)
    icon = DummyIcon()

    find_item(find_item(menu, "压低比例").submenu, "压到 15%")(icon)
    assert app.cfg.duck_ratio == 0.15 and app.engine.cfg.duck_ratio == 0.15
    expected = dataclasses.asdict(Config())
    expected["duck_ratio"] = 0.15
    assert json.loads(app.cfg_path.read_text(encoding="utf-8")) == expected  # 其他键原样保留

    find_item(find_item(menu, "灵敏度").submenu, "高（0.002）")(icon)
    find_item(find_item(menu, "模式").submenu, "全部音频")(icon)
    find_item(find_item(menu, "触发方式").submenu, "始终监听人声")(icon)
    assert (app.cfg.rms_threshold, app.cfg.mode, app.cfg.trigger_mode, app.cfg.duck_ratio) == (
        0.002,
        "all_audio",
        "always_vad",
        0.15,
    )
    assert (app.engine.cfg.rms_threshold, app.engine.cfg.mode, app.engine.cfg.trigger_mode) == (
        0.002,
        "all_audio",
        "always_vad",
    )
    assert find_item(find_item(menu, "触发方式").submenu, "始终监听人声").checked is True
    assert find_item(find_item(menu, "触发方式").submenu, "仅在软件用麦时（推荐）").checked is False
    assert find_item(find_item(menu, "灵敏度").submenu, "高（0.002）").checked is True
    assert find_item(find_item(menu, "灵敏度").submenu, "中（0.003）").checked is False
    assert find_item(find_item(menu, "模式").submenu, "仅音乐软件").checked is False

    find_item(menu, "启用（说话时自动压低）")(icon)  # 取消勾选 = 暂停
    assert app.cfg.enabled is False and app.engine.enabled is False
    assert find_item(menu, "启用（说话时自动压低）").checked is False
    find_item(menu, "启用（说话时自动压低）")(icon)
    assert app.engine.enabled is True

    # 不做「点一下循环切换」：同一项连点两次，值不变
    for _ in range(2):
        find_item(find_item(menu, "压低比例").submenu, "压到 40%")(icon)
    assert app.cfg.duck_ratio == 0.40

    # 重新加载：文件坏了 -> 保留当前配置 + 气泡提示
    app.cfg_path.write_text("{ 坏掉的 json", encoding="utf-8")
    find_item(menu, "重新加载配置")(icon)
    assert app.cfg.rms_threshold == 0.002 and app.engine.cfg.rms_threshold == 0.002
    assert "解析失败" in icon.notes[-1]

    # 文件修好 -> 重新加载生效
    Config(mode="music_only", duck_ratio=0.4).save(app.cfg_path)
    find_item(menu, "重新加载配置")(icon)
    assert (app.cfg.mode, app.cfg.duck_ratio) == ("music_only", 0.4)
    assert app.engine.cfg == app.cfg
    assert icon.notes[-1].startswith("配置已重新加载")

    find_item(menu, "退出")(icon)
    assert icon.stopped is True


def test_open_config_file_uses_notepad(tmp_path, monkeypatch):
    app = make_app(tmp_path)
    calls = []
    monkeypatch.setattr(main.subprocess, "Popen", lambda args: calls.append(args))
    find_item(main.build_menu(app), "打开配置文件")(DummyIcon())
    assert calls == [["notepad.exe", str(app.cfg_path)]]


@pytest.mark.parametrize(
    "kind, color",
    [("listening", (63, 185, 80)), ("ducking", (240, 136, 62)), ("paused", (139, 148, 158))],
)
def test_render_icon_is_a_centered_dot_with_dark_outline(kind, color):
    image = main.render_icon(kind)
    assert image.size == (256, 256) and image.mode == "RGBA"
    assert image.getpixel((128, 128)) == color + (255,)
    for corner in ((0, 0), (255, 0), (0, 255), (255, 255)):
        assert image.getpixel(corner)[3] == 0
    # 圆点直径 208（半径 104），描边在 24..26 这一圈
    outline = image.getpixel((128, 25))
    assert outline[3] == 255
    assert sum(abs(a - b) for a, b in zip(outline[:3], main.ICON_OUTLINE[:3])) < 30
    assert image.getpixel((128, 30)) == color + (255,)
    assert image.getpixel((128, 22))[3] == 0

    with pytest.raises(ValueError):
        main.render_icon("unknown")


def test_icon_kind_follows_engine_state(tmp_path):
    app = make_app(tmp_path, cfg=Config(trigger_mode="always_vad"))
    engine = app.engine
    assert app.current_kind() == "listening"

    for _ in range(2):  # 连续两帧人声 -> DUCKING
        engine.push_features(*VOICE)
        engine.step()
    assert engine.state is State.DUCKING and app.current_kind() == "ducking"
    engine.set_enabled(False)
    assert app.current_kind() == "paused"
    engine.set_enabled(True)
    assert app.current_kind() == "listening"

    engine._set_capture_error("麦克风打不开")  # 模拟采集线程报告麦克风不可用
    assert app.current_kind() == "paused"
    assert set(app._icons) == {"listening", "ducking", "paused"}
    engine._set_capture_error(None)
    assert app.current_kind() == "listening"
    engine.stop()


def test_refresh_icon_only_touches_the_tray_when_its_window_is_ready(tmp_path):
    app = make_app(tmp_path)
    icon = RecordingIcon()
    app.icon = icon

    app.refresh_icon()  # 窗口没就绪：跳过
    assert icon.pushes == []

    icon._running = True
    icon.visible = True
    app.refresh_icon()
    app.refresh_icon()  # 类别没变：不重复设置
    assert len(icon.pushes) == 1 and icon.pushes[0] is app._icons["listening"]

    app.engine._set_capture_error("x")
    assert len(icon.pushes) == 2 and icon.pushes[1] is app._icons["paused"]
    app.engine.stop()


def test_resolve_config_path_precedence(tmp_path, monkeypatch):
    monkeypatch.delenv(main.ENV_CONFIG, raising=False)
    local_cfg = tmp_path / "config.local.json"
    monkeypatch.setattr(main, "LOCAL_CONFIG_PATH", local_cfg)
    assert main.DEFAULT_CONFIG_PATH == main.BASE_DIR / "config.json"
    assert main.BASE_DIR == Path(__file__).resolve().parents[1]
    assert main.resolve_config_path(None) == main.DEFAULT_CONFIG_PATH

    local_cfg.write_text("{}", encoding="utf-8")
    assert main.resolve_config_path(None) == local_cfg

    monkeypatch.setenv(main.ENV_CONFIG, r"C:\tmp\mic-duck-env.json")
    assert main.resolve_config_path(None) == Path(r"C:\tmp\mic-duck-env.json").absolute()

    assert main.resolve_config_path(r"D:\cfg\override.json") == Path(r"D:\cfg\override.json").absolute()


def test_single_instance_mutex():
    assert main._mutex_handle is None
    assert main.acquire_single_instance() is True
    assert main.acquire_single_instance() is False  # 同名互斥体已存在 = 已有实例在跑
    assert main._mutex_handle


def test_load_config_for_start_never_blocks_startup(tmp_path):
    missing = tmp_path / "missing.json"
    cfg, notices = main.load_config_for_start(missing)
    assert cfg == Config() and len(notices) == 1 and "找不到配置文件" in notices[0]

    broken = tmp_path / "broken.json"
    broken.write_text("{ oops", encoding="utf-8")
    cfg, notices = main.load_config_for_start(broken)
    assert cfg == Config() and len(notices) == 1 and "解析失败" in notices[0]

    good = tmp_path / "good.json"
    Config(mode="all_audio").save(good)
    cfg, notices = main.load_config_for_start(good)
    assert cfg == Config(mode="all_audio") and notices == []


# ---------------------------------------------------------------------------
# 托盘 / 控制台的接线：用假 Icon 和假麦克风走一遍 启动 -> 使用 -> 退出
# ---------------------------------------------------------------------------


class FakePystrayIcon:
    """pystray.Icon 的替身：run() 里先跑 setup，再模拟用户点「退出」。"""

    instances: list["FakePystrayIcon"] = []

    def __init__(self, name, icon, title, menu) -> None:
        self.name, self.icon, self.title, self.menu = name, icon, title, menu
        self.visible = False
        self._running = False
        self.stopped = False
        self.setup_ran = False
        self.notes: list[str] = []
        self.icon_history: list = []
        FakePystrayIcon.instances.append(self)

    def run(self, setup=None) -> None:
        self._running = True
        try:
            setup(self)
            self.setup_ran = True
            find_item(self.menu, "退出")(self)  # 用户点「退出」
        finally:
            self._running = False

    def stop(self) -> None:
        self.stopped = True

    def notify(self, text: str) -> None:
        self.notes.append(text)


def _no_micduck_threads() -> bool:
    return not [t for t in threading.enumerate() if t.name.startswith("micduck-")]


def test_tray_run_starts_engine_updates_icon_and_cleans_up(tmp_path, monkeypatch):
    pystray = main._import_pystray()
    monkeypatch.setattr(pystray, "Icon", FakePystrayIcon)
    monkeypatch.setattr(audio_engine, "_sounddevice", FakeSD())
    FakePystrayIcon.instances.clear()
    signals_before = {sig: signal.getsignal(sig) for sig in (signal.SIGINT, signal.SIGTERM)}

    app = main.TrayApp(
        tmp_path / "config.json",
        Config(),
        ["配置提示A"],
        session_enumerator=lambda: [],
        capture_enumerator=lambda: [],
    )
    assert app.run() == 0

    (icon,) = FakePystrayIcon.instances
    assert icon.name == "micduck" and icon.title == main.APP_TITLE
    assert icon.setup_ran and icon.visible
    assert icon.icon is app._icons["listening"]  # setup 就绪后补推一次当前类别
    assert icon.notes == ["配置提示A"]
    assert icon.stopped is True
    assert app._kind == "listening"

    assert not app.engine._control_thread.is_alive()
    assert not app.engine._capture_thread.is_alive()
    wait_until(_no_micduck_threads, 3.0, "托盘退出后不该残留引擎线程")
    assert app.engine.capture_error is None  # 假麦克风正常打开过
    assert {sig: signal.getsignal(sig) for sig in signals_before} == signals_before  # 信号处理器已还原


def test_tray_run_stops_engine_even_when_the_icon_loop_crashes(tmp_path, monkeypatch):
    pystray = main._import_pystray()

    class CrashingIcon(FakePystrayIcon):
        def run(self, setup=None) -> None:
            setup(self)
            raise RuntimeError("托盘消息循环炸了")

    monkeypatch.setattr(pystray, "Icon", CrashingIcon)
    monkeypatch.setattr(audio_engine, "_sounddevice", FakeSD())
    signals_before = {sig: signal.getsignal(sig) for sig in (signal.SIGINT, signal.SIGTERM)}

    app = main.TrayApp(
        tmp_path / "config.json",
        Config(),
        session_enumerator=lambda: [],
        capture_enumerator=lambda: [],
    )
    with pytest.raises(RuntimeError, match="托盘消息循环炸了"):
        app.run()
    assert not app.engine._control_thread.is_alive()
    assert {sig: signal.getsignal(sig) for sig in signals_before} == signals_before


def test_run_console_prints_status_and_exits_cleanly_on_ctrl_c(tmp_path, monkeypatch, capsys):
    engines = []

    class FakeEngine:
        FEATURE_STALE_S = 0.25

        def __init__(self, cfg, **kwargs) -> None:
            self.cfg = cfg
            self.kwargs = kwargs
            self.started = self.stopped = False
            self.state, self.factor, self.voice = State.IDLE, 1.0, False
            self.last_features = (0.0123, 0.4567, 0.01)
            self.capture_error = None
            self.active_capturers = ()
            self.controller = types.SimpleNamespace(cached={1: 0.6})
            engines.append(self)

        def start(self) -> None:
            self.started = True

        def stop(self) -> None:
            self.stopped = True

    monkeypatch.setattr(main, "DuckEngine", FakeEngine)

    sleeps = []

    def sleep_then_interrupt(_seconds: float) -> None:
        sleeps.append(_seconds)
        if len(sleeps) >= 2:  # 打印过一行状态后用户按 Ctrl+C
            raise KeyboardInterrupt

    monkeypatch.setattr(main.time, "sleep", sleep_then_interrupt)
    signals_before = {sig: signal.getsignal(sig) for sig in (signal.SIGINT, signal.SIGTERM)}

    Config(trigger_mode="always_vad").save(tmp_path / "config.json")
    assert main.run_console(tmp_path / "config.json") == 0

    (engine,) = engines
    assert engine.kwargs["mic"] is True and callable(engine.kwargs["on_event"])
    assert engine.started and engine.stopped
    err = capsys.readouterr().err
    assert "MicDuck 控制台模式" in err
    assert err.count("rms=0.0123 频段=0.46 判定=否 状态=IDLE(监听) factor=1.000 受控会话=1") == 1
    assert "收到 Ctrl+C" in err
    assert {sig: signal.getsignal(sig) for sig in signals_before} == signals_before


def test_format_status_line_in_mic_in_use_mode():
    engine = types.SimpleNamespace(
        cfg=Config(trigger_mode="mic_in_use"),
        state=State.IDLE,
        factor=1.0,
        active_capturers=(),
        controller=types.SimpleNamespace(cached={}),
    )
    idle_line = main._format_status_line(engine)
    assert "触发=软件用麦 占麦=无" in idle_line
    assert "状态=IDLE(监听)" in idle_line

    engine.active_capturers = ("antigravity.exe",)
    engine.state = State.HOLD
    engine.factor = 0.25
    engine.controller.cached = {1: 0.7}
    active_line = main._format_status_line(engine)
    assert "触发=软件用麦 占麦=antigravity.exe" in active_line
    assert "状态=HOLD(保持压低)" in active_line
    assert "factor=0.250 受控会话=1" in active_line
