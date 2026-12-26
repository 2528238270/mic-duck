"""MicDuck 压低链路的回归用例。

只用假会话和合成信号：不打开麦克风、不打开任何音频流、不枚举真实音频会话。
sounddevice / comtypes / pycaw 三个惰性加载点全部换成假对象。
"""

from __future__ import annotations

import dataclasses
import json
import logging
import math
import os
import signal
import threading
import time
import types
from pathlib import Path

import numpy as np
import pytest

import audio_engine as ae
from audio_engine import (
    Config,
    DuckEngine,
    DuckingStateMachine,
    State,
    VoiceActivityDetector,
    frame_features,
    is_voice,
)

PROJECT_ROOT = Path(__file__).resolve().parents[1]
RATE = 16000
FRAME = 480  # 30ms
# 远高于两个阈值的「人声」特征 / 安静
VOICE = (0.05, 0.90)
SILENCE = (0.0, 0.0)


def sine(freq: float, rms: float, n: int = FRAME, rate: int = RATE) -> np.ndarray:
    t = np.arange(n) / rate
    return (np.sin(2 * math.pi * freq * t) * rms / math.sqrt(0.5)).astype(np.float32)


class FakeClock:
    """按整数微秒累加的假时钟，避免浮点累加误差把 1000ms 的刷新点推后一拍。"""

    def __init__(self, start: float = 1000.0) -> None:
        self._start = start
        self._micros = 0

    def __call__(self) -> float:
        return self._start + self._micros / 1e6

    def advance(self, seconds: float) -> None:
        self._micros += round(seconds * 1e6)


class FakeSession:
    """满足 audio_engine.Session 协议的假会话。"""

    def __init__(self, name: str, pid: int, volume: float, active: bool = True, key=None) -> None:
        self.key = key if key is not None else (pid, f"{name.lower()}-{pid}")
        self.name = name.lower()
        self.pid = pid
        self.active = active
        self.volume = volume
        self.set_calls: list[float] = []
        self.fail_sets: set[int] = set()  # 第几次（从 1 起）set_volume 抛异常
        self.fail_get = False

    def get_volume(self) -> float:
        if self.fail_get:
            raise RuntimeError("会话已消失")
        return self.volume

    def set_volume(self, value: float) -> None:
        self.set_calls.append(value)
        if len(self.set_calls) in self.fail_sets:
            raise RuntimeError("会话已消失")
        self.volume = value


class FakeEnumerator:
    def __init__(self, *sessions: FakeSession) -> None:
        self.sessions = list(sessions)

    def __call__(self) -> list:
        return list(self.sessions)


class RawPycawSession:
    """模仿 pycaw AudioSession 的对象，用来测 PycawSession 适配器和线程纪律。"""

    def __init__(self, name: str, pid: int, volume: float, instance_id="inst-1") -> None:
        self._instance_id = instance_id
        self.ProcessId = pid
        self.Process = None if pid == 0 else types.SimpleNamespace(name=lambda: name)
        self.State = 1
        self.volume = volume
        self.threads: list[tuple[str, str]] = []
        self.SimpleAudioVolume = types.SimpleNamespace(
            GetMasterVolume=self._get,
            SetMasterVolume=self._set,
            GetMute=lambda: False,
        )

    @property
    def InstanceIdentifier(self):
        if self._instance_id is None:
            raise OSError("GetSessionInstanceIdentifier failed")
        return self._instance_id

    def _get(self) -> float:
        self.threads.append(("get", threading.current_thread().name))
        return self.volume

    def _set(self, value: float, _context) -> None:
        self.threads.append(("set", threading.current_thread().name))
        self.volume = value


class FakeComtypes:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []

    def CoInitialize(self) -> None:
        self.calls.append(("init", threading.current_thread().name))

    def CoUninitialize(self) -> None:
        self.calls.append(("uninit", threading.current_thread().name))


class FakeStream:
    def __init__(self, sd: "FakeSD", callback) -> None:
        self._sd = sd
        self.callback = callback
        self.started = False
        self.closed = False

    def start(self) -> None:
        self.started = True

    def stop(self) -> None:
        self.started = False

    def close(self) -> None:
        self.closed = True

    def emit(self, frame: np.ndarray) -> None:
        """像 PortAudio 回调线程那样把一帧送进回调。"""
        self.callback(frame.reshape(-1, 1), len(frame), None, None)


class FakeSD:
    """sounddevice 的假替身：index 19 是 WASAPI 默认输入，index 1 是 MME 的系统默认输入。"""

    class WasapiSettings:
        def __init__(self, exclusive=False, auto_convert=False, explicit_sample_format=False) -> None:
            self.auto_convert = auto_convert

    def __init__(self, fail_times: int = 0, system_default_index: int = 19) -> None:
        self.fail_times = fail_times
        self.system_default_index = system_default_index
        self.opened = 0
        self.streams: list[FakeStream] = []
        self.last_kwargs: dict = {}
        self.InputStream = self._open

    def query_hostapis(self, index=None):
        mme = {"name": "MME", "default_input_device": 1, "default_output_device": 4}
        wasapi = {"name": "Windows WASAPI", "default_input_device": 19, "default_output_device": 13}
        if index is None:
            return (mme, wasapi)
        return (mme, wasapi)[index]

    def query_devices(self, device=None, kind=None):
        index = self.system_default_index if device is None else int(device)
        return {
            "name": "Fake Mic WASAPI" if index == 19 else f"Fake Mic {index}",
            "index": index,
            "hostapi": 1 if index == 19 else 0,
            "max_input_channels": 2,
            "default_samplerate": 48000.0,
        }

    def _open(self, **kwargs) -> FakeStream:
        self.last_kwargs = kwargs
        self.opened += 1
        if self.opened <= self.fail_times:
            raise RuntimeError("device busy")
        stream = FakeStream(self, kwargs["callback"])
        self.streams.append(stream)
        return stream


def wait_until(condition, timeout: float, message: str) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if condition():
            return
        time.sleep(0.01)
    raise AssertionError(f"等待超时（{timeout}s）：{message}")


