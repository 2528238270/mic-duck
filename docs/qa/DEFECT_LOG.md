# 缺陷台账 — mic-duck

编号规则：`MICDUCK-序号`。状态取值：待修 / 已修待复验 / 已闭环 / 不修（写明原因）。

| 编号 | 发现时间 | 现象 | 根因 | 优先级 | 状态 | 用例 |
|---|---|---|---|---|---|---|
| MICDUCK-001 | 2026-12-23 22:36 | `config.json` 里 `music_processes` 或 `exclude_processes` 写成非列表值时，程序不报错，但不再压低任何会话 | `Config.load` 回退默认值时取的是 `field.default`。这两个字段用 `default_factory` 定义，`field.default` 是 dataclasses 的占位对象 `MISSING`。`should_control` 迭代它时抛 `TypeError`，被 `VolumeController.apply` 当成「读会话失败」丢弃 | P2：配置写错才触发，后果是功能静默失效 | 已闭环（回退默认值改为调用 `field.default_factory()`） | `tests/test_ducking.py::test_config_invalid_values_fall_back_to_defaults_with_warnings` |
| MICDUCK-002 | 2026-12-23 22:39 | `main.py --check` 显示「实际会用的设备 index 14」（WASAPI），实际用的是 MME 设备，失败原因没有打印 | WASAPI 共享模式不接受与设备混音格式不同的采样率。本机以 16kHz 打开 WASAPI 输入一律报 `Invalid sample rate`。代码静默退到下一个候选，但 `--check` 只在全部失败时才报原因 | P3：功能可用（靠 MME 备用），信息误导 | 已闭环（WASAPI 打开时设 `WasapiSettings(auto_convert=True)`，候选失败原因经 `notes` 逐条打印） | `tests/test_ducking.py::test_pick_input_device_prefers_wasapi_then_system_default` |
| MICDUCK-003 | 2026-12-26 12:19 | 用户反馈「效果不够，看起来没生效」；12-26 12:11–12:16 运行约 2 分钟只在 12:13:19 压低一次、3 秒后就恢复 | 判人声用固定绝对阈值（默认 0.015，用户已调到最高灵敏度 0.008）；本机 Realtek 麦实测底噪约 0.0017、空闲峰值 0.007，说话电平常在 0.005~0.01，多数帧卡在门槛下；且只看单帧 30ms，音节间瞬时掉档就丢帧 | P1：功能基本失效 | 已修待复验（改为底噪自适应门槛 + 30ms 短时平滑；默认阈值 0.003，托盘档位 高0.002/中0.003/低0.006；出厂 config.json 恢复 duck_ratio=0.25） | `tests/test_ducking.py::test_quiet_speech_above_ambient_triggers_ducking_with_default_config`、`::test_noisy_microphone_does_not_false_trigger_on_background_noise`、`::test_continuous_long_speech_keeps_ducking` |
| MICDUCK-004 | 2026-12-26 12:24 | 单帧人声就能触发压低，VAD 的「连续 2 帧」瞬态抑制实际失效 | 控制循环每 10ms 一拍，音频帧每 30ms 一帧；每拍都拿同一帧特征重复 push VAD，一帧被算成 3 帧 | P2：敲击等单帧瞬态可能误压低 | 已修（引擎按音频帧序号去重，每个新帧只推进一次 VAD，控制拍沿用上次结果） | `tests/test_ducking.py::test_vad_only_advances_once_per_new_audio_frame` |
| MICDUCK-005 | 2026-12-26 18:52 | 用户反馈「语音说话音乐没变小」；实测本机 Realtek 麦低频（0–300Hz）占 82.4% 抬高全频自适应门槛，且 `pythonw.exe` 异常退出无日志 | ① 全频 RMS 喂给 `NoiseFloorTracker` 与 `is_voice()`，低频嗡声把空闲底噪推到 0.0025–0.0034、门槛推到 0.005–0.0068；② `setup_logging()` 未注册 `sys.excepthook` / `threading.excepthook` | P1：轻声说话不触发且后台静默退出难排查 | 已修待复验（新增 `voice_band_rms()` 仅用 300–3400Hz 能量参与门槛与底噪跟踪；补充未捕获异常日志钩子） | `tests/test_ducking.py::test_low_frequency_hum_does_not_inflate_noise_floor_or_block_speech` |

## 经验

- **dataclass 字段带 `default_factory` 时，取默认值要调工厂。** `field.default` 在这种字段上是 `MISSING`。凡是「回退到默认值」的逻辑都要按字段类型取默认值，并用一条「非法值 → 回退」的用例锁住。
- **多候选回退必须打印每个候选的结果。** 只要代码里有「A 不行就试 B」，自检输出和日志就要逐个写明 A 为什么不行，否则排障时看到的「会用的设备」是错的。
- **麦克风增益千差万别，人声门槛必须相对底噪。** 固定绝对 RMS 阈值在低增益麦上会静默失效；底噪跟踪要「非人声帧快升、人声帧极慢升、向下快降」，再用环境录音回放确认高底噪麦（摄像头麦空闲 0.01）不误触发。
- **定时控制循环读异步音频特征时要按帧去重。** 控制拍比音频帧快时，重复消费同一帧会让「连续 N 帧」类判据退化成单帧。
