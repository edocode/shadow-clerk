# Windows のセットアップ

[English](windows-setup.md)

Windows で shadow-clerk を使い、**自分の声（マイク）** と **相手の声（会議アプリの音、WASAPI ループバック経由）** の両方を文字起こしするための手順です。Claude の声を仮想オーディオケーブル経由で会議に参加させる手順もオプションで含みます。

## しくみ

Windows は既定の再生デバイスに対して **WASAPI ループバック** で「他のアプリが鳴らしている音」を録れるので、macOS と違って相手の声を聞くためだけに仮想デバイスを入れる必要はありません。

```mermaid
flowchart LR
    App[会議アプリ] --> OUT[既定の再生デバイス<br/>ヘッドセット / スピーカー]
    OUT -->|WASAPI ループバック| SC[shadow-clerk]
    MIC[マイク] -->|自分の声| SC
```

Claude の声を会議に流すのはオプションで、[VB-CABLE](https://vb-audio.com/Cable/) のような仮想オーディオケーブルが必要です。詳しくは下の[（オプション）Claude を会議に参加させる](#オプション-claude-を会議に参加させる)を参照してください。

## 手順 1: 事前準備を入れる

まっさらな Windows には `uv` も `git` も入っていません。以下はすべて **PowerShell** で実行します（Windows キーを押して `powershell` と入力し、**Windows PowerShell** を選ぶ。管理者権限は不要）。

```powershell
winget install --id=astral-sh.uv -e      # uv
winget install --id Git.Git -e           # git（ReazonSpeech k2 パッケージの取得に必要）
```

PowerShell を閉じて開き直し、新しい `PATH` を反映させてから `uv --version` と `git --version` で確認します。

`winget` が見つからない場合は Microsoft Store から **App Installer** を入れるか、<https://docs.astral.sh/uv/getting-started/installation/> から uv を、<https://git-scm.com/download/win> から Git を直接ダウンロードしてください。

## 手順 2: shadow-clerk を入れる

```powershell
uv python install 3.13
uv tool install --python 3.13 --with PyAudioWPatch --with sherpa-onnx --with "reazonspeech-k2-asr @ git+https://github.com/reazon-research/ReazonSpeech.git#subdirectory=pkg/k2-asr" "shadow-clerk[spell-check,gcal,reazonspeech,moonshine,diarization,pronounce,kana-hint]"
# ツールのディレクトリ（%USERPROFILE%\.local\bin）を PATH に通してから PowerShell を開き直す:
uv tool update-shell
```

`--python 3.13` や各種 `--with` をあえて明示している理由は、README の [Windows-specific notes](../README.md#windows-specific-notes) を参照してください。

起動してダッシュボード（<http://localhost:8765>）を開きます。

```powershell
clerk-daemon
```

`clerk-daemon --list-devices` で見えている WASAPI デバイスの一覧が出ます。`[自動検出] wasapi monitor: ...` の行が、相手の声として使われているデバイス（現在の既定の再生デバイス）です。

始める前に知っておくとよいこと:

- **マイクの権限**: 起動するターミナルにマイクアクセスを許可してください（Windows の設定 → プライバシー → マイク）。
- **モニター録音は既定の再生デバイスに追従します。** Windows のサウンド設定で切り替えると、「相手の声」として録られるデバイスも変わります。ヘッドセットを挿し直したときの注意は下の[トラブルシューティング](#トラブルシューティング)を参照してください。
- **`voice_command_key`**: 既定値の `f23` は Linux/xremap の慣習です。Windows では `config.yaml` で `null`（Push-to-Talk を無効化）か、`menu`/`ctrl_r`/`ctrl_l`/`alt_r`/`alt_l`/`shift_r`/`shift_l` のいずれかに設定してください。

## 手順 3: デスクトップショートカット（任意）

```powershell
$exe = Join-Path (uv tool dir --bin) "clerk-util.exe"
$shell = New-Object -ComObject WScript.Shell
foreach ($s in @(@("Shadow Clerk", "start -d"), @("Shadow Clerk (stop)", "stop"))) {
    $lnk = $shell.CreateShortcut("$([Environment]::GetFolderPath('Desktop'))\$($s[0]).lnk")
    $lnk.TargetPath = $exe
    $lnk.Arguments = $s[1]
    $lnk.WindowStyle = 7  # 最小化
    $lnk.Save()
}
```

**Shadow Clerk** はデーモンをバックグラウンドで起動し、**Shadow Clerk (stop)** は停止します。サインイン時に自動起動したい場合は、**Shadow Clerk** のショートカットをスタートアップフォルダ（Win+R → `shell:startup`）にコピーしてください。

## （オプション）Claude を会議に参加させる

「Claude と会議」で話す Claude の声を、相手にも届けます。無料の仮想オーディオケーブル [VB-CABLE](https://vb-audio.com/Cable/) を使い、Windows は 1 つのデバイスに複数アプリが流す音を足し合わせる（macOS の Core Audio と同じ考え方）ので、会議アプリのマイク（**CABLE Output**）には自分のマイクと Claude の声（**CABLE Input** に流す）の両方が届きます。

1. VB-CABLE をインストールして **Windows を再起動**します（ドライバなので再起動しないと認識されません）。これで再生デバイス **CABLE Input** と録音デバイス **CABLE Output** が追加されます。

   インストーラーは既定の再生/録音デバイスも **CABLE Input/Output に変更してしまいます**。あとで自分のヘッドセットやスピーカーを既定の再生デバイスに戻してください（Windows のサウンド設定）。戻さないと、shadow-clerk 自身のモニター録音をはじめ、他の音を鳴らすものすべてが CABLE Input の方を向いてしまいます。

2. 会議アプリ側のマイク設定を **CABLE Output** にします。
3. **サウンド コントロールパネル**（Win+R → `mmsys.cpl`。新しい「設定」アプリには「聴く」タブがないので注意）→ **録音**タブ → 自分のマイクの**プロパティ** → **聴く**タブ → **このデバイスを聴く** にチェックを入れ、**このデバイスを使用して再生する** を **CABLE Input** にします。

   ![マイクのプロパティの「聴く」タブ。「このデバイスを聴く」にチェックが入り、再生先が CABLE Input になっている](images/windows_01_listen_tab.png)

   Windows は 1 つのデバイスに流れる音をすべて足し合わせるので、自分の声と Claude の声の両方が会議に届きます。自分の声には少し遅延が乗ります。
4. ダッシュボードの「Claude と会議」で、**Send Claude's voice to** に **CABLE Input** を選んで開始します。

Claude の声は CABLE Input と、自分が聞く出力（`talk_output_devices`、空なら既定出力）の両方に鳴ります。相手の発言は引き続き `[相手]` として文字起こしされ、Claude はそれを読んで会話についていきます。

- **既定の再生デバイスは自分のヘッドセットのままにしておく**（CABLE Input にしない）: shadow-clerk 自身のモニター録音は既定デバイスを録るので、Claude の声もそこに流れて聞こえるようにするためです。
- **ミュートすると Claude もミュートされます**: 会議アプリで自分をミュートすると、同じ CABLE Output の入力を使っている Claude の声も届かなくなります。
- PortAudio は同じ物理デバイスをホスト API ごとに列挙し（MME の名前は 31 文字で切られます）、**Send Claude's voice to** の候補は WASAPI のデバイス（Windows のサウンド設定と同じ名前）だけに絞っています。見つからない場合はすべての出力にフォールバックします。

## トラブルシューティング

| 症状 | 原因と対処 |
|------|-----------|
| VB-CABLE を入れたら普段の音が鳴らなくなった | インストーラーが既定の再生/録音デバイスを CABLE Input/Output に変えた。Windows のサウンド設定で自分のヘッドセットやスピーカーを既定に戻す |
| 新しいヘッドセットを挿したら自分の声が文字起こしされない | PortAudio のデバイス一覧は起動時にしか読まれない。`clerk-daemon` を再起動して新しいデバイスを認識させ、自動検出がまだ間違っていれば `--list-devices` で調べた番号を `--mic <番号>` で指定する |
| 会議アプリの入力を CABLE Output にしても音が来ない | 自分のマイクの プロパティ → 聴く タブで「このデバイスを聴く」にチェックが入っていない（入れ忘れ、または気づかず外れた） |
| 「聴く」タブが見当たらない | 「設定」アプリの方を開いている。`mmsys.cpl` で昔ながらのサウンド コントロールパネルを開く |
| Bluetooth ヘッドセットのマイクに「聴く」タブがない、または効かない | Bluetooth のハンズフリープロファイル（HFP）のマイクの中には「このデバイスを聴く」に対応していないものがある |
| 「Send Claude's voice to」に CABLE Input が複数回出る | 候補は WASAPI のデバイスだけに絞られているはず。そうなっていなければ shadow-clerk が古いバージョンの可能性があるので更新する |
