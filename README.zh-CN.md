# MicDuck

[English](README.md) | 简体中文

Windows 轻量系统托盘工具：当你**使用麦克风或开口说话**时，自动平滑压低音乐软件音量；结束后自动精确恢复原音量。

## 为什么做 MicDuck（困扰的场景）

- **戴耳机听歌时说话很吵**：戴着耳机写代码、办公或听歌时，一旦要用语音输入（AI 编程助手语音对话、微信语音、语音输入法、临时语音沟通），耳机里的音乐声会直接盖住自己的说话节奏，很吵也很容易打断思路。每次都要切到音乐软件手动暂停、说完再点播放，非常繁琐。
- **既要自动压低，又不能跟唱误触发**：
  - Windows 自带的「通信时降低音量」只认少数会议软件，对 AI 语音输入、录屏、浏览器语音等场景基本失效。
  - 纯靠麦克风持续听人声，又容易在戴耳机跟着歌曲哼唱/跟唱时把音乐压低。
- **MicDuck 的解法**：直接基于 Windows Core Audio / WASAPI 会话控制，按进程精准压低音量，且退出或异常时必定恢复原音量（绝不让音乐卡死在低音量）。默认采用**被动占麦模式**：只有你真正点了语音按钮、有软件激活麦克风时才压低；跟唱零误触发。

## 两种触发方式

可在托盘右键菜单「触发方式」或配置文件 `trigger_mode` 中随时切换，无需重启：

| 模式 | 配置值 | 原理 | 适用场景 |
|---|---|---|---|
| **被动（默认）** | `mic_in_use` | 枚举 Windows WASAPI `eCapture` 录音会话，仅在其他软件真正激活麦克风时压低；MicDuck 自身**不打开麦克风** | AI 语音输入、语音消息、临时开麦；戴耳机跟唱零误触发 |
| **主动** | `always_vad` | 持续采集麦克风并做 `300–3400Hz` 人声频段检测（带底噪自适应门槛，抗低频嗡声） | 不开任何语音软件，纯靠开口说话压低背景音乐 |

## 快速开始

### 方式一：下载 Release 可执行文件（推荐）

1. 前往 [Releases](../../releases) 下载最新的 `MicDuck-win64.zip`。
2. 解压后双击 `MicDuck.exe`，右下角系统托盘会出现绿色圆点图标。
3. 打开音乐软件（如网易云音乐、QQ 音乐、Spotify 等），再点任何语音输入按钮测试效果。

### 方式二：从源码运行

要求：Windows 10/11、Python 3.11+。

```powershell
python -m venv .venv
.venv\Scripts\python.exe -m pip install -r requirements.txt
.venv\Scripts\python.exe main.py
```

也可以：
- 双击 `start_mic_duck.vbs`：后台无控制台窗口启动
- 双击 `run_console.bat`：在终端打印实时状态，方便调试

### 设置开机自启

按 `Win + R` 输入 `shell:startup` 回车，把 `MicDuck.exe` 或 `start_mic_duck.vbs` 的快捷方式放进打开的文件夹即可。

## 托盘图标与菜单

| 图标颜色 | 状态 |
|---|---|
| 绿色 | 监听中 / 等待触发 |
| 橙色 | 压低中 / 保持压低 / 恢复中 |
| 灰色 | 已暂停或麦克风不可用 |

右键托盘图标可操作：
- **启用（说话时自动压低）**：快速暂停 / 恢复
- **模式**：仅音乐软件（`music_only`）/ 全部音频（`all_audio`）
- **触发方式**：仅在软件用麦时（推荐，`mic_in_use`）/ 始终监听人声（`always_vad`）
- **灵敏度**：高（`0.002`）/ 中（`0.003`）/ 低（`0.006`）（仅 `always_vad` 生效）
- **压低比例**：压到 `15%` / `25%` / `40%`
- **打开配置文件** / **重新加载配置** / **退出**

## 配置说明

配置文件加载优先级：`--config PATH` > 环境变量 `MIC_DUCK_CONFIG` > `config.local.json`（若存在）> `config.json`。

建议将个人定制写入 `config.local.json`（已在 `.gitignore` 中忽略），避免污染仓库默认配置 `config.json`。

| 字段 | 默认值 | 说明 |
|---|---|---|
| `enabled` | `true` | 是否启用自动压低 |
| `trigger_mode` | `"mic_in_use"` | `"mic_in_use"`（仅软件用麦时）或 `"always_vad"`（始终监听人声） |
| `mode` | `"music_only"` | `"music_only"`（仅压低名单内软件）或 `"all_audio"`（压低所有活跃音频） |
| `duck_ratio` | `0.25` | 压低时保留的原音量比例（如 `0.25` = 原音量的 25%） |
| `attack_ms` | `120` | 压低过渡时长（毫秒） |
| `release_delay_ms` | `1500` | 释放麦克风 / 停止说话后的保持时长（毫秒） |
| `release_ms` | `600` | 恢复原音量的过渡时长（毫秒） |
| `rms_threshold` | `0.003` | `always_vad` 模式下的最低人声频段 RMS 门槛 |
| `voice_band_ratio_min` | `0.35` | `always_vad` 模式下的 `300–3400Hz` 人声频段能量占比门槛 |
| `music_processes` | 常见音乐软件与浏览器 | `music_only` 模式下会被压低的进程名列表 |
| `exclude_processes` | 常见通讯/会议软件 | 永远不压低的进程名列表（优先级最高） |
| `ignore_capture_processes` | `[]` | `mic_in_use` 模式下忽略的常驻占麦进程名列表。例如某些后台语音工具（如 `"hex.exe"`）会长期保持录音会话激活，可将其加入此列表避免误触发 |

## 自检与排查

```powershell
# 检测麦克风、生效配置、输出会话与当前麦克风占用会话
.venv\Scripts\python.exe main.py --check

# 控制台实时输出状态
.venv\Scripts\python.exe main.py --console
```

如果 `mic_in_use` 模式下音乐一直处于被压低状态，运行 `--check` 查看「当前麦克风占用会话」里哪个进程是 `active` / `触发`；如果是后台常驻工具，把它加进 `config.local.json` 的 `ignore_capture_processes` 即可。

## 测试与质量保障

本项目包含 **54 项自动化单元测试**（无硬件依赖，CI 可直接运行），覆盖：
- `frame_features` / `voice_band_rms` 人声频段分离与抗低频底噪
- `NoiseFloorTracker` 自适应底噪与 `VoiceActivityDetector` 连续帧瞬态抑制
- `DuckingStateMachine` 压低 / 保持 / 恢复状态机与边界条件
- `VolumeController` 进程过滤、原音量精确缓存与恢复、会话异常隔离
- `active_capture_triggers` 与 `mic_in_use` 占麦触发、流自动开关
- 配置校验与非法值回退、单实例互斥体、退出信号恢复
- 托盘菜单、图标渲染与控制台状态输出

```powershell
.venv\Scripts\python.exe -m pytest -q
```

## 许可证

[MIT](LICENSE)
