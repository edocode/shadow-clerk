# macOS のセットアップ

[English](macos-setup.md)

macOS で shadow-clerk を使い、**自分の声（マイク）** と **相手の声（会議アプリの音）** の両方を文字起こしするための、macOS 固有の手順です。shadow-clerk 本体のインストールは README の [セットアップ](../README.ja.md#セットアップ) の手順 2 にあり、どこで README に移って戻ってくるかはこのガイドの中で示します。

## しくみ

macOS には「他のアプリが鳴らしている音を録る」機能がありません。そこで **BlackHole** という仮想オーディオデバイスを入れ、Mac の音をイヤホン（スピーカー）と BlackHole の両方に流します。shadow-clerk は BlackHole を「相手の声」として録ります。それ以外の仮想ドライバも、`monitor_device` にデバイス名を書けば使えます。

```mermaid
flowchart LR
    App[会議アプリ] --> MO[複数出力装置]
    MO --> EAR[イヤホン / スピーカー<br/>自分が聞く]
    MO --> BH[BlackHole 2ch]
    BH -->|相手の声| SC[shadow-clerk]
    MIC[Mac のマイク] -->|自分の声| SC
```

「複数出力装置」は、1 つの音を複数の装置に同時に流すための macOS の機能です。

## 1. インストールの前に

### 必要なソフトを入れる

ターミナルで順に実行します。

```bash
# 1. git（Command Line Tools）。ダイアログが出たら「インストール」
xcode-select --install

# 2. Homebrew。途中で Mac のログインパスワードを聞かれる
/bin/bash -c "$(curl -fsSL https://raw.githubusercontent.com/Homebrew/install/HEAD/install.sh)"
#    最後に表示される「Next steps」の 2 行を実行して brew を使えるようにする

# 3. uv と Python（OS 付属の Python 3.9 は古くて使えない）
curl -LsSf https://astral.sh/uv/install.sh | sh
#    ここでターミナルのウィンドウを開き直す
uv python install 3.13

# 4. BlackHole。途中でパスワードを聞かれる
brew install blackhole-2ch

# 5. Mac のオーディオを再起動して BlackHole を認識させる（一瞬音が途切れる）
sudo killall coreaudiod
```

shadow-clerk 自体にシステムパッケージは要りません（`sounddevice` のホイールに PortAudio が入っています）。

### 複数出力装置を作る

1. **Audio MIDI 設定** を開く。システム設定の項目ではなく、**アプリケーション → ユーティリティ** にある別のアプリです（Spotlight で「Audio MIDI」と入力しても開けます）
2. 左の一覧に **BlackHole 2ch** があることを確認し、左下の **＋**（①）→ **複数出力装置を作成** を選ぶ

![Audio MIDI 設定の左下にある ＋ ボタン](images/macos_01_audio_midi.png)

3. 左の一覧に増えた **複数出力装置**（①）を選び、右側を次のように設定する

![スピーカーで聞く場合の複数出力装置の設定](images/macos_02_multi_output_speakers.png)

| 番号 | 設定 |
|------|------|
| ② | 「使用」の列で **BlackHole 2ch** と **MacBook Air のスピーカー** にチェック |
| ③ | **プライマリ装置** をスピーカーにする（自分が聞く装置を基準にする） |
| ④ | **BlackHole 2ch** の **音ずれ補正** にチェック（プライマリ装置の行はグレーになり、チェックできない） |

> 古い macOS では「プライマリ装置」は「主装置」、「音ずれ補正」は「ドリフト補正」と表示されます。

### 出力と入力を選ぶ

Audio MIDI 設定の左の一覧で、次の 2 つを右クリックします。

- **複数出力装置** → **このサウンド出力装置を使用**
- **MacBook Air のマイク** → **このサウンド入力装置を使用**

BlackHole を入れた直後は、macOS が **入力を BlackHole に切り替えてしまう** ことがあります。入力が BlackHole のままだと、shadow-clerk は自分の声を録れません（ログに「マイクに monitor 用のデバイス BlackHole 2ch が選ばれています」と警告が出ます）。

正しく設定できると、左の一覧で **スピーカーのアイコンが「複数出力装置」の横** に、**マイクのアイコンが「MacBook Air のマイク」の横** に付きます。

複数出力装置を使っている間は **キーボードの音量キーが効きません**。音量は Audio MIDI 設定で装置ごとに調整します。

### イヤホンを使う場合

会議では **イヤホン（ヘッドホン）を推奨** します。スピーカーだと相手の声をマイクが拾い、「自分」の欄にも同じ発言が入ってしまいます。

イヤホンをつなぐと、macOS は **出力を自動でイヤホンに切り替えます**。複数出力装置を経由しなくなるので、BlackHole に音が届かず、相手の声が文字起こしされなくなります。複数出力装置にイヤホンを加え、選び直してください。

![イヤホンで聞く場合の複数出力装置の設定](images/macos_03_multi_output_headphones.png)

| 番号 | 設定 |
|------|------|
| ① | 「使用」の列で **BlackHole 2ch** と **外部ヘッドフォン** にチェック。**スピーカーのチェックは外す**（外さないとスピーカーからも音が出る） |
| ② | **プライマリ装置** を **外部ヘッドフォン** にする |
| ③ | **BlackHole 2ch** の **音ずれ補正** にチェック |
| ④ | 複数出力装置を右クリック → **このサウンド出力装置を使用**。スピーカーのアイコンがこの行に付けば OK |

イヤホンを **抜き差しするたびに、macOS は出力を切り替えます**。抜き差ししたら、メニューバーのサウンドアイコン（またはコントロールセンター）で **複数出力装置** を選び直してください。

スピーカーとイヤホンを行き来するなら、複数出力装置を 2 つ作っておくと切り替えが楽です（「スピーカー + BlackHole」と「イヤホン + BlackHole」）。名前をダブルクリックすると、分かりやすい名前に変えられます。

次は shadow-clerk のインストールです: [README → 2. インストール](../README.ja.md#linuxmacos)。Whisper は CPU で動きます。

## 2. インストールしたあとに

デバイスを確かめます。

```bash
clerk-daemon --list-devices
```

最後に `[自動検出] sounddevice monitor: device #<番号>` と出れば、BlackHole を相手の声として使う準備ができています。

`~/.local/share/shadow-clerk/config.yaml`（データディレクトリは Linux と同じ）に次の 1 行を足します。Mac のキーボードには、既定の Push-to-Talk キーの `f23` も Menu キーも無いためです。

```yaml
voice_command_key: alt_r   # 右 Option キー。ほかの修飾キー、f13〜f20、Push-to-Talk を使わないなら null
```

起動してダッシュボード <http://localhost:8765> を開きます。

```bash
clerk-daemon
```

初回は次の許可を求められます（**システム設定 → プライバシーとセキュリティ**）。

| 許可 | 必要な場面 |
|------|------------|
| マイク | 常に（起動したターミナルに許可） |
| アクセシビリティ・入力監視 | Push-to-Talk を使うとき |
| 画面収録 | ブラウザ拡張で画面全体のスクリーンショットを撮るとき |

## 3. 機能ごとの設定

### Claude を会議に参加させる

「Claude と会議」の声を、会議のほかの参加者にも届けます。会議アプリのマイクを仮想デバイス **BlackHole 16ch** にし、そこにあなたのマイクの音と Claude の声の両方を流します。macOS は同じ出力デバイスに鳴った複数のアプリの音を足し合わせるので、相手には両方が聞こえます。

1. BlackHole 16ch と、マイクの音を別のデバイスに流す無料アプリ LadioCast（App Store）を入れます。

   ```bash
   brew install blackhole-16ch
   sudo killall coreaudiod   # 新しいデバイスを読み込ませる
   ```

   BlackHole が2つになると、相手の声を拾うデバイスの自動検出がどちらを選ぶか決まらないので、`config.yaml` で指定します。足したら clerk-daemon を起動し直します。

   ```yaml
   monitor_device: BlackHole 2ch
   ```

2. LadioCast を起動し、**入力 1** を **MacBook Air のマイク** に、**出力 メイン** を **BlackHole 16ch** にします。入力 1 の **メイン** ボタンが点いていることを確かめます（英語表示では Input 1・Output Main・Main）。会議の間は LadioCast を開いたままにします。

   ![LadioCast で入力 1 をマイク、出力 メインを BlackHole 16ch にした画面](images/macos_04_ladiocast.png)
3. 会議アプリのマイクを **BlackHole 16ch** にします。スピーカーは今までどおり **複数出力装置** のままにします。
4. ダッシュボードの **Claude と会議** の **Claude の声を届ける先** で **BlackHole 16ch** を選んで開始します。

Claude の声は BlackHole 16ch と、あなたが聞いている出力（`talk_output_devices`、空ならシステムの出力）の両方に鳴ります。相手の発言は今までどおり `[相手]` として文字起こしされ、Claude はそれを読んで話します。相手が話している間は話し終えるまで待ちます。

- **BlackHole 2ch は選ばない**: 相手の声を拾う専用です。Claude の声を流すと、相手には届きません。
- **システムの入力は MacBook Air のマイクのまま**: BlackHole 16ch にすると、Claude の声が `[自分]` として文字起こしされます。
- **ミュートすると Claude の声も止まる**: 会議アプリで自分をミュートすると、Claude の声も届きません。同じ入力を通るためです。

### その他の注意点

- **Docker**: 非対応（イメージは Linux の PulseAudio ソケットを前提にしています）。

## トラブルシューティング

| 症状 | 原因と対処 |
|------|------------|
| 相手の声が文字起こしされない | 出力が複数出力装置になっていない（イヤホンの抜き差しで切り替わった）。メニューバーで **複数出力装置** を選び直す |
| 自分の声が文字起こしされない | 入力が BlackHole になっている。**MacBook Air のマイク** を入力にする |
| 「自分」の欄に相手の声も入る | スピーカーの音をマイクが拾っている。イヤホンを使い、複数出力装置からスピーカーを外す |
| `--list-devices` に BlackHole が出ない | `sudo killall coreaudiod` を実行するか、Mac を再起動する |
| 音量キーで音量が変わらない | 複数出力装置の仕様。Audio MIDI 設定で装置ごとに調整する |
| 相手にあなたの声が届かない（Claude の声だけ届く） | LadioCast が起動していないか、入力 1 の **メイン** が消えている |
| ログに `voice_command_key 'f23' を解決できません` | `config.yaml` の `voice_command_key` を `alt_r` か `null` にする |

いまの出力と入力は、ターミナルでも確認できます。`Default Output Device: Yes` が **複数出力装置** に、`Default Input Device: Yes` が **マイク** に付いていれば正しい状態です。

```bash
system_profiler SPAudioDataType | grep -E ":$|Default (Output|Input) Device"
```