def make_engine(sessions=(), cfg: Config | None = None, clock: FakeClock | None = None, **kwargs):
    clock = clock or FakeClock()
    enumerator = FakeEnumerator(*sessions)
    effective_cfg = cfg if cfg is not None else Config(trigger_mode="always_vad")
    capture_enumerator = kwargs.pop("capture_enumerator", lambda: [])
    engine = DuckEngine(
        effective_cfg,
        session_enumerator=enumerator,
        capture_enumerator=capture_enumerator,
        mic=False,
        clock=clock,
        **kwargs,
    )
    return engine, enumerator, clock


def tick(engine: DuckEngine, clock: FakeClock, features=VOICE, dt: float = 0.010):
    """推进 dt、送一帧特征、做一次控制迭代。"""
    clock.advance(dt)
    engine.push_features(*features)
    return engine.step()


def duck_to_hold(engine: DuckEngine, clock: FakeClock) -> None:
    tick(engine, clock)  # VAD 第 1 帧还不触发
    for _ in range(12):
        state, _ = tick(engine, clock)
    assert state is State.HOLD


# ---------------------------------------------------------------------------
# 1. 特征与判据
# ---------------------------------------------------------------------------


def test_frame_features_separates_voice_band_from_low_frequency_noise():
    voice = sine(1000, 0.05)
    rms, band = frame_features(voice)
    assert rms == pytest.approx(0.05, abs=1e-4)
    assert band > 0.9
    assert is_voice(rms, band, Config()) is True

    hum = sine(80, 0.05)
    rms_low, band_low = frame_features(hum)
    assert rms_low == pytest.approx(0.05, abs=3e-3)
    assert band_low < 0.1
    assert is_voice(rms_low, band_low, Config()) is False

    assert frame_features(np.zeros(FRAME)) == (0.0, 0.0)
    assert is_voice(0.0, 0.0, Config()) is False
    assert frame_features(np.zeros(FRAME) + np.nan) == (0.0, 0.0)

    # 双条件：音量够但频段不对 / 频段对但音量不够
    assert is_voice(0.05, 0.20, Config()) is False
    assert is_voice(0.002, 0.90, Config()) is False

    # 直流偏置不影响
    biased_rms, biased_band = frame_features(voice + 0.3)
    assert biased_rms == pytest.approx(0.05, abs=1e-4)
    assert biased_band > 0.9


# ---------------------------------------------------------------------------
# 2. VAD
# ---------------------------------------------------------------------------


def test_vad_needs_two_consecutive_voice_frames():
    vad = VoiceActivityDetector(min_frames=2)
    assert vad.push(True) is False  # 单帧不触发
    assert vad.push(True) is True
    assert vad.push(True) is True
    assert vad.push(False) is False  # 中间断一帧
    assert vad.push(True) is False
    assert vad.push(True) is True
    vad.reset()
    assert vad.push(True) is False

    # 单帧瞬态敲击：人声/安静交替永远触发不了
    vad.reset()
    for _ in range(10):
        assert vad.push(True) is False
        assert vad.push(False) is False


def test_engine_single_frame_transient_does_not_duck():
    music = FakeSession("QQMusic.exe", 1, 0.6)
    engine, _, clock = make_engine([music])
    tick(engine, clock, SILENCE)
    assert tick(engine, clock, VOICE)[0] is State.IDLE  # 只有一帧人声：不触发
    assert music.set_calls == []
    assert tick(engine, clock, SILENCE)[0] is State.IDLE  # 断一帧就复位
    assert tick(engine, clock, VOICE)[0] is State.IDLE
    assert music.set_calls == []
    state, _ = tick(engine, clock, VOICE)  # 连续第二帧才触发
    assert state is State.DUCKING
    assert music.set_calls, "连续两帧人声后应该开始压低"


# ---------------------------------------------------------------------------
# 3. 压低 -> 保持 -> 恢复到原音量
# ---------------------------------------------------------------------------


def test_duck_hold_release_restores_exact_original_volume():
    music = FakeSession("QQMusic.exe", 1, 0.6)
    engine, _, clock = make_engine([music])

    state, _ = tick(engine, clock)
    assert state is State.IDLE and music.set_calls == []

    # 第 2 拍进入 DUCKING，记为 k=0（这一拍就按 dt=10ms 下降一次）
    duck_volumes = []
    for k in range(12):
        state, factor = tick(engine, clock)
        assert state is (State.DUCKING if k < 11 else State.HOLD)
        duck_volumes.append(music.volume)
    assert duck_volumes[0] == pytest.approx(0.6 * (1 - 0.75 * 10 / 120), abs=1e-9)
    assert duck_volumes[5] == pytest.approx(0.375, abs=1e-6)  # t=60ms
    assert duck_volumes[11] == pytest.approx(0.15, abs=1e-9)  # t=120ms -> HOLD
    assert factor == 0.25
    assert dict(engine.controller.cached) == {music.key: 0.6}
    # 平滑不是跳变：严格单调递减
    assert all(b < a for a, b in zip(duck_volumes, duck_volumes[1:]))
    assert len(set(duck_volumes)) >= 5

    # 静默：149 拍（1490ms）内仍是 HOLD、音量不动
    for _ in range(149):
        state, _ = tick(engine, clock, SILENCE)
        assert state is State.HOLD
        assert music.volume == pytest.approx(0.15, abs=1e-9)
    # 短时平滑会让静默多认 1~2 拍（20~30ms），150 拍前后进入恢复即可
    for _ in range(4):
        state, _ = tick(engine, clock, SILENCE)
        if state is State.RELEASING:
            break
    assert state is State.RELEASING
    assert music.volume == pytest.approx(0.15, abs=1e-9)

    release_volumes = []
    for _ in range(30):  # 再过 300ms
        state, factor = tick(engine, clock, SILENCE)
        release_volumes.append(music.volume)
    assert state is State.RELEASING
    assert music.volume == pytest.approx(0.375, abs=1e-6)
    assert factor == pytest.approx(0.625, abs=1e-9)

    for _ in range(30):  # 累计 600ms 回 IDLE
        state, factor = tick(engine, clock, SILENCE)
        release_volumes.append(music.volume)
    assert state is State.IDLE
    assert factor == 1.0
    assert music.volume == 0.6  # 精确回到原值，不是 0.6*1.0 之类的近似
    assert music.set_calls[-1] == 0.6
    assert dict(engine.controller.cached) == {}

    assert all(b > a for a, b in zip(release_volumes, release_volumes[1:]))
    assert len(set(release_volumes)) >= 5

    # IDLE 之后不再写音量
    calls = len(music.set_calls)
    for _ in range(20):
        assert tick(engine, clock, SILENCE)[0] is State.IDLE
    assert len(music.set_calls) == calls


