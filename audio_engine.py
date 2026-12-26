"""MicDuck 核心：麦克风特征 -> 人声判定 -> 压低状态机 -> 会话音量控制。

改这个模块前先读这几条约束：

- ``import audio_engine`` 不触碰任何音频设备或 COM。sounddevice / comtypes / pycaw 都在第一次
  真正用到时才加载（``load_sounddevice`` / ``load_comtypes`` / ``load_audio_utilities``），
  所以测试可以把整条链路换成假对象，既不需要麦克风也不需要真实音频会话。
- 所有 pycaw / comtypes 调用只发生在控制线程里。别的线程（托盘菜单、atexit、信号）要恢复音量时，
  要么请控制线程代做（``_request_reconfigure``），要么在控制线程不在时用 ``com_apartment()``
  在本线程临时初始化 COM。
- 任何一次「写了音量却失败」都按最坏情况处理：把所有缓存会话恢复到原音量并复位状态机。
  宁可音乐短暂弹回原音量，也不能让音量卡死在低值。
"""

from __future__ import annotations

import atexit
import contextlib
import dataclasses
import enum
import json
import logging
import math
import os
import signal
import threading
import time
from pathlib import Path
from types import MappingProxyType
from typing import Any, Callable, Iterable, Iterator, Mapping, Optional, Protocol, Union

import numpy as np

log = logging.getLogger("micduck.engine")

SAMPLE_RATE = 16000
FRAME_SIZE = 480  # 30ms @ 16kHz
VOICE_BAND_HZ = (300.0, 3400.0)
MODES = ("music_only", "all_audio")
TRIGGER_MODES = ("mic_in_use", "always_vad")

PathLike = Union[str, "os.PathLike[str]"]


# ---------------------------------------------------------------------------
# 配置
# ---------------------------------------------------------------------------

DEFAULT_MUSIC_PROCESSES = [
    "cloudmusic.exe",
    "QQMusic.exe",
    "Spotify.exe",
    "KuGou.exe",
    "Kuwo.exe",
    "AppleMusic.exe",
    "Music.UI.exe",
    "chrome.exe",
    "msedge.exe",
    "firefox.exe",
]
DEFAULT_EXCLUDE_PROCESSES = [
    "python.exe",
    "pythonw.exe",
    "Teams.exe",
    "Zoom.exe",
    "WeChat.exe",
    "DingTalk.exe",
    "Feishu.exe",
    "wemeetapp.exe",
    "Discord.exe",
]
DEFAULT_IGNORE_CAPTURE_PROCESSES: list[str] = []


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _string_list(value: Any) -> list[str]:
    return [str(item).strip() for item in value if str(item).strip()]


def _coerce_field(name: str, value: Any, default: Any, warnings: list[str]) -> Any:
    """把 config.json 里的一个值转成合法字段值；不合法就回退默认并记一条 warning。"""

    def fallback() -> Any:
        shown = "默认列表" if isinstance(default, list) else repr(default)
        warnings.append(f"{name}={value!r} 不合法，已回退为{shown}")
        return list(default) if isinstance(default, list) else default

    if name == "enabled":
        return value if isinstance(value, bool) else fallback()
    if name == "mode":
        mode = value.strip().lower() if isinstance(value, str) else ""
        return mode if mode in MODES else fallback()
    if name == "trigger_mode":
        trigger = value.strip().lower() if isinstance(value, str) else ""
        return trigger if trigger in TRIGGER_MODES else fallback()
    if name == "duck_ratio":
        return float(value) if _is_number(value) and 0 < value <= 1 else fallback()
    if name in ("attack_ms", "release_delay_ms", "release_ms"):
        if _is_number(value) and value >= 0:
            return int(value) if float(value).is_integer() else float(value)
        return fallback()
    if name in ("rms_threshold", "voice_band_ratio_min"):
        return float(value) if _is_number(value) and 0 <= value <= 1 else fallback()
    if name in ("music_processes", "exclude_processes", "ignore_capture_processes"):
        return _string_list(value) if isinstance(value, (list, tuple)) else fallback()
    return value


@dataclasses.dataclass(frozen=True)
class Config:
    """与 config.json 一一对应的生效配置。不可变：改动一律 ``dataclasses.replace`` 出新的一份再整体换引用。"""

    enabled: bool = True
    mode: str = "music_only"
    trigger_mode: str = "mic_in_use"
    duck_ratio: float = 0.25
    attack_ms: int = 120
    release_delay_ms: int = 1500
    release_ms: int = 600
    rms_threshold: float = 0.003
    voice_band_ratio_min: float = 0.35
    music_processes: list[str] = dataclasses.field(
        default_factory=lambda: list(DEFAULT_MUSIC_PROCESSES)
    )
    exclude_processes: list[str] = dataclasses.field(
        default_factory=lambda: list(DEFAULT_EXCLUDE_PROCESSES)
    )
    ignore_capture_processes: list[str] = dataclasses.field(
        default_factory=lambda: list(DEFAULT_IGNORE_CAPTURE_PROCESSES)
    )

    @classmethod
    def load(cls, path: PathLike) -> tuple["Config", list[str]]:
        """读取配置。缺键用默认值，非法值回退默认并记 warning；文件不存在 / JSON 解析失败则抛异常。"""
        with open(path, "r", encoding="utf-8-sig") as handle:
            raw = json.load(handle)
        if not isinstance(raw, dict):
            raise ValueError("配置文件顶层必须是 JSON 对象")
        warnings: list[str] = []
        values: dict[str, Any] = {}
        for field in dataclasses.fields(cls):
            if field.name in raw:
                if field.default_factory is not dataclasses.MISSING:
                    default = field.default_factory()
                else:
                    default = field.default
                values[field.name] = _coerce_field(field.name, raw[field.name], default, warnings)
        return cls(**values), warnings

    def save(self, path: PathLike) -> None:
        """写回配置文件。先写临时文件再替换，避免中途被杀时留下半截 JSON。"""
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        text = json.dumps(dataclasses.asdict(self), indent=2, ensure_ascii=False) + "\n"
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(text, encoding="utf-8")
        os.replace(tmp, path)


