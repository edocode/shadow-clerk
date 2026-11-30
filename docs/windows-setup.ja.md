# Windows のセットアップ

[English](windows-setup.md)

Windows で shadow-clerk を使い、**自分の声（マイク）** と **相手の声（会議アプリの音、WASAPI ループバック経由）** の両方を文字起こしするための、Windows 固有の手順です。shadow-clerk 本体のインストールは README の [セットアップ](../README.ja.md#セットアップ) の手順 2 にあり、どこで README に移って戻ってくるかはこのガイドの中で示します。

## しくみ

Windows は既定の再生デバイスに対して **WASAPI ループバック** で「他のアプリが鳴らしている音」を録れるので、macOS と違って相手の声を聞くためだけに仮想デバイスを入れる必要はありません。

```mermaid
flowchart LR
    App[会議アプリ] --> OUT[既定の再生デバイス<br/>ヘッドセット / スピーカー]
    OUT -->|WASAPI ループバック| SC[shadow-clerk]
    MIC[マイク] -->|自分の声| SC
```

Claude の声を会議に流すのはオプションで、[VB-CABLE](https://vb-audio.com/Cable/) のような仮想オーディオケーブルが必要です。[Claude を会議に参加させる](#claude-を会議に参加させる) を参照してください。

## 1. インストールの前に

まっさらな Windows には `uv` も `git` も入っていません。以下はすべて **PowerShell** で実行します（Windows キーを押して `powershell` と入力し **Windows PowerShell** を選ぶか、スタートボタンを右クリック → **ターミナル**。管理者権限は不要）。

```powershell
winget install --id=astral-sh.uv -e      # uv
winget install --id Git.Git -e           # git（ReazonSpeech k2 パッケージの取得に必要）
```

`winget` が見つからない場合は Microsoft Store から **アプリ インストーラー** を入れるか、uv は公式インストーラー（`powershell -ExecutionPolicy ByPass -c "irm https://astral.sh/uv/install.ps1 | iex"`、<https://docs.astral.sh/uv/getting-started/installation/>）で、Git は <https://git-scm.com/download/win> から入れてください。

PowerShell を閉じて開き直し、新しい `PATH` を反映させてから `uv --version` と `git --version` で確認します。システムパッケージは要りません（`sounddevice` の wheel が PortAudio を同梱しています）。

次は Windows 用のコマンドで shadow-clerk をインストールします: [README → 2. インストール](../README.ja.md#2-インストール)。

## 2. インストールしたあとに

- **マイクの権限**: 起動するターミナルにマイクアクセスを許可してください（Windows の設定 → プライバシーとセキュリティ → マイク）。
- **デバイスの確認**: `clerk-daemon --list-devices` で見えている WASAPI デバイスの一覧が出ます。`[自動検出] wasapi monitor: ...` の行が、相手の声として使われているデバイス（現在の既定の再生デバイス）です。
- **`voice_command_key`**: 既定値の `f23` は Linux/xremap の慣習です。`config.yaml` で `null`（Push-to-Talk を無効化）か、`menu`/`ctrl_r`/`ctrl_l`/`alt_r`/`alt_l`/`shift_r`/`shift_l` のいずれかに設定してください。

### デスクトップショートカット

コマンドを打たずに起動・停止できるよう、ショートカットを一度作っておくと便利です。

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

**Shadow Clerk** でデーモンをバックグラウンド起動し、ダッシュボード <http://localhost:8765> を開きます。**Shadow Clerk (stop)** で停止します。

手で作る場合は、デスクトップを右クリック → **新規作成** → **ショートカット** を選び、`%USERPROFILE%\.local\bin\clerk-util.exe start -d` と入力し（置き場所が違う場合は `uv tool dir --bin` で確認できます）、名前を付けます。

サインイン時に自動起動したい場合は、**Shadow Clerk** のショートカットをスタートアップフォルダー（Win+R → `shell:startup`）にコピーしてください。

## 3. 機能ごとの設定

### Claude を会議に参加させる

「Claude と会議」で話す Claude の声を、相手にも届けます。無料の仮想オーディオケーブル [VB-CABLE](https://vb-audio.com/Cable/) を使い、Windows は 1 つのデバイスに複数アプリが流す音を足し合わせる（macOS の Core Audio と同じ考え方）ので、会議アプリのマイク（**CABLE Output**）には自分のマイクと Claude の声（**CABLE Input** に流す）の両方が届きます。

1. VB-CABLE をインストールして **Windows を再起動**します（ドライバなので再起動しないと認識されません）。これで再生デバイス **CABLE Input** と録音デバイス **CABLE Output** が追加されます。

   インストーラーは既定の再生/録音デバイスも **CABLE Input/Output に変更してしまいます**。あとで自分のヘッドセットやスピーカーを既定の再生デバイスに戻してください（Windows のサウンド設定）。戻さないと、shadow-clerk 自身のモニター録音をはじめ、他の音を鳴らすものすべてが CABLE Input の方を向いてしまいます。

2. 会議アプリ側のマイク設定を **CABLE Output** にします。
3. **サウンド コントロールパネル**（Win+R → `mmsys.cpl`。新しい「設定」アプリには「聴く」タブがないので注意）→ **録音**タブ → 自分のマイクの**プロパティ** → **聴く**タブ → **このデバイスを聴く** にチェックを入れ、**このデバイスを使用して再生する** を **CABLE Input** にします。

   ![マイクのプロパティの「聴く」タブ。「このデバイスを聴く」にチェックが入り、再生先が CABLE Input になっている](images/windows_01_listen_tab.png)

   Windows は 1 つのデバイスに流れる音をすべて足し合わせるので、自分の声と Claude の声の両方が会議に届きます。自分の声には少し遅延が乗ります。
4. ダッシュボードの **Claude と会議** で、**Claude の声を届ける先** に **CABLE Input** を選んで開始します。

Claude の声は CABLE Input と、自分が聞く出力（`talk_output_devices`、空なら既定出力）の両方に鳴ります。相手の発言は引き続き `[相手]` として文字起こしされ、Claude はそれを読んで会話についていきます。

- **既定の再生デバイスは自分のヘッドセットのままにしておく**（CABLE Input にしない）: shadow-clerk 自身のモニター録音は既定デバイスを録るので、Claude の声もそこに流れて聞こえるようにするためです。
- **ミュートすると Claude もミュートされます**: 会議アプリで自分をミュートすると、同じ CABLE Output の入力を使っている Claude の声も届かなくなります。
- PortAudio は同じ物理デバイスをホスト API ごとに列挙し（MME の名前は 31 文字で切られます）、**Claude の声を届ける先** の候補は WASAPI のデバイス（Windows のサウンド設定と同じ名前）だけに絞っています。見つからない場合はすべての出力にフォールバックします。

### その他の注意点

- **モニター録音は既定の再生デバイスに追従します。** Windows のサウンド設定で切り替えると、「相手の声」として録られるデバイスも変わります。
- **データディレクトリ**: `%APPDATA%\shadow-clerk`（README 内の `~/.local/share/shadow-clerk` は Windows ではこのパスにマップされる）。`SHADOW_CLERK_DATA_DIR` 環境変数で上書きできます。
- **リモートデスクトップ（RDP）**: RDP セッション内では、ホストの「リモート オーディオ」仮想デバイスを自動でスキップします（セグフォするか何も拾えないため）。代わりに非 RDP の loopback デバイスがあればそれを使い、無ければモニター録音を止めてマイクだけで動きます。
- **daemon の停止**: `clerk-util stop` が動きます（内部で `taskkill` を使用）。`clerk-util start` はフォアグラウンドで起動し Ctrl+C で停止できます（Linux と同じ）。`clerk-daemon --daemon` は分離起動します: `fork()` が無いので `DETACHED_PROCESS` で自分を起こし直し、親は抜けます。
- **AI コンソール**: ConPTY を [pywinpty](https://github.com/andfoy/pywinpty) 経由で使います（Windows 限定 dep として宣言済み）。入っていなくても daemon 自体は動き、コンソールだけが「pywinpty が要る」と報告して起動しません。
- **スタンドアロンバイナリ**: `clerk-daemon.exe` と `clerk-util.exe` を PyInstaller で作れます。[スタンドアロンバイナリのビルド](../README.ja.md#スタンドアロンバイナリのビルド) を参照してください。

## トラブルシューティング

| 症状 | 原因と対処 |
|------|-----------|
| VB-CABLE を入れたら普段の音が鳴らなくなった | インストーラーが既定の再生/録音デバイスを CABLE Input/Output に変えた。Windows のサウンド設定で自分のヘッドセットやスピーカーを既定に戻す |
| 新しいヘッドセットを挿したら自分の声が文字起こしされない | PortAudio のデバイス一覧は起動時にしか読まれない。`clerk-daemon` を再起動して新しいデバイスを認識させ、自動検出がまだ間違っていれば `--list-devices` で調べた番号を `--mic <番号>` で指定する |
| 会議アプリの入力を CABLE Output にしても音が来ない | 自分のマイクの プロパティ → 聴く タブで「このデバイスを聴く」にチェックが入っていない（入れ忘れ、または気づかず外れた） |
| 「聴く」タブが見当たらない | 「設定」アプリの方を開いている。`mmsys.cpl` で昔ながらのサウンド コントロールパネルを開く |
| Bluetooth ヘッドセットのマイクに「聴く」タブがない、または効かない | Bluetooth のハンズフリープロファイル（HFP）のマイクの中には「このデバイスを聴く」に対応していないものがある |
| 「Claude の声を届ける先」に CABLE Input が複数回出る | 候補は WASAPI のデバイスだけに絞られているはず。そうなっていなければ shadow-clerk が古いバージョンの可能性があるので更新する |