# ---------------------------------------------------------------------------
# 4. 恢复中途来人声
# ---------------------------------------------------------------------------


def test_voice_during_release_goes_back_to_ducking_without_touching_full_volume():
    music = FakeSession("QQMusic.exe", 1, 0.6)
    engine, _, clock = make_engine([music])
    duck_to_hold(engine, clock)
    for _ in range(155):
        state, _ = tick(engine, clock, SILENCE)
        if state is State.RELEASING:
            break
    assert state is State.RELEASING
    for _ in range(15):
        state, _ = tick(engine, clock, SILENCE)
    assert state is State.RELEASING
    assert music.volume == pytest.approx(0.6 * (0.25 + 0.75 * 15 / 60), abs=1e-9)

    tick(engine, clock, VOICE)  # VAD 第 1 帧：还在恢复
    state, _ = tick(engine, clock, VOICE)
    assert state is State.DUCKING
    assert music.volume < 0.6 * (0.25 + 0.75 * 15 / 60)
    assert max(music.set_calls) < 0.6, "恢复中途来人声，音量不该先弹回原值"
    assert dict(engine.controller.cached) == {music.key: 0.6}

    for _ in range(5):
        state, _ = tick(engine, clock, VOICE)
    assert state is State.HOLD
    assert music.volume == pytest.approx(0.15, abs=1e-9)


# ---------------------------------------------------------------------------
# 5. 暂停 / 切换模式 / stop()
# ---------------------------------------------------------------------------


def test_pause_mode_switch_and_stop_restore_exact_originals():
    qq = FakeSession("QQMusic.exe", 1, 0.6)
    spotify = FakeSession("Spotify.exe", 2, 0.33)
    chrome = FakeSession("Chrome.exe", 3, 1.0)
    game = FakeSession("Game.exe", 4, 0.8)
    excluded = FakeSession("python.exe", 5, 0.5)
    engine, _, clock = make_engine([qq, spotify, chrome, game, excluded])
    originals = (qq.volume, spotify.volume, chrome.volume, game.volume)

    def assert_restored() -> None:
        assert (qq.volume, spotify.volume, chrome.volume, game.volume) == originals
        assert dict(engine.controller.cached) == {}
        assert engine.state is State.IDLE
        assert excluded.set_calls == []

    # 暂停
    duck_to_hold(engine, clock)
    assert (qq.volume, spotify.volume, chrome.volume) == pytest.approx((0.15, 0.0825, 0.25))
    assert game.set_calls == []  # music_only 模式不碰 Game.exe
    engine.set_enabled(False)
    assert_restored()
    assert engine.enabled is False
    calls = len(qq.set_calls)
    for _ in range(30):  # 暂停期间喂人声也不会压
        assert tick(engine, clock)[0] is State.IDLE
    assert len(qq.set_calls) == calls

    # 切换模式
    engine.set_enabled(True)
    duck_to_hold(engine, clock)
    engine.apply_config(dataclasses.replace(engine.cfg, mode="all_audio"))
    assert_restored()
    assert engine.cfg.mode == "all_audio"
    duck_to_hold(engine, clock)  # all_audio：Game.exe 现在也受控
    assert game.volume == pytest.approx(0.2, abs=1e-9)

    # stop()，可重复
    engine.stop()
    assert_restored()
    engine.stop()
    assert_restored()


# ---------------------------------------------------------------------------
# 6. 控制循环异常
# ---------------------------------------------------------------------------


def test_session_write_failure_is_contained_and_restores_the_others():
    qq = FakeSession("QQMusic.exe", 1, 0.6)
    spotify = FakeSession("Spotify.exe", 2, 0.4)
    qq.fail_sets = {3}  # 第 3 次写音量时会话消失
    engine, enumerator, clock = make_engine([qq, spotify])

    state = None
    for _ in range(6):
        state, factor = tick(engine, clock)  # step() 不向外抛
        if len(qq.set_calls) == 3:
            break
    assert len(qq.set_calls) == 3
    assert state is State.IDLE and factor == 1.0
    assert spotify.volume == 0.4 and spotify.set_calls[-1] == 0.4
    assert dict(engine.controller.cached) == {}
    assert qq.key not in engine.controller._sessions

    # 出过错的会话已从枚举里消失，其余会话之后照常压低 / 恢复
    enumerator.sessions.remove(qq)
    duck_to_hold(engine, clock)
    assert spotify.volume == pytest.approx(0.1, abs=1e-9)
    engine.stop()
    assert spotify.volume == 0.4


def test_enumerator_failure_restores_everything_and_loop_continues():
    qq = FakeSession("QQMusic.exe", 1, 0.6)
    engine, enumerator, clock = make_engine([qq])
    duck_to_hold(engine, clock)
    assert dict(engine.controller.cached) == {qq.key: 0.6}
    clock.advance(1.0)  # 到下一次 1 秒刷新

    original = enumerator.sessions
    enumerator.sessions = None  # 让枚举炸掉（list(None) 抛 TypeError）
    clock.advance(0.010)
    engine.push_features(*VOICE)
    state, factor = engine.step()
    assert state is State.IDLE and factor == 1.0
    assert qq.volume == 0.6
    assert dict(engine.controller.cached) == {}

    enumerator.sessions = original
    duck_to_hold(engine, clock)  # 循环还在继续
    assert qq.volume == pytest.approx(0.15, abs=1e-9)


# ---------------------------------------------------------------------------
# 7. 进程过滤
# ---------------------------------------------------------------------------