# ---------------------------------------------------------------------------
# 特征与人声判据
# ---------------------------------------------------------------------------


def frame_features(frame: Any, samplerate: int = SAMPLE_RATE) -> tuple[float, float]:
    """计算一帧的 (rms, band_ratio)。band_ratio 是 300-3400Hz 功率占总功率的比例。

    先去均值抑制直流偏置；加汉宁窗后取 rfft 功率谱。全零 / 含 NaN 的帧返回 (0.0, 0.0)。
    """
    x = np.asarray(frame, dtype=np.float64).reshape(-1)
    if x.size == 0 or not np.all(np.isfinite(x)):
        return (0.0, 0.0)
    x = x - x.mean()
    rms = float(np.sqrt(np.dot(x, x) / x.size))
    if rms <= 0.0:
        return (0.0, 0.0)
    spectrum = np.fft.rfft(x * np.hanning(x.size))
    power = spectrum.real**2 + spectrum.imag**2
    freqs = np.fft.rfftfreq(x.size, 1.0 / float(samplerate))
    in_band = (freqs >= VOICE_BAND_HZ[0]) & (freqs <= VOICE_BAND_HZ[1])
    total = float(power.sum())
    band_ratio = float(power[in_band].sum()) / total if total > 0 else 0.0
    return (rms, band_ratio)


# 绝对下限与相对底噪的信噪比倍数：麦克风增益千差万别，固定绝对阈值在低增益麦上会一直触发不了
MIN_VOICE_RMS = 0.0012
SNR_MIN = 2.0


def voice_band_rms(rms: float, band_ratio: float) -> float:
    """300-3400Hz 人声频段的有效 RMS，剥离 0-300Hz 嗡声/低频震动对全频 RMS 的抬高。"""
    return max(0.0, float(rms)) * math.sqrt(max(0.0, min(1.0, float(band_ratio))))


def voice_rms_threshold(cfg: Config, noise_floor: float = 0.0) -> float:
    """判人声的 RMS 门槛：取配置值、绝对下限、底噪的 SNR_MIN 倍三者最大。"""
    return max(MIN_VOICE_RMS, float(noise_floor) * SNR_MIN, float(cfg.rms_threshold))


def is_voice(rms: float, band_ratio: float, cfg: Config, noise_floor: float = 0.0) -> bool:
    """双条件：人声频段能量明显高于环境人声频段底噪，且能量集中在人声频段。"""
    return (
        voice_band_rms(rms, band_ratio) >= voice_rms_threshold(cfg, noise_floor)
        and band_ratio >= cfg.voice_band_ratio_min
    )


class NoiseFloorTracker:
    """跟踪环境底噪 RMS。

    - 非人声帧（底噪）：向上快速收敛，高底噪的麦（如摄像头麦）一秒内就把门槛抬起来；
    - 人声帧：只允许极慢抬升，持续说话时底噪不会被抬高到把自己压掉；
    - 任何低于底噪的帧：向下快速跟随，环境安静下来立刻校准。
    """

    def __init__(
        self,
        *,
        noise_up_rate: float = 0.05,
        voice_up_rate: float = 0.0002,
        down_rate: float = 0.15,
        min_floor: float = 0.0005,
    ) -> None:
        self.noise_up_rate = float(noise_up_rate)
        self.voice_up_rate = float(voice_up_rate)
        self.down_rate = float(down_rate)
        self.min_floor = float(min_floor)
        self._floor = self.min_floor

    @property
    def floor(self) -> float:
        return self._floor

    def reset(self) -> None:
        self._floor = self.min_floor

    def update(self, rms: float, voice: bool = False) -> float:
        rms = max(0.0, float(rms))
        if rms < self._floor:
            self._floor += self.down_rate * (rms - self._floor)
        else:
            rate = self.voice_up_rate if voice else self.noise_up_rate
            self._floor += rate * (rms - self._floor)
        self._floor = max(self._floor, self.min_floor)
        return self._floor


class VoiceActivityDetector:
    """连续 min_frames 帧都判为人声才输出 True，用来压掉单帧瞬态（键盘敲击、碰撞声）。"""

    def __init__(self, min_frames: int = 2) -> None:
        self.min_frames = max(1, int(min_frames))
        self._count = 0
        self._voice = False

    @property
    def voice(self) -> bool:
        """最近一次 push 的结果；没有新音频帧时控制循环沿用这个值。"""
        return self._voice

    def push(self, frame_is_voice: bool) -> bool:
        if not frame_is_voice:
            self._count = 0
            self._voice = False
            return False
        self._count += 1
        self._voice = self._count >= self.min_frames
        return self._voice

    def reset(self) -> None:
        self._count = 0
        self._voice = False


# ---------------------------------------------------------------------------
# 状态机
# ---------------------------------------------------------------------------


class State(enum.Enum):
    IDLE = "idle"
    DUCKING = "ducking"
    HOLD = "hold"
    RELEASING = "releasing"


_EPS = 1e-9


