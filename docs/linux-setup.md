# Linux setup

[日本語](linux-setup.ja.md)

This guide covers the Linux-specific parts of setting up shadow-clerk, which transcribes both **your voice (microphone)** and **the other participants (the meeting app's audio)**. Installing shadow-clerk itself is step 2 of [Setup](../README.md#setup) in the README; this guide tells you when to go there and come back.

## How it works

PipeWire and PulseAudio give every output device a **monitor** source that carries what is being played, so the other participants can be recorded without a virtual device.

```mermaid
flowchart LR
    App[Meeting app] --> OUT[Output device<br/>headset / speakers]
    OUT -->|monitor source| SC[shadow-clerk]
    MIC[Microphone] -->|your voice| SC
```

## 1. Before you install

**Using Docker?** You only need Docker itself and a running PipeWire or PulseAudio, so skip the rest of this step: the image brings Python and PortAudio and records through the host's PulseAudio socket. See [README → Docker (Linux)](../README.md#docker-linux).

Install PortAudio (the `sounddevice` package needs it) and uv. On Debian/Ubuntu:

```bash
sudo apt install libportaudio2 portaudio19-dev git
curl -LsSf https://astral.sh/uv/install.sh | sh
```

On other distributions install the PortAudio package (`portaudio` on Fedora and Arch). `git` is only needed for the ReazonSpeech k2 package. The uv installer adds `~/.local/bin` to `PATH`; open a new terminal before running `uv`.

Check that PipeWire (`wpctl status`) or PulseAudio (`pactl info`) is running. Either works; PipeWire is the primary development target.

Next, install shadow-clerk: [README → 2. Install](../README.md#linux-and-macos).

## 2. After installing

Check the devices:

```bash
clerk-daemon --list-devices
```

The `[Auto-detect]` line names the monitor used for the other participants; the microphone follows the system default input. To pick others, choose them on the dashboard or set `mic_device` / `monitor_device` (see [Audio device selection](../README.md#audio-device-selection)).

**Push-to-Talk** reads the keyboard through evdev (it also works on Wayland), which needs read access to `/dev/input`:

```bash
sudo usermod -aG input $USER   # then log out and back in
```

Without it, the log says `evdev: キーボードデバイスが見つかりません`. The default key `f23` is meant for a keyboard remapper such as xremap mapping the Menu key to F23. Without one, set `voice_command_key` in `config.yaml` to `menu`, `ctrl_r`, `alt_r` or another key from [Voice commands](../README.md#push-to-talk-recommended), or `null` to turn it off.

## 3. Feature-specific settings

### Let Claude join the meeting

This sends Claude's voice in "Talk with Claude" to the other participants too. It needs `pw-dump`, `pw-link` and `pw-cat` (PipeWire); nothing else to install.

In the **Talk with Claude** dialog, pick the meeting app under **Send Claude's voice to**. Join the meeting first: only apps recording audio right now are listed (reload with ↻). shadow-clerk plays the speech through a named PipeWire stream and links it into that app's microphone input with `pw-link`, so the other participants hear Claude mixed with your microphone, and you still hear it in your headset.

- If the app reopens its microphone, the link is restored automatically.
- **Muting stops Claude too**: muting yourself in the meeting app mutes Claude as well, because the voice goes into the same input.
- With a route set, speech plays to PipeWire's default output and `talk_output_devices` is not used.

## Troubleshooting

| Symptom | Cause and fix |
|---------|---------------|
| `PortAudio library not found` | `libportaudio2` is not installed |
| `PulseAudio_Initialize: Can't connect to server` | The PulseAudio-compatible service crashed. On PipeWire: `systemctl --user restart pipewire-pulse` |
| The other participants are not transcribed | Check the output device in `wpctl status` (or `.monitor` sources in `pactl list short sources`) and pick its monitor under **Speaker (monitor)** in the dashboard settings |
| Push-to-Talk does nothing | Your user is not in the `input` group, or `voice_command_key` names a key your keyboard does not have |
| No app under "Send Claude's voice to" | The meeting app has not opened its microphone yet. Join the meeting (unmuted once) and reload with ↻ |

Commands to see what the system has:

```bash
clerk-daemon --list-devices     # devices shadow-clerk sees
wpctl status                    # PipeWire: sinks (outputs) and sources
pactl list short sources        # PulseAudio: sources; monitors end in .monitor
dpkg -l | grep portaudio        # Debian/Ubuntu: is PortAudio installed
```
