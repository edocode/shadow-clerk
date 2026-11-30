# Linux のセットアップ

[English](linux-setup.md)

Linux で shadow-clerk を使い、**自分の声（マイク）** と **相手の声（会議アプリの音）** の両方を文字起こしするための、Linux 固有の手順です。shadow-clerk 本体のインストールは README の [セットアップ](../README.ja.md#セットアップ) の手順 2 にあり、どこで README に移って戻ってくるかはこのガイドの中で示します。

## しくみ

PipeWire と PulseAudio は、出力デバイスごとに鳴っている音をそのまま流す **モニター** ソースを持っています。そのため、相手の声を録るのに仮想デバイスは要りません。

```mermaid
flowchart LR
    App[会議アプリ] --> OUT[出力デバイス<br/>ヘッドセット / スピーカー]
    OUT -->|モニターソース| SC[shadow-clerk]
    MIC[マイク] -->|自分の声| SC
```

## 1. インストールの前に

**Docker で動かす場合**、要るのは Docker 本体と、動いている PipeWire か PulseAudio だけなので、この手順の残りは飛ばしてください。イメージに Python と PortAudio が入っていて、ホストの PulseAudio ソケット経由で録音します。[README → Docker（Linux）](../README.ja.md#dockerlinux) を参照してください。

PortAudio（`sounddevice` パッケージが使う）と uv を入れます。Debian/Ubuntu では:

```bash
sudo apt install libportaudio2 portaudio19-dev git
curl -LsSf https://astral.sh/uv/install.sh | sh
```

ほかのディストリビューションでは PortAudio のパッケージ（Fedora・Arch では `portaudio`）を入れます。`git` は ReazonSpeech k2 パッケージを使うときだけ必要です。uv のインストーラは `~/.local/bin` を `PATH` に足すので、`uv` を使う前にターミナルを開き直してください。

PipeWire（`wpctl status`）か PulseAudio（`pactl info`）が動いていることを確かめます。どちらでも動きますが、主な開発環境は PipeWire です。

次は shadow-clerk のインストールです: [README → 2. インストール](../README.ja.md#linuxmacos)。

## 2. インストールしたあとに

デバイスを確かめます。

```bash
clerk-daemon --list-devices
```

`[自動検出]` の行が、相手の声として使うモニターです。マイクはシステムの既定の入力に従います。別のものを使うときは、ダッシュボードで選ぶか `mic_device` / `monitor_device` を設定します（[音声デバイスの選択](../README.ja.md#音声デバイスの選択)）。

**Push-to-Talk** は evdev でキーボードを読むため（Wayland でも動きます）、`/dev/input` を読む権限が要ります。

```bash
sudo usermod -aG input $USER   # 一度ログアウトしてログインし直す
```

権限が無いと、ログに `evdev: キーボードデバイスが見つかりません` と出ます。既定のキー `f23` は、xremap などのキーリマッパーで Menu キーを F23 に割り当てる前提です。リマッパーを使わないなら、`config.yaml` の `voice_command_key` を `menu`・`ctrl_r`・`alt_r` など [音声コマンド](../README.ja.md#push-to-talk推奨) に挙げたキーにするか、`null` で無効にします。

## 3. 機能ごとの設定

### Claude を会議に参加させる

「Claude と会話」で話す Claude の声を、相手にも届けます。PipeWire の `pw-dump`・`pw-link`・`pw-cat` が必要で、ほかに入れるものはありません。

**Claude と会話** の開始モーダルの **Claude の声を届ける先** で会議アプリを選びます。いま録音しているアプリだけが並ぶので、先に会議に入ってから ↻ で読み直してください。shadow-clerk は名前付きの PipeWire ストリームから読み上げ、`pw-link` でそのアプリのマイク入力につなぎます。相手には自分のマイクの音と一緒に Claude の声が届き、自分にもヘッドセットから聞こえます。

- 会議アプリがマイクを開き直しても、自動でつなぎ直します。
- **ミュートすると Claude の声も止まる**: 会議アプリで自分をミュートすると、Claude の声も届きません。同じ入力に入るためです。
- 届ける先を選ぶと、再生は PipeWire のデフォルト出力に出るため、`talk_output_devices` は使われません。

## トラブルシューティング

| 症状 | 原因と対処 |
|------|------------|
| `PortAudio library not found` | `libportaudio2` が入っていない |
| `PulseAudio_Initialize: Can't connect to server` | PulseAudio 互換サービスが落ちている。PipeWire なら `systemctl --user restart pipewire-pulse` |
| 相手の声が文字起こしされない | `wpctl status` で出力デバイスを（PulseAudio なら `pactl list short sources` で `.monitor` を）確かめ、ダッシュボードの設定の **スピーカー（モニター）** でそのモニターを選ぶ |
| Push-to-Talk が反応しない | ユーザーが `input` グループに入っていないか、`voice_command_key` のキーがキーボードに無い |
| 「Claude の声を届ける先」にアプリが出ない | 会議アプリがまだマイクを開いていない。会議に入って（一度ミュートを外して）から ↻ で読み直す |

システムの状態を見るコマンド:

```bash
clerk-daemon --list-devices     # shadow-clerk から見えるデバイス
wpctl status                    # PipeWire: sink（出力）と source
pactl list short sources        # PulseAudio: source。モニターは .monitor で終わる
dpkg -l | grep portaudio        # Debian/Ubuntu: PortAudio が入っているか
```