class DuckingStateMachine:
    """IDLE -> DUCKING -> HOLD -> RELEASING -> IDLE。

    ``factor`` 是「保留原音量的比例」：1.0 不压，``duck_ratio`` 压到底。
    ``update(voice, dt_ms)`` 每个控制周期调用一次，线性插值，所以步长只跟 dt 有关。
    """

    def __init__(
        self,
        duck_ratio: float,
        attack_ms: float,
        release_delay_ms: float,
        release_ms: float,
    ) -> None:
        self.duck_ratio = float(duck_ratio)
        self.attack_ms = max(0.0, float(attack_ms))
        self.release_delay_ms = max(0.0, float(release_delay_ms))
        self.release_ms = max(0.0, float(release_ms))
        self.reset()

    def reset(self) -> None:
        self.state = State.IDLE
        self.factor = 1.0
        self.silence_ms = 0.0

    def update(self, voice: bool, dt_ms: float) -> State:
        dt_ms = max(0.0, float(dt_ms))
        state = self.state
        if state is State.IDLE:
            if not voice:
                return state
            self.state = State.DUCKING
            self.silence_ms = 0.0
            self._descend(dt_ms)
            self._track_silence(voice, dt_ms)
        elif state is State.DUCKING:
            self._descend(dt_ms)
            self._track_silence(voice, dt_ms)
        elif state is State.HOLD:
            self._track_silence(voice, dt_ms)
        else:  # RELEASING
            if voice:
                self.state = State.DUCKING
                self.silence_ms = 0.0
                self._descend(dt_ms)
                self._track_silence(voice, dt_ms)
            else:
                self._ascend(dt_ms)
        return self.state

    def _descend(self, dt_ms: float) -> None:
        span = 1.0 - self.duck_ratio
        step = span * dt_ms / self.attack_ms if self.attack_ms > 0 else span
        factor = self.factor - step
        if factor <= self.duck_ratio + _EPS:
            # 浮点累加误差会让「正好 600ms 恢复完」多拖一拍，贴近端点时直接吸附
            self.factor = self.duck_ratio
            self.state = State.HOLD
        else:
            self.factor = factor

    def _ascend(self, dt_ms: float) -> None:
        span = 1.0 - self.duck_ratio
        step = span * dt_ms / self.release_ms if self.release_ms > 0 else span
        factor = self.factor + step
        if factor >= 1.0 - _EPS:
            self.factor = 1.0
            self.state = State.IDLE
            self.silence_ms = 0.0
        else:
            self.factor = factor

    def _track_silence(self, voice: bool, dt_ms: float) -> None:
        # DUCKING 期间也累计静默：attack 比 release_delay 还长的怪配置下不会卡在压低态
        if voice:
            self.silence_ms = 0.0
        else:
            self.silence_ms += dt_ms
            if self.silence_ms >= self.release_delay_ms:
                self.state = State.RELEASING


def _new_state_machine(cfg: Config) -> DuckingStateMachine:
    return DuckingStateMachine(cfg.duck_ratio, cfg.attack_ms, cfg.release_delay_ms, cfg.release_ms)


# ---------------------------------------------------------------------------
# 会话协议与 pycaw 适配
# ---------------------------------------------------------------------------


class Session(Protocol):
    """控制器只认这组接口；真实实现是 PycawSession，测试用假对象。"""

    @property
    def key(self) -> Any: ...

    @property
    def name(self) -> str: ...

    @property
    def pid(self) -> int: ...

    @property
    def active(self) -> bool: ...

    def get_volume(self) -> float: ...

    def set_volume(self, value: float) -> None: ...


def _process_name(session: Any) -> str:
    try:
        process = session.Process
        name = process.name() if process is not None else ""
    except Exception:
        # 系统进程 / 已退出的进程读不到名字
        name = ""
    return str(name or "").strip().lower()


class PycawSession:
    """包装 pycaw 的 AudioSession。构造和后续调用都必须在已 CoInitialize 的线程里。

    适配器自己不初始化 COM：它不知道调用方线程的生命周期，指针活过 CoUninitialize 会出事。
    """

    def __init__(self, session: Any) -> None:
        self._session = session
        pid = int(session.ProcessId)
        try:
            instance_id = session.InstanceIdentifier
        except Exception:
            instance_id = None
        self._key: tuple = (pid, instance_id) if instance_id else ("pid", pid)
        self._pid = pid
        self._name = _process_name(session)

    @property
    def key(self) -> tuple:
        return self._key

    @property
    def name(self) -> str:
        return self._name

    @property
    def pid(self) -> int:
        return self._pid

    @property
    def active(self) -> bool:
        try:
            return int(self._session.State) == 1  # AudioSessionState.Active
        except Exception:
            return False

    @property
    def muted(self) -> bool:
        return bool(self._session.SimpleAudioVolume.GetMute())

    def get_volume(self) -> float:
        return float(self._session.SimpleAudioVolume.GetMasterVolume())

    def set_volume(self, value: float) -> None:
        self._session.SimpleAudioVolume.SetMasterVolume(float(value), None)

    def __repr__(self) -> str:
        return f"<PycawSession {self._name or '(无进程名)'} pid={self._pid}>"


_sounddevice: Any = None
_comtypes: Any = None
_audio_utilities: Any = None
_enum_failure_logged = False
_capture_enum_failure_logged = False


def load_sounddevice() -> Any:
    global _sounddevice
    if _sounddevice is None:
        import sounddevice

        _sounddevice = sounddevice
    return _sounddevice


def load_comtypes() -> Any:
    global _comtypes
    if _comtypes is None:
        import comtypes

        _comtypes = comtypes
    return _comtypes


def load_audio_utilities() -> Any:
    global _audio_utilities
    if _audio_utilities is None:
        from pycaw.utils import AudioUtilities

        _audio_utilities = AudioUtilities
    return _audio_utilities


@contextlib.contextmanager
def com_apartment() -> Iterator[None]:
    """在当前线程临时初始化 COM（STA），退出时反初始化。已初始化的线程也能用，状态保持不变。"""
    comtypes = load_comtypes()
    try:
        comtypes.CoInitialize()
    except Exception:
        # 线程已按别的并发模型初始化（RPC_E_CHANGED_MODE）：COM 本来就可用，直接用，不动它的状态
        yield
        return
    try:
        yield
    finally:
        comtypes.CoUninitialize()


