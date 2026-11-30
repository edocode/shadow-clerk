# macOS setup

[日本語](macos-setup.ja.md)

This guide covers the macOS-specific parts of setting up shadow-clerk, which transcribes both **your voice (microphone)** and **the other participants (the meeting app's audio)**. Installing shadow-clerk itself is step 2 of [Setup](../README.md#setup) in the README; this guide tells you when to go there and come back.

## How it works

macOS has no way to record what other apps play. You install **BlackHole**, a virtual audio device, and send the Mac's sound to both your earphones (or speakers) and BlackHole. shadow-clerk records BlackHole as the other participants' voices. Any other virtual driver works too if you set `monitor_device` to its name.

```mermaid
flowchart LR
    App[Meeting app] --> MO[Multi-Output Device]
    MO --> EAR[Earphones / speakers<br/>what you hear]
    MO --> BH[BlackHole 2ch]
    BH -->|their voices| SC[shadow-clerk]
    MIC[Mac microphone] -->|your voice| SC
```

A Multi-Output Device is a macOS feature that plays the same sound on several devices at once.

The screenshots below are from a Mac set to Japanese; the English labels are given in the text.

## 1. Before you install

### Install the software

Run these in Terminal, one at a time:

```bash
# 1. git (Command Line Tools). Choose "Install" in the dialog
xcode-select --install

# 2. Homebrew. Asks for your login password
/bin/bash -c "$(curl -fsSL https://raw.githubusercontent.com/Homebrew/install/HEAD/install.sh)"
#    Then run the two commands it prints under "Next steps"

# 3. uv and Python (the bundled Python 3.9 is too old)
curl -LsSf https://astral.sh/uv/install.sh | sh
#    Open a new Terminal window here
uv python install 3.13

# 4. BlackHole. Asks for your password
brew install blackhole-2ch

# 5. Restart Core Audio so BlackHole shows up (sound cuts out for a moment)
sudo killall coreaudiod
```

No system package is needed for shadow-clerk itself: the `sounddevice` wheel ships PortAudio.

### Create a Multi-Output Device

1. Open **Audio MIDI Setup**. It is a separate app in **Applications → Utilities**, not a pane of System Settings (or type "Audio MIDI" in Spotlight)
2. Check that **BlackHole 2ch** is in the list on the left, then click **+** at the bottom left (①) → **Create Multi-Output Device**

![The + button at the bottom left of Audio MIDI Setup](images/macos_01_audio_midi.png)

3. Select the new **Multi-Output Device** (①) and set up the right side:

![Multi-Output Device set up for the built-in speakers](images/macos_02_multi_output_speakers.png)

| # | Setting |
|---|---------|
| ② | In the **Use** column, tick **BlackHole 2ch** and **MacBook Air Speakers** |
| ③ | Set **Primary Device** to the speakers (the device you listen on) |
| ④ | Tick **Drift Correction** for **BlackHole 2ch** (the primary device's box is greyed out) |

### Choose the output and input

In the list on the left of Audio MIDI Setup, right-click:

- **Multi-Output Device** → **Use This Device For Sound Output**
- **MacBook Air Microphone** → **Use This Device For Sound Input**

Right after BlackHole is installed, macOS may **switch the input to BlackHole**. If it stays there, shadow-clerk cannot record your voice (the log warns that a monitor device was chosen as the microphone).

When it is right, the speaker icon sits next to **Multi-Output Device** and the microphone icon next to **MacBook Air Microphone** in the list.

The **volume keys do not work** while a Multi-Output Device is the output. Set the volume per device in Audio MIDI Setup.

### Using earphones

**Earphones (or headphones) are recommended** for meetings. With speakers, the microphone picks up the other participants and their words also appear under your own name.

When you plug in earphones, macOS **switches the output to them directly**. Sound no longer goes through the Multi-Output Device, BlackHole gets nothing, and the other participants stop being transcribed. Add the earphones to the Multi-Output Device and select it again:

![Multi-Output Device set up for earphones](images/macos_03_multi_output_headphones.png)

| # | Setting |
|---|---------|
| ① | In **Use**, tick **BlackHole 2ch** and **External Headphones**. **Untick the speakers**, or sound also comes out of them |
| ② | Set **Primary Device** to **External Headphones** |
| ③ | Tick **Drift Correction** for **BlackHole 2ch** |
| ④ | Right-click the Multi-Output Device → **Use This Device For Sound Output**. The speaker icon moves to this row |

**Every time you plug or unplug the earphones, macOS switches the output.** Afterwards, pick **Multi-Output Device** again from the sound icon in the menu bar (or Control Center).

If you switch between speakers and earphones often, create two Multi-Output Devices ("Speakers + BlackHole" and "Earphones + BlackHole"). Double-click a name to rename it.

Next, install shadow-clerk: [README → 2. Install](../README.md#linux-and-macos). Whisper runs on the CPU.

## 2. After installing

Check the devices:

```bash
clerk-daemon --list-devices
```

When the last line reads `[Auto-detect] sounddevice monitor: device #<number>`, BlackHole is ready to be used for the other participants.

Add this line to `~/.local/share/shadow-clerk/config.yaml` (the data directory is the same as on Linux). Mac keyboards have no `f23` or Menu key for the default Push-to-Talk setting:

```yaml
voice_command_key: alt_r   # right Option key; another modifier, f13–f20, or null to disable Push-to-Talk
```

Start the daemon and open the dashboard at <http://localhost:8765>:

```bash
clerk-daemon
```

macOS asks for these permissions the first time (**System Settings → Privacy & Security**):

| Permission | When it is needed |
|------------|-------------------|
| Microphone | Always (grant it to the terminal you start from) |
| Accessibility, Input Monitoring | Push-to-Talk |
| Screen Recording | Whole-screen screenshots from the browser extension |

## 3. Feature-specific settings

### Let Claude join the meeting

This sends Claude's voice in "Talk with Claude" to the other participants too. The meeting app uses the virtual device **BlackHole 16ch** as its microphone, and both your microphone and Claude's voice are played into it. macOS adds up the sound that several apps play to the same output device, so the other participants hear both.

1. Install BlackHole 16ch and LadioCast, a free App Store app that sends your microphone to another device.

   ```bash
   brew install blackhole-16ch
   sudo killall coreaudiod   # load the new device
   ```

   With two BlackHole devices, auto-detection may pick the wrong one for the other participants, so name it in `config.yaml` and restart clerk-daemon:

   ```yaml
   monitor_device: BlackHole 2ch
   ```

2. In LadioCast, set **Input 1** to **MacBook Air Microphone** and **Output Main** to **BlackHole 16ch**. Make sure the **Main** button of Input 1 is lit. Keep LadioCast open during the meeting.

   ![LadioCast with Input 1 on the microphone and Output Main on BlackHole 16ch (Japanese UI)](images/macos_04_ladiocast.png)
3. In the meeting app, set the microphone to **BlackHole 16ch**. Leave the speaker on the **Multi-Output Device**.
4. On the dashboard, open **Talk with Claude**, pick **BlackHole 16ch** under **Send Claude's voice to**, and start.

Claude's voice plays to BlackHole 16ch and to the output you listen to (`talk_output_devices`, or the system output when empty). The other participants are still transcribed as `[相手]`, and Claude reads those lines to follow them. While someone is talking, Claude waits until they finish.

- **Do not pick BlackHole 2ch**: it only carries the other participants. Claude's voice played there does not reach them.
- **Keep the system input on MacBook Air Microphone**: if it is BlackHole 16ch, Claude's voice is transcribed as `[自分]`.
- **Muting stops Claude too**: if you mute yourself in the meeting app, Claude is muted as well, because both go through the same input.

### Other notes

- **Docker**: not supported (the image expects a Linux PulseAudio socket).

## Troubleshooting

| Symptom | Cause and fix |
|---------|---------------|
| The other participants are not transcribed | The output is not the Multi-Output Device (plugging in earphones switched it). Pick **Multi-Output Device** again in the menu bar |
| Your own voice is not transcribed | The input is BlackHole. Make **MacBook Air Microphone** the input |
| The other participants also appear under your name | The microphone hears the speakers. Use earphones and remove the speakers from the Multi-Output Device |
| BlackHole is missing from `--list-devices` | Run `sudo killall coreaudiod` or restart the Mac |
| The volume keys do nothing | A Multi-Output Device limitation. Adjust each device in Audio MIDI Setup |
| The others hear Claude but not you | LadioCast is not running, or the **Main** button of Input 1 is off |
| The log says `voice_command_key 'f23'` cannot be resolved | Set `voice_command_key` to `alt_r` or `null` in `config.yaml` |

To check the current output and input from Terminal: `Default Output Device: Yes` should be on **Multi-Output Device** and `Default Input Device: Yes` on the **microphone**.

```bash
system_profiler SPAudioDataType | grep -E ":$|Default (Output|Input) Device"
```