def test_process_filter_music_only_vs_all_audio():
    spotify = FakeSession("Spotify.exe", 1, 0.5)
    chrome = FakeSession("CHROME.EXE", 2, 0.6)
    python = FakeSession("python.exe", 3, 0.7)
    teams = FakeSession("Teams.exe", 4, 0.8)
    game = FakeSession("Game.exe", 5, 0.9, active=True)
    paused = FakeSession("Paused.exe", 6, 0.4, active=False)
    sessions = [spotify, chrome, python, teams, game, paused]
    untouched = (python, teams, paused)

    music_only, _, clock = make_engine(sessions, Config(mode="music_only", trigger_mode="always_vad"))
    assert {s.name for s in sessions if music_only.controller.should_control(s.name, s.active)} == {
        "spotify.exe",
        "chrome.exe",
    }
    duck_to_hold(music_only, clock)
    assert {s.name for s in sessions if s.set_calls} == {"spotify.exe", "chrome.exe"}
    assert spotify.volume == pytest.approx(0.125, abs=1e-9)
    assert chrome.volume == pytest.approx(0.15, abs=1e-9)
    assert all(s.set_calls == [] for s in untouched)

    all_audio, _, clock2 = make_engine(sessions, Config(mode="all_audio", trigger_mode="always_vad"))
    assert {s.name for s in sessions if all_audio.controller.should_control(s.name, s.active)} == {
        "spotify.exe",
        "chrome.exe",
        "game.exe",
    }
    duck_to_hold(all_audio, clock2)
    assert {s.name for s in sessions if s.set_calls} == {"spotify.exe", "chrome.exe", "game.exe"}
    assert game.volume == pytest.approx(0.225, abs=1e-9)
    assert all(s.set_calls == [] for s in untouched)


# ---------------------------------------------------------------------------
# 8/9. 压低期间会话增减
# ---------------------------------------------------------------------------


def test_new_matching_session_appearing_mid_duck_is_scaled_from_its_own_volume():
    qq = FakeSession("QQMusic.exe", 1, 0.6)
    engine, enumerator, clock = make_engine([qq])
    duck_to_hold(engine, clock)

    newcomer = FakeSession("Chrome.exe", 2, 0.9)
    enumerator.sessions.append(newcomer)
    for _ in range(101):  # 下一次 1 秒刷新后它才会进会话表
        assert tick(engine, clock)[0] is State.HOLD
    assert newcomer.volume == pytest.approx(0.9 * 0.25, abs=1e-9)
    assert dict(engine.controller.cached) == {qq.key: 0.6, newcomer.key: 0.9}

    state = None
    for _ in range(215):
        state, _ = tick(engine, clock, SILENCE)
        if state is State.IDLE:
            break
    assert state is State.IDLE
    assert newcomer.volume == 0.9
    assert qq.volume == 0.6
    assert dict(engine.controller.cached) == {}


def test_vanishing_session_does_not_block_restore_of_others():
    qq = FakeSession("QQMusic.exe", 1, 0.6)
    spotify = FakeSession("Spotify.exe", 2, 0.4)
    engine, enumerator, clock = make_engine([qq, spotify])
    duck_to_hold(engine, clock)

    # qq 的流在压低期间被应用关掉：枚举里没了，之后任何写都失败
    enumerator.sessions.remove(qq)
    qq.fail_sets = set(range(13, 10_000))
    state = None
    for _ in range(230):
        state, _ = tick(engine, clock, SILENCE)
        if state is State.IDLE:
            break
    assert state is State.IDLE
    assert spotify.volume == 0.4
    assert dict(engine.controller.cached) == {}
    assert spotify.set_calls[-1] == 0.4


def test_restore_all_keeps_going_when_one_session_fails():
    qq = FakeSession("QQMusic.exe", 1, 0.6)
    spotify = FakeSession("Spotify.exe", 2, 0.4)
    controller = ae.VolumeController(Config(), FakeEnumerator(qq, spotify))
    controller.refresh()
    controller.apply(0.25)
    assert dict(controller.cached) == {qq.key: 0.6, spotify.key: 0.4}

    qq.fail_sets = {len(qq.set_calls) + 1}
    assert controller.restore_all() == 1
    assert spotify.volume == 0.4
    assert dict(controller.cached) == {}
    assert controller.restore_all() == 0  # 幂等
    assert spotify.volume == 0.4


def test_cached_session_missing_from_enumeration_is_kept_until_restored():
    qq = FakeSession("QQMusic.exe", 1, 0.6)
    enumerator = FakeEnumerator(qq)
    controller = ae.VolumeController(Config(), enumerator)
    controller.refresh()
    controller.apply(0.5)
    assert qq.volume == pytest.approx(0.3)

    enumerator.sessions.clear()  # 这一轮枚举没看到它（比如刷新时它短暂不在列表里）
    controller.refresh()
    assert qq.key in controller.cached
    controller.apply(0.25)
    assert qq.volume == pytest.approx(0.15)

    assert controller.restore_all() == 1
    assert qq.volume == 0.6
    assert controller.cached == {}


def test_inactive_session_is_not_touched_until_it_makes_sound():
    player = FakeSession("QQMusic.exe", 1, 0.7, active=False)
    engine, _, clock = make_engine([player])
    duck_to_hold(engine, clock)
    assert player.set_calls == [] and dict(engine.controller.cached) == {}

    player.active = True
    clock.advance(1.0)
    for _ in range(3):
        state, _ = tick(engine, clock)
    assert state is State.HOLD
    assert player.volume == pytest.approx(0.7 * 0.25, abs=1e-9)

    player.active = False  # 已缓存的会话即使静下来也继续按 factor 缩放，直到恢复
    engine.stop()
    assert player.volume == 0.7


# ---------------------------------------------------------------------------
# 10. 特征过期
# ---------------------------------------------------------------------------


def test_stale_features_are_treated_as_silence_and_release():
    qq = FakeSession("QQMusic.exe", 1, 0.6)
    engine, _, clock = make_engine([qq])
    duck_to_hold(engine, clock)

    for _ in range(20):  # 200ms 内上一帧特征还算新鲜 -> 仍 HOLD
        clock.advance(0.010)
        assert engine.step()[0] is State.HOLD

    releasing_at = None
    for i in range(400):  # 麦克风不再送数据：只推进时钟，不 push 特征
        clock.advance(0.010)
        state, _ = engine.step()
        if state is State.RELEASING:
            releasing_at = i
            break
    # 第 260ms 起视为静默，再累计 1500ms
    assert releasing_at is not None and 150 <= releasing_at <= 158
    assert engine.voice is False

    for _ in range(61):
        clock.advance(0.010)
        state, _ = engine.step()
    assert state is State.IDLE
    assert qq.volume == 0.6
    assert dict(engine.controller.cached) == {}