def default_session_enumerator() -> list[PycawSession]:
    """枚举默认输出设备上的全部音频会话。没有默认输出设备或 COM 出错时返回 []，不抛。"""
    global _enum_failure_logged
    try:
        raw_sessions = load_audio_utilities().GetAllSessions()
    except Exception as exc:
        # 每 1000ms 会调一次，失败只告警一次，恢复后再记一条
        level = logging.DEBUG if _enum_failure_logged else logging.WARNING
        log.log(level, "枚举音频会话失败（没有默认输出设备或 COM 不可用）：%s", exc)
        _enum_failure_logged = True
        return []
    if _enum_failure_logged:
        _enum_failure_logged = False
        log.info("音频会话枚举已恢复")
    sessions: list[PycawSession] = []
    for raw in raw_sessions:
        try:
            sessions.append(PycawSession(raw))
        except Exception:
            log.warning("跳过一个读不出基本信息的音频会话", exc_info=True)
    return sessions


@dataclasses.dataclass(frozen=True)
class CaptureSession:
    """Windows WASAPI 录音端点上的一个音频会话（用于判断是否有软件正在使用麦克风）。"""

    pid: int
    name: str
    active: bool


def default_capture_enumerator() -> list[CaptureSession]:
    """枚举所有活动录音端点上的音频会话。失败时只告警一次并返回 []，不抛。"""
    global _capture_enum_failure_logged
    try:
        from comtypes import CLSCTX_ALL
        from pycaw.constants import DEVICE_STATE, EDataFlow
        from pycaw.pycaw import IAudioSessionControl2, IAudioSessionManager2
        import psutil

        enumerator = load_audio_utilities().GetDeviceEnumerator()
        collection = enumerator.EnumAudioEndpoints(EDataFlow.eCapture.value, DEVICE_STATE.ACTIVE.value)
        count = collection.GetCount()
        sessions: list[CaptureSession] = []
        for i in range(count):
            dev = collection.Item(i)
            iface = dev.Activate(IAudioSessionManager2._iid_, CLSCTX_ALL, None)
            mgr = iface.QueryInterface(IAudioSessionManager2)
            se = mgr.GetSessionEnumerator()
            for j in range(se.GetCount()):
                ctl = se.GetSession(j)
                ctl2 = ctl.QueryInterface(IAudioSessionControl2)
                pid = int(ctl2.GetProcessId())
                active = int(ctl.GetState()) == 1
                name = ""
                if pid > 0:
                    try:
                        name = str(psutil.Process(pid).name() or "").strip().lower()
                    except Exception:
                        name = ""
                sessions.append(CaptureSession(pid=pid, name=name, active=active))
    except Exception as exc:
        level = logging.DEBUG if _capture_enum_failure_logged else logging.WARNING
        log.log(level, "枚举麦克风占用会话失败：%s", exc)
        _capture_enum_failure_logged = True
        return []
    if _capture_enum_failure_logged:
        _capture_enum_failure_logged = False
        log.info("麦克风占用会话枚举已恢复")
    return sessions


def active_capture_triggers(
    sessions: Iterable[CaptureSession],
    cfg: Config,
    *,
    self_pid: Optional[int] = None,
) -> list[CaptureSession]:
    """筛选出真正触发压低的占麦会话：排除未激活、系统(pid=0)、本进程与忽略名单。"""
    own = os.getpid() if self_pid is None else int(self_pid)
    result: list[CaptureSession] = []
    for session in sessions:
        if not session.active:
            continue
        if session.pid == 0 or session.pid == own:
            continue
        if _matches(session.name, cfg.ignore_capture_processes):
            continue
        result.append(session)
    return result


# ---------------------------------------------------------------------------
# 音量控制
# ---------------------------------------------------------------------------


def _matches(name: str, names: Iterable[str]) -> bool:
    return any(name == str(item).strip().lower() for item in names)


def _label(session: Any) -> str:
    return f"{getattr(session, 'name', '') or '(无进程名)'}#{getattr(session, 'pid', '?')}"


class VolumeController:
    """按 factor 缩放受控会话音量。压低前缓存每个会话的原音量，恢复时精确写回原值而不是 1.0。"""

    def __init__(self, cfg: Config, session_enumerator: Callable[[], Iterable[Session]]) -> None:
        self.cfg = cfg
        self.session_enumerator = session_enumerator
        self._lock = threading.RLock()
        self._sessions: dict[Any, Session] = {}
        self._cache: dict[Any, float] = {}
        self._cached_view = MappingProxyType(self._cache)

    @property
    def cached(self) -> Mapping[Any, float]:
        """只读视图：key -> 原音量。"""
        return self._cached_view

    def should_control(self, name: str, active: bool) -> bool:
        """进程名过滤（不区分大小写）。exclude 永远优先；all_audio 只管活跃会话；music_only 只认名单。"""
        name = (name or "").strip().lower()
        if _matches(name, self.cfg.exclude_processes):
            return False
        if self.cfg.mode == "all_audio":
            return bool(active)
        return _matches(name, self.cfg.music_processes)

    def refresh(self) -> None:
        """重新枚举并按 key 合并。压低中但这次没枚举到的会话必须留着，否则恢复不了。"""
        with self._lock:
            enumerated = {session.key: session for session in self.session_enumerator()}
            merged = dict(enumerated)
            for key, session in self._sessions.items():
                if key not in enumerated and key in self._cache:
                    merged[key] = session
            self._sessions = merged

    def apply(self, factor: float) -> bool:
        """把每个受控会话设为 原音量 x factor。返回 True 表示有会话写入失败，需要引擎兜底恢复。"""
        factor = float(factor)
        if factor >= 1.0:
            self.restore_all()
            return False
        failed = False
        with self._lock:
            for key in list(self._sessions):
                session = self._sessions[key]
                try:
                    if key in self._cache:
                        orig = self._cache[key]
                    else:
                        # 只缓存正在出声的会话；没出声的会话等它出声时再按当时的音量缓存
                        if not session.active:
                            continue
                        if not self.should_control(session.name, session.active):
                            continue
                        orig = float(session.get_volume())
                except Exception:
                    # 还没改过它的音量，读失败只影响它自己：丢弃即可，不动其他会话
                    log.warning("读取会话 %s 的音量失败，已丢弃", _label(session), exc_info=True)
                    self._drop(key)
                    continue
                if key not in self._cache:
                    self._cache[key] = orig
                    log.info("开始压低 %s，原音量 %.0f%%", _label(session), orig * 100)
                try:
                    session.set_volume(orig * factor)
                except Exception:
                    # 写了却失败 = 会话可能已消失，也可能音频服务出了问题，交给引擎按最坏情况处理
                    log.warning("设置会话 %s 的音量失败（会话可能已消失）", _label(session), exc_info=True)
                    self._drop(key)
                    failed = True
        return failed

    def restore_all(self) -> int:
        """把缓存里每个会话写回原音量，然后清空缓存。单个失败不影响其他；可重复调用。"""
        with self._lock:
            if not self._cache:
                return 0
            restored = 0
            for key, orig in list(self._cache.items()):
                session = self._sessions.get(key)
                try:
                    if session is None:
                        raise RuntimeError("会话对象已丢失")
                    session.set_volume(orig)
                    restored += 1
                    # 恢复成功的会话还活着，留在会话表里；只清缓存
                    self._cache.pop(key, None)
                except Exception:
                    log.warning("恢复会话音量失败（会话可能已退出），应恢复到 %.0f%%", orig * 100, exc_info=True)
                    self._drop(key)
            if restored:
                log.info("已恢复 %d 个会话的原音量", restored)
            return restored

    def clear(self) -> None:
        """丢掉所有会话引用（含 COM 指针）。必须在创建它们的线程、COM 仍有效时调用。"""
        with self._lock:
            self._sessions.clear()
            self._cache.clear()

    def _drop(self, key: Any) -> None:
        self._cache.pop(key, None)
        self._sessions.pop(key, None)


