# MicDuck

English | [简体中文](README.zh-CN.md)

A lightweight Windows system-tray utility that smoothly ducks your music volume whenever **an app uses your microphone or you start speaking**, and restores the exact original volume when you finish.

## Why MicDuck?

- **Talking while wearing headphones is distracting**: When you listen to music with headphones while coding or working, switching to voice input (AI coding assistants, voice messages, dictation tools, quick voice calls) is noisy—the music competes with your own voice and breaks your flow. Manually pausing and resuming music every time gets old fast.
- **Auto-duck without false triggers when singing along**:
  - Windows' built-in "reduce volume during communications" only recognizes a handful of meeting apps and ignores AI dictation, browsers, and recording tools.
  - Pure always-on voice detection easily triggers by mistake when you hum or sing along with a song.
- **MicDuck's approach**: Built directly on Windows Core Audio / WASAPI sessions, it ducks specific apps smoothly and guarantees restoring exact original volumes on exit or error (never leaving your music stuck at low volume). By default it uses **passive mic-in-use mode**: it only ducks when another app actively opens a capture session—zero false triggers while singing along.

## Two Trigger Modes

Switch anytime from the tray menu (**触发方式 / Trigger Mode**) or `trigger_mode` in your config—no restart required:

| Mode | Config Value | How It Works | Best For |
|---|---|---|---|
| **Passive (Default)** | `mic_in_use` | Enumerates Windows WASAPI `eCapture` sessions and ducks only when another app actively uses the microphone. MicDuck itself **never opens the mic**. | AI voice input, voice messages, dictation; zero false triggers when singing along |
| **Active** | `always_vad` | Monitors the microphone with `300–3400Hz` voice-band detection and an adaptive noise floor (resistant to low-frequency hum). | Hands-free ducking whenever you speak, even without a voice app open |

## Quick Start

### Option 1: Download Release Executable (Recommended)

1. Download the latest `MicDuck-win64.zip` from [Releases](../../releases).
2. Extract and run `MicDuck.exe`. A green dot icon will appear in the Windows system tray.
3. Play music (Spotify, Apple Music, QQ Music, NetEase Cloud Music, etc.) and trigger any voice input button to test.

### Option 2: Run from Source

Requirements: Windows 10/11 and Python 3.11+.

```powershell
python -m venv .venv
.venv\Scripts\python.exe -m pip install -r requirements.txt
.venv\Scripts\python.exe main.py
```

Convenience launchers:
- `start_mic_duck.vbs`: Starts silently in the background (no console window)
- `run_console.bat`: Prints live status lines in a terminal for debugging

### Start with Windows

Press `Win + R`, enter `shell:startup`, and drop a shortcut to `MicDuck.exe` or `start_mic_duck.vbs` into the folder.

## Tray Icon & Menu

| Icon Color | State |
|---|---|
| Green | Listening / idle |
| Orange | Ducking / holding / releasing |
| Gray | Paused or microphone unavailable |

Right-click the tray icon to:
- Enable / pause automatic ducking
- Switch **Mode**: Music apps only (`music_only`) / All active audio (`all_audio`)
- Switch **Trigger Mode**: Mic in use (`mic_in_use`, recommended) / Always listen for voice (`always_vad`)
- Pick **Sensitivity** (`0.002` / `0.003` / `0.006`, applies to `always_vad`)
- Pick **Duck Ratio** (`15%` / `25%` / `40%` of original volume)
- Open config file, reload config, or exit

## Configuration

Load precedence: `--config PATH` > `MIC_DUCK_CONFIG` env var > `config.local.json` (if present) > `config.json`.

Put personal overrides in `config.local.json` (gitignored) to keep the default `config.json` clean.

| Key | Default | Description |
|---|---|---|
| `enabled` | `true` | Enable or pause automatic ducking |
| `trigger_mode` | `"mic_in_use"` | `"mic_in_use"` (app using mic) or `"always_vad"` (continuous voice detection) |
| `mode` | `"music_only"` | `"music_only"` (listed players only) or `"all_audio"` (all active sessions) |
| `duck_ratio` | `0.25` | Fraction of original volume kept while ducked (`0.25` = 25%) |
| `attack_ms` | `120` | Fade-down duration in milliseconds |
| `release_delay_ms` | `1500` | Hold duration after mic release / silence (ms) |
| `release_ms` | `600` | Fade-up duration in milliseconds |
| `rms_threshold` | `0.003` | Minimum voice-band RMS threshold (`always_vad` only) |
| `voice_band_ratio_min` | `0.35` | Minimum `300–3400Hz` energy ratio (`always_vad` only) |
| `music_processes` | Common music players & browsers | Process names targeted in `music_only` mode |
| `exclude_processes` | Common chat/meeting apps | Process names never ducked (highest priority) |
| `ignore_capture_processes` | `[]` | Always-on capture apps ignored in `mic_in_use` mode (e.g., `"hex.exe"`) |

## Diagnostics & Troubleshooting

```powershell
# Inspect microphone, active config, output sessions, and mic capture sessions
.venv\Scripts\python.exe main.py --check

# Print live engine status in the terminal
.venv\Scripts\python.exe main.py --console
```

If music stays ducked in `mic_in_use` mode, run `--check` and look under the capture sessions list to see which process is `active`. Add any background helper app to `ignore_capture_processes` in `config.local.json`.

## Testing

MicDuck includes **54 automated unit tests** (no audio hardware required, CI-friendly) covering:
- `frame_features` / `voice_band_rms` voice-band separation and low-frequency hum rejection
- `NoiseFloorTracker` adaptive noise floor and `VoiceActivityDetector` transient suppression
- `DuckingStateMachine` attack / hold / release transitions and edge cases
- `VolumeController` process filtering, exact volume caching/restoration, and session fault isolation
- `active_capture_triggers` and `mic_in_use` mode with automatic mic stream switching
- Config validation/fallback, single-instance mutex, exit signal restoration
- Tray menu, icon rendering, and console status formatting

```powershell
.venv\Scripts\python.exe -m pytest -q
```

## License

[MIT](LICENSE)