def test_engine_clamps_dt_to_100ms():
    qq = FakeSession("QQMusic.exe", 1, 0.6)
    engine, _, clock = make_engine([qq])
    duck_to_hold(engine, clock)
    for _ in range(155):
        state, _ = tick(engine, clock, SILENCE)
        if state is State.RELEASING:
            break
    assert state is State.RELEASING

    clock.advance(5.0)  # 控制线程卡了 5 秒
    engine.push_features(*SILENCE)
    _, factor = engine.step()
    assert factor == pytest.approx(0.25 + 0.75 * 100 / 600, abs=1e-9)
    assert qq.volume == pytest.approx(0.6 * 0.375, abs=1e-9)


# ---------------------------------------------------------------------------
# 11. 配置
# ---------------------------------------------------------------------------


def test_config_save_load_roundtrip(tmp_path):
    cfg = Config(
        enabled=False,
        mode="all_audio",
        duck_ratio=0.4,
        attack_ms=80,
        release_delay_ms=900,
        release_ms=300,
        rms_threshold=0.03,
        voice_band_ratio_min=0.5,
        music_processes=["Spotify.exe", "MyPlayer.exe"],
        exclude_processes=["python.exe", "pythonw.exe"],
    )
    path = tmp_path / "config.json"
    cfg.save(path)
    text = path.read_text(encoding="utf-8")
    assert text.endswith("\n")
    assert "\\u" not in text and "    " in text  # ensure_ascii=False, indent=2
    assert not (tmp_path / "config.json.tmp").exists()

    loaded, warnings = Config.load(path)
    assert loaded == cfg
    assert warnings == []


def test_config_missing_keys_use_defaults_and_lists_are_normalized(tmp_path):
    path = tmp_path / "partial.json"
    path.write_text(json.dumps({"mode": "all_audio", "duck_ratio": 0.3, "music_processes": ["  Spotify.exe ", ""]} ), encoding="utf-8")
    loaded, warnings = Config.load(path)
    assert warnings == []
    assert loaded.mode == "all_audio"
    assert loaded.duck_ratio == 0.3
    assert loaded.enabled is True
    assert loaded.music_processes == ["Spotify.exe"]
    assert loaded.exclude_processes == list(ae.DEFAULT_EXCLUDE_PROCESSES)


def test_config_invalid_values_fall_back_to_defaults_with_warnings(tmp_path):
    path = tmp_path / "broken.json"
    path.write_text(
        json.dumps(
            {
                "enabled": "yes",
                "mode": "loud",
                "trigger_mode": "invalid",
                "duck_ratio": 1.5,
                "attack_ms": -5,
                "release_delay_ms": "x",
                "release_ms": None,
                "rms_threshold": 2,
                "voice_band_ratio_min": -0.1,
                "music_processes": "chrome.exe",
                "ignore_capture_processes": "hex.exe",
                "unknown_key": 42,
                "duck_ratio_nan": None,
            }
        ),
        encoding="utf-8",
    )
    loaded, warnings = Config.load(path)
    assert loaded == Config()
    assert len(warnings) == 11
    assert any("duck_ratio=1.5" in w for w in warnings)
    assert any(w.startswith("mode=") for w in warnings)
    assert any(w.startswith("trigger_mode=") for w in warnings)
    assert any(w.startswith("ignore_capture_processes=") for w in warnings)
    assert not hasattr(loaded, "unknown_key")


def test_config_unparseable_file_raises(tmp_path):
    bad = tmp_path / "bad.json"
    bad.write_text("{ not json", encoding="utf-8")
    with pytest.raises(ValueError):
        Config.load(bad)
    not_object = tmp_path / "list.json"
    not_object.write_text("[1, 2]", encoding="utf-8")
    with pytest.raises(ValueError):
        Config.load(not_object)
    with pytest.raises(FileNotFoundError):
        Config.load(tmp_path / "missing.json")


def test_shipped_config_json_matches_specification():
    raw = json.loads((PROJECT_ROOT / "config.json").read_text(encoding="utf-8"))
    assert raw == {
        "enabled": True,
        "mode": "music_only",
        "trigger_mode": "mic_in_use",
        "duck_ratio": 0.25,
        "attack_ms": 120,
        "release_delay_ms": 1500,
        "release_ms": 600,
        "rms_threshold": 0.003,
        "voice_band_ratio_min": 0.35,
        "music_processes": [
            "cloudmusic.exe", "QQMusic.exe", "Spotify.exe", "KuGou.exe", "Kuwo.exe",
            "AppleMusic.exe", "Music.UI.exe", "chrome.exe", "msedge.exe", "firefox.exe",
        ],
        "exclude_processes": [
            "python.exe", "pythonw.exe", "Teams.exe", "Zoom.exe", "WeChat.exe",
            "DingTalk.exe", "Feishu.exe", "wemeetapp.exe", "Discord.exe",
        ],
        "ignore_capture_processes": [],
    }
    assert list(raw) == [
        "enabled", "mode", "trigger_mode", "duck_ratio", "attack_ms", "release_delay_ms", "release_ms",
        "rms_threshold", "voice_band_ratio_min", "music_processes", "exclude_processes",
        "ignore_capture_processes",
    ]
    cfg, warnings = Config.load(PROJECT_ROOT / "config.json")
    assert cfg == Config()
    assert warnings == []


# ---------------------------------------------------------------------------
# 12. 退出恢复
# ---------------------------------------------------------------------------


def test_register_restore_restores_on_atexit_and_signals(monkeypatch):
    qq = FakeSession("QQMusic.exe", 1, 0.6)
    engine, _, clock = make_engine([qq])
    duck_to_hold(engine, clock)

    before = {sig: signal.getsignal(sig) for sig in (signal.SIGINT, signal.SIGTERM)}
    handle = ae.register_restore(engine)
    try:
        assert handle.previous_handlers == before
        handle.atexit_callback()
        assert qq.volume == 0.6 and dict(engine.controller.cached) == {}

        duck_to_hold(engine, clock)
        with pytest.raises(KeyboardInterrupt):
            handle.signal_handler(signal.SIGINT, None)
        assert qq.volume == 0.6

        duck_to_hold(engine, clock)
        with pytest.raises(SystemExit) as excinfo:
            handle.signal_handler(signal.SIGTERM, None)
        assert excinfo.value.code == 128 + signal.SIGTERM
        assert qq.volume == 0.6

        engine.stop()
        engine.stop()  # 重复调用不报错
        assert qq.volume == 0.6
    finally:
        handle.unregister()
    assert {sig: signal.getsignal(sig) for sig in before} == before