# ---------------------------------------------------------------------------
# 采集设备选择
# ---------------------------------------------------------------------------


def describe_device(sd: Any, index: int) -> dict[str, Any]:
    info = sd.query_devices(index)
    hostapi_name = "?"
    try:
        hostapi_name = str(sd.query_hostapis(info["hostapi"])["name"])
    except Exception:
        pass
    return {
        "index": int(info["index"]),
        "name": str(info["name"]),
        "hostapi_name": hostapi_name,
        "wasapi": "wasapi" in hostapi_name.lower(),
        "default_samplerate": float(info["default_samplerate"]),
        "max_input_channels": int(info["max_input_channels"]),
    }


def candidate_input_devices(sd: Any) -> list[dict[str, Any]]:
    """实际会依次尝试的采集设备：WASAPI 默认输入优先，其次系统默认输入。"""
    candidates: list[dict[str, Any]] = []
    try:
        for hostapi in sd.query_hostapis():
            if "wasapi" not in str(hostapi.get("name", "")).lower():
                continue
            index = int(hostapi.get("default_input_device", -1))
            if index >= 0:
                candidates.append(describe_device(sd, index))
    except Exception:
        log.debug("查询 WASAPI 默认输入设备失败", exc_info=True)
    try:
        system_index = int(sd.query_devices(kind="input")["index"])
        if all(item["index"] != system_index for item in candidates):
            candidates.append(describe_device(sd, system_index))
    except Exception:
        log.debug("查询系统默认输入设备失败", exc_info=True)
    return candidates


def open_input_stream(
    sd: Any,
    callback: Optional[Callable[..., None]] = None,
    samplerate: int = SAMPLE_RATE,
    blocksize: int = FRAME_SIZE,
    notes: Optional[list[str]] = None,
) -> tuple[Any, dict[str, Any]]:
    """按候选顺序打开 16kHz 单声道 float32 采集流，第一个成功的胜出。

    ``notes`` 传入一个 list 时，前面候选设备打不开的原因会追加进去（给 --check 和日志看）。
    全部失败时抛 RuntimeError，带上每个设备的原因。
    """
    attempts: list[str] = []
    for device in candidate_input_devices(sd):
        extra: dict[str, Any] = {}
        if device["wasapi"] and hasattr(sd, "WasapiSettings"):
            # WASAPI 共享模式下 16kHz 和系统混音采样率不一致时，必须显式让系统重采样，PortAudio 才肯开
            extra["extra_settings"] = sd.WasapiSettings(auto_convert=True)
        try:
            stream = sd.InputStream(
                samplerate=samplerate,
                channels=1,
                dtype="float32",
                blocksize=blocksize,
                device=device["index"],
                callback=callback,
                **extra,
            )
        except Exception as exc:
            attempts.append(f"[{device['hostapi_name']}] {device['name']} (index {device['index']}) 打不开：{exc}")
            continue
        if notes is not None:
            notes.extend(attempts)
        return stream, device
    detail = "；".join(attempts) if attempts else "没有可用的输入设备"
    raise RuntimeError(f"无法打开麦克风：{detail}")


def _close_quietly(stream: Any) -> None:
    for action in ("stop", "close"):
        try:
            getattr(stream, action)()
        except Exception:
            pass


# ---------------------------------------------------------------------------
# 引擎
# ---------------------------------------------------------------------------


class SessionWriteError(RuntimeError):
    """有会话写音量失败；由引擎的统一兜底处理（恢复全部并复位）。"""


