# Windows setup

[日本語](windows-setup.ja.md)

This guide sets up shadow-clerk on Windows so it transcribes both **your voice (microphone)** and **the other participants (the meeting app's audio, via WASAPI loopback)**, and optionally lets Claude join the meeting through a virtual audio cable.

## How it works

Windows can record what another app plays through **WASAPI loopback** on the default playback device, so — unlike macOS — no virtual device is needed just to hear the other participants.

```mermaid
flowchart LR
    App[Meeting app] --> OUT[Default playback device<br/>headset / speakers]
    OUT -->|WASAPI loopback| SC[shadow-clerk]
    MIC[Microphone] -->|your voice| SC
```

Sending Claude's voice back into the meeting is optional and needs a virtual audio cable such as [VB-CABLE](https://vb-audio.com/Cable/) — see [Optional: let Claude join the meeting](#optional-let-claude-join-the-meeting) below.

## Step 1: Install the prerequisites

A fresh Windows install has neither `uv` nor `git`. Run every command below in **PowerShell** (press the Windows key, type `powershell`, choose **Windows PowerShell**; no administrator rights are needed):

```powershell
winget install --id=astral-sh.uv -e      # uv
winget install --id Git.Git -e           # git, needed for the ReazonSpeech k2 package
```

Close and reopen PowerShell so the new `PATH` takes effect, then check with `uv --version` and `git --version`.

If `winget` is not found, install **App Installer** from the Microsoft Store, or get uv from <https://docs.astral.sh/uv/getting-started/installation/> and Git from <https://git-scm.com/download/win>.

## Step 2: Install shadow-clerk

```powershell
uv python install 3.13
uv tool install --python 3.13 --with PyAudioWPatch --with sherpa-onnx --with "reazonspeech-k2-asr @ git+https://github.com/reazon-research/ReazonSpeech.git#subdirectory=pkg/k2-asr" "shadow-clerk[spell-check,gcal,reazonspeech,moonshine,diarization,pronounce,kana-hint]"
# Add the tool directory (%USERPROFILE%\.local\bin) to PATH, then reopen PowerShell:
uv tool update-shell
```

`--python 3.13` and the `--with` packages are explicit on purpose — see [Windows-specific notes](../README.md#windows-specific-notes) in the main README for why.

Start it and open the dashboard at <http://localhost:8765>:

```powershell
clerk-daemon
```

`clerk-daemon --list-devices` lists the WASAPI devices seen; the line `[自動検出] wasapi monitor: ...` names the device being used for the other participants (the current default playback device).

Other notes worth knowing before you start:

- **Microphone permission**: allow mic access for the terminal you launch from (Windows Settings → Privacy → Microphone).
- **Monitor capture follows the default playback device.** Switching it in Windows Sound settings switches what gets captured as "the other participants" — see [Troubleshooting](#troubleshooting) below for what this means when you plug in a headset.
- **`voice_command_key`**: the default `f23` is a Linux/xremap convention. On Windows set it to `null` (disable Push-to-Talk) or to one of `menu`/`ctrl_r`/`ctrl_l`/`alt_r`/`alt_l`/`shift_r`/`shift_l` in `config.yaml`.

## Step 3: Desktop shortcuts (optional)

```powershell
$exe = Join-Path (uv tool dir --bin) "clerk-util.exe"
$shell = New-Object -ComObject WScript.Shell
foreach ($s in @(@("Shadow Clerk", "start -d"), @("Shadow Clerk (stop)", "stop"))) {
    $lnk = $shell.CreateShortcut("$([Environment]::GetFolderPath('Desktop'))\$($s[0]).lnk")
    $lnk.TargetPath = $exe
    $lnk.Arguments = $s[1]
    $lnk.WindowStyle = 7  # minimized
    $lnk.Save()
}
```

**Shadow Clerk** starts the daemon in the background; **Shadow Clerk (stop)** stops it. Copy the **Shadow Clerk** shortcut into the Startup folder (Win+R → `shell:startup`) to start it at sign-in.

## Optional: let Claude join the meeting

This sends Claude's voice in "Talk with Claude" to the other participants too, using the free virtual audio cable [VB-CABLE](https://vb-audio.com/Cable/). Windows mixes what several apps play to one device (like macOS Core Audio), so the meeting app's microphone (**CABLE Output**) hears both your own microphone and Claude's voice, played to **CABLE Input**.

1. Install VB-CABLE and **restart Windows** — it is a driver, so it is not picked up until you do. This adds the playback device **CABLE Input** and the recording device **CABLE Output**.

   The installer also sets **CABLE Input**/**CABLE Output** as the new default playback/recording device. Put your own headset or speakers back as the default playback device afterwards (Windows Sound settings), or shadow-clerk's own monitor capture — and anything else that plays sound — ends up pointed at CABLE Input instead of what you actually listen on.

2. In the meeting app, set the microphone to **CABLE Output**.
3. Open **Sound Control Panel** (Win+R → `mmsys.cpl`, not the modern Settings app — it has no "Listen" tab) → **Recording** tab → your microphone's **Properties** → **Listen** tab → tick **Listen to this device**, with **Playback through this device** set to **CABLE Input**.

   ![The Listen tab of a microphone's Properties, with "Listen to this device" ticked and playback set to CABLE Input](images/windows_01_listen_tab.png)

   Windows adds up everything played to one device, so your voice and Claude's both reach the meeting. This adds a little delay to your own voice.
4. On the dashboard, open **Talk with Claude**, pick **CABLE Input** under **Send Claude's voice to**, and start.

Claude's voice plays to CABLE Input and to the output you listen to (`talk_output_devices`, or the system output when empty). The other participants are still transcribed as `[相手]`, and Claude reads those lines to follow them.

- **Keep your headset as the default playback device** (not CABLE Input): shadow-clerk's own monitor capture records the default device, and Claude's voice plays there too so you hear it.
- **Muting stops Claude too**: muting yourself in the meeting app mutes Claude as well, because both go through the same CABLE Output input.
- PortAudio lists the same physical device once per Windows host API (MME names are also cut to 31 characters), so **Send Claude's voice to** only lists WASAPI devices — the same names Windows Sound settings shows — falling back to every output if none are found.

## Troubleshooting

| Symptom | Cause and fix |
|---------|---------------|
| Normal system sound stops after installing VB-CABLE | The installer made CABLE Input/Output the default playback/recording device. Set your headset or speakers back as default in Windows Sound settings |
| Your own voice is not transcribed after plugging in a new headset | PortAudio's device list is only read at startup; restart `clerk-daemon` so it sees the new device, and pass `--mic <device number>` (from `--list-devices`) if auto-detection still picks the wrong one |
| CABLE Output has no sound even with the meeting app set to it | "Listen to this device" was never ticked, or was unticked without noticing, on your real microphone's Properties → Listen tab |
| The "Listen" tab is missing | You opened Settings → Sound, not the classic Sound Control Panel. Open it with `mmsys.cpl` |
| A Bluetooth headset's microphone has no Listen tab, or Listen does nothing | Some Bluetooth Hands-Free Profile microphones don't support "Listen to this device" at all |
| CABLE Input appears more than once under "Send Claude's voice to" | Candidates should be limited to WASAPI devices; if not, you may be on an older shadow-clerk version — update it |