# ---------------------------------------------------------------------------
# 状态机与事件
# ---------------------------------------------------------------------------


def test_state_machine_edge_cases():
    # attack=0：一步压到底
    sm = DuckingStateMachine(0.25, 0, 1500, 600)
    assert sm.update(True, 0) is State.HOLD and sm.factor == 0.25
    sm.reset()
    assert (sm.state, sm.factor, sm.silence_ms) == (State.IDLE, 1.0, 0.0)

    # release_delay=0、release=0：一安静就立刻回 IDLE
    sm = DuckingStateMachine(0.25, 120, 0, 0)
    assert sm.update(True, 10) is State.DUCKING
    assert sm.update(False, 10) is State.RELEASING
    assert sm.update(False, 10) is State.IDLE and sm.factor == 1.0

    # attack 比 release_delay 长：压低途中静默够久就直接进 RELEASING
    sm = DuckingStateMachine(0.25, 3000, 500, 600)
    sm.update(True, 100)
    for _ in range(5):
        state = sm.update(False, 100)
    assert state is State.RELEASING
    assert 0.25 < sm.factor < 1.0


def test_on_event_fires_only_on_state_or_factor_change():
    events = []
    qq = FakeSession("QQMusic.exe", 1, 0.6)
    engine, _, clock = make_engine([qq], on_event=lambda *event: events.append(event))
    tick(engine, clock, SILENCE)
    assert len(events) == 1 and events[0][:2] == (State.IDLE, 1.0)  # 首次迭代通知一次
    events.clear()
    for _ in range(5):
        tick(engine, clock, SILENCE)
    assert events == []

    tick(engine, clock)
    for _ in range(12):
        tick(engine, clock)
    assert [event[0] for event in events][0] is State.DUCKING
    assert events[-1] == (State.HOLD, 0.25, True, VOICE[0], VOICE[1])
    assert len(events) == 12  # 进入 DUCKING 1 次 + 11 次下降（最后一次同时进 HOLD）
    for _ in range(10):
        tick(engine, clock)
    assert len(events) == 12  # HOLD 期间 factor 不变，不再通知


# ---------------------------------------------------------------------------
# pycaw 适配器与线程纪律（底层全是假对象）
# ---------------------------------------------------------------------------


def test_pycaw_session_adapter_reads_key_name_and_volume():
    raw = RawPycawSession("QQMusic.exe", 4242, 0.37, instance_id="{0.0.0.00000000}.{guid}|#1")
    session = ae.PycawSession(raw)
    assert session.key == (4242, "{0.0.0.00000000}.{guid}|#1")
    assert session.name == "qqmusic.exe"
    assert session.pid == 4242
    assert session.active is True
    assert session.muted is False
    assert session.get_volume() == 0.37
    session.set_volume(0.1)
    assert raw.volume == 0.1
    raw.State = 0
    assert session.active is False

    # 取不到实例标识符 -> 退回 ("pid", pid)
    fallback = ae.PycawSession(RawPycawSession("a.exe", 7, 0.5, instance_id=None))
    assert fallback.key == ("pid", 7)

    # PID 0 的系统声音会话没有进程对象
    system = ae.PycawSession(RawPycawSession("ignored", 0, 1.0))
    assert system.name == "" and system.pid == 0


def test_default_session_enumerator_never_raises(monkeypatch, caplog):
    class NoDevice:
        @staticmethod
        def GetAllSessions():
            raise OSError("没有默认输出设备")

    monkeypatch.setattr(ae, "_audio_utilities", NoDevice)
    monkeypatch.setattr(ae, "_enum_failure_logged", False)
    with caplog.at_level(logging.WARNING, logger="micduck.engine"):
        assert ae.default_session_enumerator() == []
        assert ae.default_session_enumerator() == []
    failures = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(failures) == 1 and "枚举音频会话失败" in failures[0].getMessage()

    good = types.SimpleNamespace(GetAllSessions=lambda: [RawPycawSession("Spotify.exe", 9, 0.5)])
    monkeypatch.setattr(ae, "_audio_utilities", good)
    with caplog.at_level(logging.INFO, logger="micduck.engine"):
        sessions = ae.default_session_enumerator()
    assert [s.name for s in sessions] == ["spotify.exe"]
    assert "音频会话枚举已恢复" in caplog.text


def test_threads_keep_com_on_control_thread_and_capture_retries(monkeypatch):
    sd = FakeSD(fail_times=1)
    com = FakeComtypes()
    raw = RawPycawSession("QQMusic.exe", 4242, 0.6)
    fake_pycaw = types.SimpleNamespace(GetAllSessions=lambda: [raw])
    monkeypatch.setattr(ae, "_sounddevice", sd)
    monkeypatch.setattr(ae, "_comtypes", com)
    monkeypatch.setattr(ae, "_audio_utilities", fake_pycaw)
    monkeypatch.setattr(ae.DuckEngine, "MIC_RETRY_S", 0.3)

    # 默认枚举器 + 默认 COM 路径，但 sounddevice / comtypes / pycaw 全是假的
    engine = DuckEngine(Config(trigger_mode="always_vad"))
    engine.start()
    try:
        wait_until(
            lambda: engine.capture_error is not None and "device busy" in engine.capture_error,
            3.0,
            "第一次打开失败应记录 capture_error",
        )
        assert sd.opened == 1
        wait_until(lambda: engine.capture_error is None, 3.0, "重试成功后 capture_error 应清空")
        assert sd.opened == 2
        stream = sd.streams[-1]
        assert stream.started

        deadline = time.monotonic() + 0.6  # 像真实麦克风那样每 30ms 送一帧人声
        while time.monotonic() < deadline:
            stream.emit(sine(1000, 0.05))
            time.sleep(0.03)
        assert engine.state in (State.DUCKING, State.HOLD)
        assert raw.volume < 0.6
        assert raw.threads, "应该写过会话音量"
    finally:
        engine.stop()

    thread_names = {name for _, name in raw.threads}
    assert thread_names == {"micduck-control"}, thread_names  # 会话调用只发生在控制线程
    assert [action for action, _ in com.calls][0] == "init"
    assert [action for action, _ in com.calls][-1] == "uninit"
    assert {name for _, name in com.calls} == {"micduck-control"}
    assert raw.volume == 0.6  # stop() 后恢复原值
    assert stream.closed
    assert not [t.name for t in threading.enumerate() if t.name.startswith("micduck-")]