class DuckEngine:
    """把采集、判定、状态机、音量控制串成一个每 10ms 一拍的控制循环。

    ``mic=False`` 时不碰任何音频设备，特征只来自 ``push_features``（测试和外部信号注入用）。
    ``clock`` 可注入，测试用假时钟一步步推进。
    """

    TICK_MS = 10.0
    REFRESH_INTERVAL_S = 1.0
    CAPTURE_POLL_INTERVAL_S = 0.15
    FEATURE_STALE_S = 0.250
    MAX_STEP_S = 0.100
    MIC_RETRY_S = 5.0
    MIC_WATCHDOG_S = 3.0

    def __init__(
        self,
        cfg: Config,
        *,
        session_enumerator: Optional[Callable[[], Iterable[Session]]] = None,
        capture_enumerator: Optional[Callable[[], Iterable[CaptureSession]]] = None,
        mic: bool = True,
        clock: Callable[[], float] = time.monotonic,
        on_event: Optional[Callable[[State, float, bool, float, float], None]] = None,
    ) -> None:
        self._clock = clock
        self._mic = bool(mic)
        self._on_event = on_event
        self._uses_com = (session_enumerator is None) or (capture_enumerator is None)
        self._controller = VolumeController(cfg, session_enumerator or default_session_enumerator)
        self._capture_enumerator = capture_enumerator or default_capture_enumerator
        self._next_capture_poll: Optional[float] = None
        self._active_capturers: tuple[str, ...] = ()
        self._cfg = cfg
        self._enabled = bool(cfg.enabled)
        self._sm = _new_state_machine(cfg)
        self._vad = VoiceActivityDetector()
        self._noise = NoiseFloorTracker()
        self._smooth_rms: Optional[float] = None
        self._smooth_band: Optional[float] = None
        self._last_feature_id: Optional[int] = None
        self._lock = threading.RLock()
        self._feat_lock = threading.Lock()
        self._features: Optional[tuple[float, float, float]] = None
        self._frame_id = 0
        self._voice = False
        self._last_frame_ts: Optional[float] = None
        self._callback_error: Optional[str] = None
        self._capture_error: Optional[str] = None
        self._last_step_time: Optional[float] = None
        self._last_applied: Optional[float] = None
        self._next_refresh: Optional[float] = None
        self._pending_cfg: Optional[Config] = None
        self._reconfigure_done = threading.Event()
        self._last_event_key: Optional[tuple] = None
        self._running = False
        self._stop_event = threading.Event()
        self._control_thread: Optional[threading.Thread] = None
        self._capture_thread: Optional[threading.Thread] = None

    # -- 只读属性 ---------------------------------------------------------

    @property
    def cfg(self) -> Config:
        with self._lock:
            return self._cfg

    @property
    def state(self) -> State:
        with self._lock:
            return self._sm.state

    @property
    def factor(self) -> float:
        with self._lock:
            return self._sm.factor

    @property
    def enabled(self) -> bool:
        with self._lock:
            return self._enabled

    @property
    def controller(self) -> VolumeController:
        return self._controller

    @property
    def capture_error(self) -> Optional[str]:
        with self._lock:
            return self._capture_error

    @property
    def voice(self) -> bool:
        """最近一次迭代 VAD 或占麦检测的输出。"""
        with self._lock:
            return self._voice

    @property
    def active_capturers(self) -> tuple[str, ...]:
        """当前触发压低的占麦进程名列表（仅 mic_in_use 模式下有值）。"""
        with self._lock:
            return self._active_capturers

    @property
    def last_features(self) -> Optional[tuple[float, float, float]]:
        """(rms, band_ratio, 距今秒数)；从没收到过特征时为 None。"""
        with self._feat_lock:
            features = self._features
        if features is None:
            return None
        return (features[0], features[1], max(0.0, self._clock() - features[2]))

    # -- 对外接口 ---------------------------------------------------------

    def push_features(self, rms: float, band_ratio: float) -> None:
        ts = self._clock()
        with self._feat_lock:
            self._frame_id += 1
            self._features = (float(rms), float(band_ratio), ts)
            self._last_frame_ts = ts

    def set_enabled(self, enabled: bool) -> None:
        """暂停时立即恢复全部会话并复位；重新启用也从干净状态开始。"""
        with self._lock:
            new_cfg = dataclasses.replace(self._cfg, enabled=bool(enabled))
        self._request_reconfigure(new_cfg)

    def apply_config(self, new_cfg: Config) -> None:
        """先恢复旧配置下的压低并复位，再整体换成新配置。new_cfg.enabled 为假则进入暂停。"""
        self._request_reconfigure(new_cfg)

    def start(self) -> None:
        with self._lock:
            if self._running:
                return
            self._running = True
            self._stop_event.clear()
            if self._mic:
                self._capture_thread = threading.Thread(
                    target=self._capture_loop, name="micduck-capture", daemon=True
                )
                self._capture_thread.start()
            self._control_thread = threading.Thread(
                target=self._control_loop, name="micduck-control", daemon=True
            )
            self._control_thread.start()

    def stop(self) -> None:
        """置停止标志、join（最多 5 秒）、恢复全部会话。幂等，可从任何线程调用。"""
        with self._lock:
            self._running = False
            self._stop_event.set()
            threads = [
                thread
                for thread in (self._control_thread, self._capture_thread)
                if thread is not None and thread is not threading.current_thread()
            ]
        for thread in threads:
            thread.join(timeout=5.0)
            if thread.is_alive():
                log.error("线程 %s 没能在 5 秒内退出", thread.name)
        # 控制线程正常退出时已在它自己的 COM 线程里恢复过；这里兜底「线程从未启动 / 没能退出」的情况
        try:
            self._restore_guarded()
            with self._lock:
                # 停下之后对外的状态必须是「没在压低」，托盘图标才能回到绿/灰
                self._sm.reset()
                self._vad.reset()
                self._last_applied = None
        except Exception:
            log.exception("stop() 兜底恢复失败")
        self._emit_event()

    def step(self, now: Optional[float] = None) -> tuple[State, float]:
        """做一次控制迭代并返回 (state, factor)。迭代内任何异常都被吞掉：恢复全部会话、复位状态机。"""
        now = self._clock() if now is None else float(now)
        try:
            with self._lock:
                self._iterate(now)
        except Exception:
            log.exception("控制迭代异常：已恢复全部会话并复位状态机")
            with self._lock:
                try:
                    self._restore_guarded()
                except Exception:
                    log.exception("异常后的兜底恢复也失败了")
                self._sm.reset()
                self._last_applied = None
        self._emit_event()
        return (self.state, self.factor)

    # -- 一次迭代 ---------------------------------------------------------

    def _iterate(self, now: float) -> None:
        if self._pending_cfg is not None:
            pending, self._pending_cfg = self._pending_cfg, None
            self._apply_reconfigure(pending)
            self._reconfigure_done.set()

        if self._cfg.trigger_mode == "mic_in_use":
            if self._next_capture_poll is None or now >= self._next_capture_poll:
                sessions = self._capture_enumerator()
                triggers = active_capture_triggers(sessions, self._cfg)
                self._active_capturers = tuple(s.name or f"pid:{s.pid}" for s in triggers)
                self._next_capture_poll = now + self.CAPTURE_POLL_INTERVAL_S
            voice = bool(self._active_capturers)
            self._vad.reset()
        else:
            self._active_capturers = ()
            rms, band_ratio, fresh, frame_id = self._read_features(now)
            if fresh:
                if frame_id != self._last_feature_id:
                    # 每个音频帧（30ms）只推进一次 VAD，控制循环（10ms）中间的拍沿用上次结果
                    self._last_feature_id = frame_id
                    # 短时平滑：压掉音节间 30ms 级别的瞬时掉档，又不拖慢起压
                    self._smooth_rms = (
                        rms if self._smooth_rms is None else self._smooth_rms + 0.5 * (rms - self._smooth_rms)
                    )
                    self._smooth_band = (
                        band_ratio
                        if self._smooth_band is None
                        else self._smooth_band + 0.5 * (band_ratio - self._smooth_band)
                    )
                    candidate = is_voice(self._smooth_rms, self._smooth_band, self._cfg, self._noise.floor)
                    # 只有非人声帧会明显抬高底噪；人声帧只允许极慢爬升
                    self._noise.update(voice_band_rms(rms, band_ratio), voice=candidate)
                    voice = self._vad.push(candidate)
                else:
                    voice = self._vad.voice
            else:
                voice = False
                self._vad.reset()
        self._voice = voice
        dt_ms = self._step_dt_ms(now)

        if not self._enabled:
            self._sm.reset()
            self._restore_guarded()
            self._last_applied = None
            return

        refreshed = False
        if self._next_refresh is None or now >= self._next_refresh:
            self._controller.refresh()
            self._next_refresh = now + self.REFRESH_INTERVAL_S
            refreshed = True

        state = self._sm.update(voice, dt_ms)
        factor = self._sm.factor
        back_to_idle = state is State.IDLE and self._last_applied is not None
        # 刚刷新过也要重新应用一次：HOLD 期间 factor 不变，但新出现 / 刚开始出声的会话得按当前 factor 压下去
        last_applied = 1.0 if self._last_applied is None else self._last_applied
        needs_apply = factor != last_applied or back_to_idle or (refreshed and factor < 1.0)
        if needs_apply:
            failed = self._controller.apply(factor)
            self._last_applied = None if state is State.IDLE else factor
            if failed:
                raise SessionWriteError("有会话写入音量失败")

    def _read_features(self, now: float) -> tuple[float, float, bool, Optional[int]]:
        with self._feat_lock:
            features = self._features
            frame_id = self._frame_id
        if features is None:
            return (0.0, 0.0, False, None)
        rms, band_ratio, ts = features
        return (rms, band_ratio, (now - ts) <= self.FEATURE_STALE_S, frame_id)

    def _step_dt_ms(self, now: float) -> float:
        last = self._last_step_time
        self._last_step_time = now
        if last is None:
            return 0.0
        # 线程卡顿后一步跳变会让音量瞬间掉到底，钳到 100ms
        return min(max(now - last, 0.0), self.MAX_STEP_S) * 1000.0

    def _restore_guarded(self) -> None:
        """在当前线程恢复全部缓存会话。真实 COM 会话要求本线程先初始化 COM。"""
        controller = self._controller
        if not controller.cached:
            return
        if self._uses_com:
            with com_apartment():
                controller.restore_all()
        else:
            controller.restore_all()

    # -- 配置切换（可能来自别的线程） --------------------------------------

    def _control_thread_active(self) -> bool:
        thread = self._control_thread
        return thread is not None and thread.is_alive() and thread is not threading.current_thread()

    def _request_reconfigure(self, new_cfg: Config) -> None:
        with self._lock:
            if not self._control_thread_active():
                self._apply_reconfigure(new_cfg)
                return
            self._pending_cfg = new_cfg
            done = self._reconfigure_done = threading.Event()
        if done.wait(timeout=1.0):
            return
        log.error("控制线程没能在 1 秒内响应配置切换，改在调用线程直接恢复音量")
        with self._lock:
            if done.is_set():
                return
            self._pending_cfg = None
            self._apply_reconfigure(new_cfg)

    def _apply_reconfigure(self, new_cfg: Config) -> None:
        """必须持有 _lock；恢复动作最好发生在控制线程（COM 归它所有）。"""
        self._pending_cfg = None
        try:
            self._restore_guarded()
        except Exception:
            log.exception("切换配置前恢复音量失败")
        self._cfg = new_cfg
        self._enabled = bool(new_cfg.enabled)
        self._controller.cfg = new_cfg
        self._sm = _new_state_machine(new_cfg)
        self._vad.reset()
        self._noise.reset()
        self._smooth_rms = None
        self._smooth_band = None
        self._last_feature_id = None
        self._last_applied = None
        self._next_refresh = None
        self._next_capture_poll = None
        self._active_capturers = ()
        self._last_event_key = None  # 强制下一次 _emit_event 通知界面（例如暂停后图标要变灰）

    # -- 事件 ------------------------------------------------------------

    def _emit_event(self) -> None:
        if self._on_event is None:
            return
        with self._lock:
            key = (self._sm.state, round(self._sm.factor, 9), self._capture_error is None, self._enabled)
            if key == self._last_event_key:
                return
            self._last_event_key = key
            features = self._features
            rms = features[0] if features else 0.0
            band_ratio = features[1] if features else 0.0
            event = (self._sm.state, self._sm.factor, self._voice, rms, band_ratio)
        try:
            self._on_event(*event)
        except Exception:
            log.exception("on_event 回调异常")

    # -- 线程主体 ---------------------------------------------------------

    def _control_loop(self) -> None:
        com_ready = False
        log.info("控制线程启动")
        try:
            if self._uses_com:
                load_comtypes().CoInitialize()
                com_ready = True
            self._last_step_time = None
            while not self._stop_event.is_set():
                started = self._clock()
                try:
                    self.step()
                except Exception:
                    log.exception("控制迭代抛出了未预期的异常")
                remaining = self.TICK_MS / 1000.0 - (self._clock() - started)
                if remaining > 0:
                    self._stop_event.wait(remaining)
        except Exception:
            log.exception("控制线程异常退出")
        finally:
            try:
                # 趁 COM 在本线程仍然有效：先恢复音量，再丢掉所有 COM 指针
                self._controller.restore_all()
                self._controller.clear()
            except Exception:
                log.exception("控制线程退出前恢复音量失败")
            finally:
                if com_ready:
                    try:
                        load_comtypes().CoUninitialize()
                    except Exception:
                        log.exception("CoUninitialize 失败")
                log.info("控制线程退出")

    def _capture_loop(self) -> None:
        log.info("采集线程启动")
        next_try: Optional[float] = None
        sd: Any = None
        while not self._stop_event.is_set():
            if self.cfg.trigger_mode != "always_vad":
                self._set_capture_error(None)
                self._stop_event.wait(0.25)
                continue
            if sd is None:
                try:
                    sd = load_sounddevice()
                except Exception as exc:
                    self._set_capture_error(f"无法加载 sounddevice：{exc}")
                    log.error("采集线程退出：%s", exc)
                    return
            now = self._clock()
            if next_try is not None and now < next_try:
                self._stop_event.wait(min(0.25, next_try - now))
                continue
            stream = None
            try:
                with self._feat_lock:
                    self._last_frame_ts = self._clock()
                    self._callback_error = None
                fallback_notes: list[str] = []
                stream, device = open_input_stream(sd, callback=self._audio_callback, notes=fallback_notes)
                stream.start()
                self._set_capture_error(None)
                for note in fallback_notes:
                    log.warning("首选麦克风设备不可用，已退到下一候选：%s", note)
                log.info(
                    "麦克风已打开：[%s] %s (index %d)，16kHz 单声道，每帧 %d 点",
                    device["hostapi_name"], device["name"], device["index"], FRAME_SIZE,
                )
                self._watch_stream()
            except Exception as exc:
                self._set_capture_error(str(exc) or repr(exc))
                log.warning("麦克风打不开或数据中断，%.0f 秒后重试：%s", self.MIC_RETRY_S, exc)
            finally:
                if stream is not None:
                    _close_quietly(stream)
            if self.cfg.trigger_mode == "always_vad":
                next_try = self._clock() + self.MIC_RETRY_S
            else:
                next_try = None
        log.info("采集线程退出")

    def _watch_stream(self) -> None:
        """流打开后守着它：停止信号到来或切回 mic_in_use 就返回；长时间没有数据就抛错触发重开。"""
        while not self._stop_event.wait(0.5):
            if self.cfg.trigger_mode != "always_vad":
                return
            with self._feat_lock:
                last_frame = self._last_frame_ts
                callback_error = self._callback_error
            if callback_error is not None:
                raise RuntimeError(f"音频帧处理失败：{callback_error}")
            if last_frame is not None and self._clock() - last_frame > self.MIC_WATCHDOG_S:
                raise RuntimeError(
                    f"麦克风已 {self._clock() - last_frame:.1f} 秒没有送来数据（设备可能被拔出或被独占）"
                )

    def _audio_callback(self, indata: Any, frames: int, time_info: Any, status: Any) -> None:
        """PortAudio 回调线程：只算特征并存结果，绝不碰 COM；异常全部吞掉。"""
        try:
            rms, band_ratio = frame_features(indata[:, 0])
        except Exception as exc:
            with self._feat_lock:
                self._callback_error = repr(exc)
            return
        self.push_features(rms, band_ratio)

    def _set_capture_error(self, text: Optional[str]) -> None:
        with self._lock:
            if self._capture_error == text:
                return
            self._capture_error = text
        if text:
            log.warning("麦克风不可用：%s", text)
        else:
            log.info("麦克风已恢复")
        self._emit_event()