def test_capture_watchdog_reopens_a_stream_that_stopped_delivering(monkeypatch):
    sd = FakeSD()
    monkeypatch.setattr(ae, "_sounddevice", sd)
    monkeypatch.setattr(ae.DuckEngine, "MIC_WATCHDOG_S", 0.3)
    monkeypatch.setattr(ae.DuckEngine, "MIC_RETRY_S", 0.1)
    engine = DuckEngine(
        Config(trigger_mode="always_vad"),
        session_enumerator=FakeEnumerator(),
        capture_enumerator=lambda: [],
    )
    engine.start()
    try:
        wait_until(lambda: len(sd.streams) == 1, 3.0, "采集线程应打开第一个流")
        first = sd.streams[0]
        wait_until(lambda: len(sd.streams) >= 2, 5.0, "0.3 秒没有数据应重开流")
        assert first.closed
        wait_until(lambda: len(sd.streams) >= 2 and engine.capture_error is None, 3.0, "重开成功")
    finally:
        engine.stop()


def test_pick_input_device_prefers_wasapi_then_system_default():
    sd = FakeSD()  # WASAPI 默认输入和系统默认输入是同一个 index 19 -> 只试一次
    candidates = ae.candidate_input_devices(sd)
    assert [c["index"] for c in candidates] == [19]
    assert candidates[0]["hostapi_name"] == "Windows WASAPI"
    assert candidates[0]["wasapi"] is True
    assert candidates[0]["max_input_channels"] == 2
    assert candidates[0]["default_samplerate"] == 48000.0

    stream, device = ae.open_input_stream(sd, callback=lambda *a: None)
    assert device["index"] == 19
    assert stream.callback is not None
    assert sd.opened == 1
    # 16kHz 单声道 float32、每帧 480 点；WASAPI 设备必须开系统重采样，否则混音采样率不是 16kHz 时打不开
    assert {k: sd.last_kwargs[k] for k in ("samplerate", "channels", "dtype", "blocksize", "device")} == {
        "samplerate": 16000,
        "channels": 1,
        "dtype": "float32",
        "blocksize": 480,
        "device": 19,
    }
    assert sd.last_kwargs["extra_settings"].auto_convert is True

    # WASAPI 打不开 -> 退到系统默认输入（MME index 1），并把原因记进 notes
    sd = FakeSD(fail_times=1, system_default_index=1)
    candidates = ae.candidate_input_devices(sd)
    assert [c["index"] for c in candidates] == [19, 1]
    assert candidates[1]["wasapi"] is False and candidates[1]["hostapi_name"] == "MME"
    notes = []
    stream, device = ae.open_input_stream(sd, notes=notes)
    assert sd.opened == 2 and device["index"] == 1
    assert "extra_settings" not in sd.last_kwargs
    assert len(notes) == 1 and "device busy" in notes[0] and "index 19" in notes[0]

    # 全部失败：异常信息带上每个设备的原因
    sd = FakeSD(fail_times=99, system_default_index=1)
    with pytest.raises(RuntimeError, match="无法打开麦克风") as excinfo:
        ae.open_input_stream(sd)
    assert str(excinfo.value).count("device busy") == 2
    assert sd.opened == 2


# ---------------------------------------------------------------------------
# 13. 真实麦克风电平适配（自适应底噪 + 短时平滑 + 每帧只推一次 VAD）
# ---------------------------------------------------------------------------


def test_noise_floor_tracker_falls_fast_and_rises_slowly():
    tracker = ae.NoiseFloorTracker()
    assert tracker.floor == tracker.min_floor
    # 非人声帧：高底噪（例如摄像头麦 0.01）快速收敛，门槛随之抬高
    for _ in range(100):
        tracker.update(0.01)
    assert tracker.floor == pytest.approx(0.01, rel=0.05)
    # 人声帧：持续说话 100 帧（3 秒）底噪只被极慢抬升，不会把自己压掉
    for _ in range(100):
        tracker.update(0.05, voice=True)
    assert tracker.floor < 0.05 / ae.SNR_MIN
    # 向下快：安静 40 帧（1.2 秒）就回到底噪附近
    for _ in range(40):
        tracker.update(0.002)
    assert tracker.floor == pytest.approx(0.002, rel=0.05)


def test_quiet_speech_above_ambient_triggers_ducking_with_default_config():
    music = FakeSession("QQMusic.exe", 1, 1.0)
    engine, _, clock = make_engine([music])
    # 本机 Realtek 麦的实测底噪约 0.0018；说话 RMS 只有 0.006，旧固定阈值 0.008 永远触发不了
    for _ in range(30):
        tick(engine, clock, (0.0018, 0.12), dt=0.03)
    assert engine.state is State.IDLE and music.set_calls == []

    ducked = False
    for i in range(30):
        features = (0.006, 0.65) if i % 6 != 5 else (0.0018, 0.15)
        state, _ = tick(engine, clock, features, dt=0.03)
        if state is State.HOLD:
            ducked = True
    assert ducked, "高于底噪的安静说话也应该触发压低"
    assert music.volume == pytest.approx(0.25, abs=1e-9)


def test_noisy_microphone_does_not_false_trigger_on_background_noise():
    music = FakeSession("QQMusic.exe", 1, 1.0)
    engine, _, clock = make_engine([music])
    # 底噪很高（例如 C270 摄像头麦空闲 RMS 约 0.01），且频段偶尔越过阈值
    for i in range(100):
        features = (0.01, 0.10) if i % 4 else (0.012, 0.40)
        state, _ = tick(engine, clock, features, dt=0.03)
        assert state is State.IDLE
    assert music.set_calls == []


def test_continuous_long_speech_keeps_ducking():
    music = FakeSession("QQMusic.exe", 1, 1.0)
    engine, _, clock = make_engine([music])
    for _ in range(20):
        tick(engine, clock, (0.0018, 0.12), dt=0.03)
    for i in range(300):  # 9 秒连续说话，每 10 帧一个换气停顿
        features = (0.02, 0.75) if i % 10 != 9 else (0.002, 0.15)
        state, _ = tick(engine, clock, features, dt=0.03)
        if i >= 8:
            assert state in (State.DUCKING, State.HOLD)
    # 说话结束后能正常恢复
    for _ in range(100):
        state, _ = tick(engine, clock, (0.0018, 0.12), dt=0.03)
        if state is State.IDLE:
            break
    assert state is State.IDLE
    assert music.volume == 1.0


def test_vad_only_advances_once_per_new_audio_frame():
    music = FakeSession("QQMusic.exe", 1, 0.6)
    engine, _, clock = make_engine([music])
    clock.advance(0.01)
    engine.push_features(*VOICE)
    assert engine.step()[0] is State.IDLE  # 第 1 帧：VAD 计数 1
    # 控制循环继续跑两拍但没有新音频帧：不能拿同一帧重复喂 VAD 凑满 2 帧
    clock.advance(0.01)
    assert engine.step()[0] is State.IDLE
    clock.advance(0.01)
    assert engine.step()[0] is State.IDLE
    assert music.set_calls == []
    # 新的第 2 帧到了才触发
    clock.advance(0.01)
    engine.push_features(*VOICE)
    assert engine.step()[0] is State.DUCKING


def test_low_frequency_hum_does_not_inflate_noise_floor_or_block_speech():
    music = FakeSession("QQMusic.exe", 1, 1.0)
    engine, _, clock = make_engine([music])
    # 模拟本机 Realtek 麦强低频底噪（0-300Hz 占比高、300-3400Hz 仅 0.15）
    for _ in range(40):
        state, _ = tick(engine, clock, (0.0034, 0.15), dt=0.03)
        assert state is State.IDLE
    assert engine._noise.floor < 0.002
    assert music.set_calls == []

    # 轻声说话仍应触发压低并将音量压到 0.25
    ducked = False
    for _ in range(30):
        state, _ = tick(engine, clock, (0.0055, 0.55), dt=0.03)
        if state is State.HOLD:
            ducked = True
    assert ducked
    assert music.volume == pytest.approx(0.25, abs=1e-9)


# ---------------------------------------------------------------------------
# 14. 仅在软件占用麦克风时触发（mic_in_use 模式）
# ---------------------------------------------------------------------------


def test_mic_in_use_ducks_only_when_non_ignored_app_captures():
    music = FakeSession("QQMusic.exe", 1, 1.0)
    captures: list[ae.CaptureSession] = []
    clock = FakeClock()
    engine = DuckEngine(
        Config(trigger_mode="mic_in_use", ignore_capture_processes=["hex.exe"]),
        session_enumerator=FakeEnumerator(music),
        capture_enumerator=lambda: list(captures),
        mic=False,
        clock=clock,
    )

    # 1. 空闲 / 仅 hex.exe(忽略) / 仅本进程 / 未激活会话 -> 都不压低
    captures.extend([
        ae.CaptureSession(pid=0, name="", active=True),
        ae.CaptureSession(pid=75716, name="hex.exe", active=True),
        ae.CaptureSession(pid=os.getpid(), name="python.exe", active=True),
        ae.CaptureSession(pid=64820, name="antigravity.exe", active=False),
    ])
    for _ in range(10):
        clock.advance(0.05)
        state, _ = engine.step()
        assert state is State.IDLE
    assert engine.active_capturers == ()
    assert music.set_calls == []

    # 2. Antigravity.exe 激活麦克风 -> 平滑压低到 0.25
    captures[-1] = ae.CaptureSession(pid=64820, name="antigravity.exe", active=True)
    for _ in range(12):
        clock.advance(0.05)
        state, _ = engine.step()
    assert state is State.HOLD
    assert engine.active_capturers == ("antigravity.exe",)
    assert music.volume == pytest.approx(0.25, abs=1e-9)

    # 3. 释放麦克风 -> 静默保持 1500ms + 恢复 600ms 后回到原音量 1.0
    captures[-1] = ae.CaptureSession(pid=64820, name="antigravity.exe", active=False)
    for _ in range(60):
        clock.advance(0.05)
        state, _ = engine.step()
        if state is State.IDLE:
            break
    assert state is State.IDLE
    assert engine.active_capturers == ()
    assert music.volume == pytest.approx(1.0, abs=1e-9)


def test_mic_in_use_mode_does_not_open_mic_stream_until_switched_to_always_vad(monkeypatch):
    sd = FakeSD()
    monkeypatch.setattr(ae, "_sounddevice", sd)
    engine = DuckEngine(
        Config(trigger_mode="mic_in_use"),
        session_enumerator=FakeEnumerator(),
        capture_enumerator=lambda: [],
        mic=True,
    )
    engine.start()
    try:
        time.sleep(0.35)
        assert sd.opened == 0, "mic_in_use 模式下不应打开麦克风流"

        engine.apply_config(Config(trigger_mode="always_vad"))
        wait_until(lambda: sd.opened == 1, 3.0, "切到 always_vad 后应打开麦克风流")
        stream = sd.streams[-1]

        engine.apply_config(Config(trigger_mode="mic_in_use"))
        wait_until(lambda: stream.closed, 3.0, "切回 mic_in_use 后应关闭麦克风流")
    finally:
        engine.stop()


def test_active_capture_triggers_filters_system_self_inactive_and_ignored():
    cfg = Config(trigger_mode="mic_in_use", ignore_capture_processes=["HEX.EXE"])
    sessions = [
        ae.CaptureSession(pid=0, name="", active=True),
        ae.CaptureSession(pid=100, name="python.exe", active=True),
        ae.CaptureSession(pid=200, name="hex.exe", active=True),
        ae.CaptureSession(pid=300, name="antigravity.exe", active=False),
        ae.CaptureSession(pid=400, name="antigravity.exe", active=True),
        ae.CaptureSession(pid=500, name="", active=True),
    ]
    triggers = ae.active_capture_triggers(sessions, cfg, self_pid=100)
    assert [(s.pid, s.name) for s in triggers] == [
        (400, "antigravity.exe"),
        (500, ""),
    ]