# ---------------------------------------------------------------------------
# 退出恢复
# ---------------------------------------------------------------------------


@dataclasses.dataclass(frozen=True)
class RestoreHandle:
    """register_restore 的返回值：持有注册进去的回调，方便测试直接调用，也能 unregister 还原。"""

    engine: "DuckEngine"
    atexit_callback: Callable[[], None]
    signal_handler: Callable[[int, Any], None]
    previous_handlers: dict[int, Any]

    def unregister(self) -> None:
        atexit.unregister(self.atexit_callback)
        for sig, previous in self.previous_handlers.items():
            try:
                signal.signal(sig, previous)
            except (ValueError, OSError, RuntimeError):
                pass


def register_restore(engine: "DuckEngine") -> RestoreHandle:
    """保证进程退出时恢复音量：atexit + SIGINT / SIGTERM 都调用幂等的 engine.stop()。"""
    previous: dict[int, Any] = {}

    def on_signal(signum: int, frame: Any) -> None:
        # 信号处理函数跑在主线程。先把音量恢复做掉，再按默认语义继续（Ctrl+C -> KeyboardInterrupt）
        try:
            engine.stop()
        except Exception:
            log.exception("信号处理中恢复音量失败")
        if signum == signal.SIGINT:
            raise KeyboardInterrupt
        raise SystemExit(128 + signum)

    handle = RestoreHandle(engine, engine.stop, on_signal, previous)
    atexit.register(engine.stop)
    if threading.current_thread() is threading.main_thread():
        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                previous[sig] = signal.signal(sig, on_signal)
            except (ValueError, OSError, RuntimeError):
                pass
    return handle
