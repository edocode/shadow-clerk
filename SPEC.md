# Shadow-clerk 設計仕様

## 概要

Ubuntu 環境で Web会議の音声をリアルタイムで録音・文字起こしし、外部 LLM(OpenAI互換API / `claude -p` / LibreTranslate)で議事録生成・翻訳を行うシステム。

## アーキテクチャ

### モジュール A: clerk-daemon（録音・文字起こし）

Python スクリプト。常駐してリアルタイムに文字起こしを行う。

- **音声キャプチャ**: マイク（自分）とシステム音声モニター（相手）を同時キャプチャ
- **デバイス選択**: `mic_device` / `monitor_device`（config、デバイス**名**で指定。null=OS デフォルトに追従。ダッシュボード設定パネルから選択可）と `--mic` / `--monitor`（CLI、番号指定）。優先順位は CLI 番号 > config の名前 > 自動。指定デバイスが見つからない場合は自動デバイスにフォールバックして録音を継続する（config の値は書き換えない）。復帰の自動検知はキャッシュから消えたデバイスの再出現時のみ発火し、キャッシュ上に残ったまま open に失敗している場合（他アプリの排他利用など）は `/api/audio-devices/refresh` の手動再列挙が必要
- **バックエンド**: Linux は PipeWire → PulseAudio → sounddevice、Windows は WASAPI ループバック → sounddevice の順で自動検出。macOS は sounddevice（Core Audio）のみで、OS がシステム出力を録れないため BlackHole など仮想オーディオドライバの入力デバイスを monitor として扱う（`is_monitor_name()`。ダッシュボードの monitor 一覧にも出る）
- **VAD**: webrtcvad によるセグメンテーション（発話区間の検出・分割。発話検出の直前 `VAD_PRE_ROLL_FRAMES`（約 0.3 秒）を頭に付ける。webrtcvad は θ s f のような弱い子音を非音声とみなすので、付けないと文頭の子音が切り落とされる）
- **文字起こし**: faster-whisper（CPU, int8）。モデルサイズは tiny/base/small/medium/large-v3 から選択
- **出力**: タイムスタンプ・スピーカーラベル付きで transcript ファイルに追記
  - デフォルト: `transcript-YYYYMMDD.txt`（日付が変わったら自動で新ファイルに切り替え）
  - 会議セッション中: `transcript-YYYYMMDDHHMM.txt` または `transcript-YYYYMMDDHHMM@<会議名>.txt`（会議名付き、Google Calendar 連携時や rename 時）
  - 翻訳ファイル: `transcript-YYYYMMDD[HHMM][@name]-<lang>.txt`
  - 形式: `[YYYY-MM-DD HH:MM:SS] [自分/相手] テキスト`
- **glossary.txt**: TSV 形式の用語集。`reading` 列を使って音声認識の誤認識を機械置換（長さ降順で適用）、LLM 翻訳・要約のヒントとしても使用。ファイル変更時は自動再読み込み
- **聞き間違いの目印**（`kana_hint: true`、`kana-hint` extra、`_daemon_kana_hint.py`）: 日本語の行だけ、書き込む直前に同じセグメントをひらがなの CTC モデル（wav2vec2。日本語の発音フィードバックと同じモデルで、同じ device なら `SharedRecogniser` で1つを共有する）にかけ、聞こえたかなを出す。文字起こしの読みは SudachiPy（SplitMode.A）で取り、発音に寄せて（を→お、長音→母音）編集距離で突き合わせる。読みが食い違う内容語のかたまりごとに、そこを聞こえたかなに差し替えた読みと元の読みを CTC の強制スコアで比べ（元の読みは、長音の書き方違い・無声化した し/す の聞き違え・`ALT_READINGS` にある語のもう一方の読み〔私 わたし/わたくし など〕を束ねた候補として測る）、差が `MIN_MARGIN` 以上のときだけ語の直後に `(でぷろい?)` を添える（`domain/kana_hint.py`）。置き換えはしない。助詞だけの食い違い、読みがかなにならない語を含む行は飛ばす。翻訳ループは LLM に渡す前に目印を外す。モデルは有効化後に別スレッドで読み、読み終えるまでの行には付けない。無効にすると解放する。比べた結果は INFO ログに残す（閾値の調整用）
- **音声認識モデル**: 日本語時は `japanese_asr_model` で `default` / `kotoba-whisper` / `reazonspeech-k2` / `parakeet-ja` から切替可能。英語時は `english_asr_model` で専用モデルに切替可能: `moonshine` なら Moonshine（未インストールなら Whisper）、それ以外は faster-whisper のモデル名（例: `medium.en`）。`default` のままなら `default_model` と同じ。中間認識にも同じ設定が効く。中間認識（`interim_transcription: true` 時）用にも別系統（`interim_model`, `interim_japanese_asr_model`）。`asr_engine: moonshine`（中間は `interim_asr_engine`）で Moonshine Voice 対応言語を Moonshine に切替（言語指定必須、未対応・auto は Whisper、ja は `japanese_asr_model` が優先）
- **コマンドインターフェース**: `.clerk_command` ファイル経由で以下を受付
  - `set_language <lang>` / `unset_language` — 言語切り替え
  - `set_model <size>` — Whisper モデル切り替え（ランタイム再ロード）
  - `start_meeting` / `end_meeting` — 会議セッション管理
  - `translate_start` / `translate_stop` — 翻訳ループ開始・停止（clerk-daemon が `_launch_translate_thread` で内部処理、provider に応じて llm_client に委譲）
- **音声コマンド**: マイク入力から音声コマンドを検出・実行。2つの方式がある:
  - **Push-to-Talk（推奨）**: `voice_command_key`（デフォルト: `f23` — xremap 等で物理キーに割り当て前提）を押しながら発話すると、ウェイクワードなしでコマンドとして認識される。離した後も 1.5 秒の猶予タイマーあり
  - **ウェイクワード方式（フォールバック）**: `wake_word`（デフォルト: 「シェルク」）に続けてコマンドを発話する。設定値から濁点・半濁点・小書き・ひらがなのバリアントを自動生成する fuzzy マッチが効く
  - 「シェルク、会議開始」/ "clerk, start meeting" — 会議セッション開始
  - 「シェルク、会議終了」/ "clerk, end meeting" — 会議セッション終了
  - 「シェルク、言語 日本語」/ "clerk, language ja" — 言語を日本語に切り替え
  - 「シェルク、言語 英語」/ "clerk, language en" — 言語を英語に切り替え
  - 「シェルク、言語設定なし」/ "clerk, unset language" — 言語を自動検出に戻す
  - 「シェルク、翻訳開始」/ "clerk, start translation" — 翻訳ループを開始
  - 「シェルク、翻訳停止」/ "clerk, stop translation" — 翻訳ループを停止
- **カスタム音声コマンド**: config.yaml の `custom_commands` リストで独自コマンドを登録できる。照合はパターンと文字起こしの両方を `fold_command_text`（NFKC + ひらがな→カタカナ）でそろえてから行う
  - `pattern`: 正規表現（IGNORECASE で適用）
  - `action`: シェルコマンド文字列（`subprocess.Popen(shell=True)` で実行）
  - 組み込みコマンドより低い優先度で評価される
  - 例: `{pattern: "youtube|ユーチューブ", action: "xdg-open https://www.youtube.com"}`
- **LLM フォールバック**: 組み込みコマンドにもカスタムコマンドにもマッチしない音声コマンドは、`api_endpoint` が設定されている場合に LLM にクエリとして送信される
  - `llm_client.py query` サブコマンドをバックグラウンドで実行
  - 結果は stdout に表示し、`.clerk_response` ファイルに保存

### モジュール B: llm_client.py（翻訳・議事録生成）

clerk-daemon の翻訳ループおよび議事録生成スレッドから `python -m shadow_clerk.llm_client ...` として起動される Python スクリプト。`config.yaml:llm_provider` / `translation_provider` に応じて以下の3つのバックエンドを切り替える:

- **api**: OpenAI Compatible API(Ollama / vLLM / 商用 API 等)
- **claude**: `claude -p` を subprocess 起動(既存の Claude Code OAuth ログインを利用)
  - `claude_cli_path`(default `"claude"`)、`claude_cli_model`(default `"haiku"`)で制御。翻訳(中間翻訳含む)は `translation_claude_model` が設定されていればそちらを使う
  - `--output-format json` でレスポンス取得、`is_error` チェック・コスト記録あり
- **libretranslate**: LibreTranslate ローカル API(翻訳のみ)

サブコマンド:
- `translate <lang>` — stdin から transcript 行を受け取り翻訳して stdout に出力
  - タイムスタンプ・スピーカーラベル保持、マーカー行はそのまま
  - 音声認識の誤認識を文脈から補正してから翻訳
  - `--file <path> --offset <bytes>` で差分読み込み対応
  - プロバイダは `translation_provider` 設定で `libretranslate` / `api` / `claude` を切替可能(未設定時は `llm_provider` にフォールバック)
- `query <prompt>` — LLM に自由形式のクエリを投げて回答を stdout に出力
  - 音声コマンドの LLM フォールバックから呼び出される
- `summarize --mode full --file <transcript>` — transcript 全文から議事録生成
- `summarize --mode update --file <transcript> --existing <summary>` — 既存 summary を踏まえた差分更新
- `match-command` — stdin から `{text, commands}` JSON を受け取り、音声テキストに最も近いコマンドを推測。`{command, confidence}` を出力
- `spell-check` — stdin のテキストを誤字訂正して stdout に出力（`spell_check_model` 設定の transformers モデルを使用、主に LibreTranslate の前段処理向け）

設定:
- 起動時にデータディレクトリの `.env` ファイルを読み込み、環境変数にセットする（既存の環境変数は上書きしない）
- API キーは `os.environ[config["api_key_env"]]` から取得（config にキー自体は保存しない）
- ローカル API（Ollama 等）で認証不要の場合は `api_key_env: null` でダミーキーを使用

### clerk-util（データディレクトリ操作ラッパー）

データディレクトリ (`~/.local/share/shadow-clerk`) への操作を1つのコマンドに集約。
Claude Code の permission パターンを `Bash(<clerk-util のフルパス> *)` の1行で済ませる。
`config.yaml` の `output_directory` を自動参照し、`transcript-*`/`summary-*` ファイルは指定ディレクトリから解決する。

サブコマンド:
- ファイル操作: `read`, `read-from`, `write`, `append`, `lines`, `size`, `mtime`, `exists`, `ls`, `path`
- コマンド連携: `command`, `poll-command`, `recorder-status`
- 設定: `read-config`, `write-config`, `write-config-value`
- プロセス管理: `start`, `stop`, `restart`
- LLM ラッパー: `run-llm`, `summarize`
- セットアップ: `gcal-auth`（Google Calendar OAuth 認証）, `claude-setup`（Claude Code permission 設定）
- その他: `help`

### モジュール D: Web ダッシュボード（clerk-daemon 内蔵）

clerk-daemon に統合された Web ダッシュボード。ブラウザから transcript・翻訳・ログのリアルタイム監視とコマンド送信が可能。

- **サーバー**: Python 標準ライブラリの `ThreadingHTTPServer` + SSE（Server-Sent Events）
- **ポート**: 8765（`--dashboard-port` で変更可能）
- **有効化**: デフォルトで有効（`--no-dashboard` で無効化）
- **画面**: `/` が新しいダッシュボード（`_daemon_dashboard_next_html.py` / `_daemon_dashboard_next_css.py` / `_daemon_dashboard_next_js*.py`）、`/legacy` が以前のダッシュボード（`_daemon_dashboard_html.py` / `_daemon_dashboard_js_*.py`）。`/next`（刷新中の置き場所）は `/` への 302。以前のダッシュボードは新しい方に慣れてから別の計画で取り除く。新しい JS は `nx` 接頭辞の関数・変数で書き、設定・用語集・話者・声紋・コンソールの描画・ブラウザの読み上げ・Claude と会話のモーダルは以前の JS モジュールと HTML 断片をそのまま読み込んで流用する（以前のコアの関数は `_daemon_dashboard_next_js_shims.py` が `nx` 側に橋渡しする）。API は両方で共通。`tests/test_next_endpoint_coverage.py` が全 `/api/*` ルートが新しい画面から呼ばれるか、画面を持たないルート（スキル・拡張・clerk-util 用）の一覧にあることを確かめる。以前の画面にしか無いのは、AI アシスタントをプロンプトなしで起動する操作（以前のセッションを `/resume` するため）だけ
- **エンドポイント (GET)**:
  - `/` — ダッシュボード HTML（新）、`/legacy` — 以前のダッシュボード HTML、`/next` — `/` へリダイレクト
  - `/api/events` — SSE イベントストリーム（transcript/translation/log/recorder_status/level/session/command/response/config/interim/summary/gcal/switch_pending）
  - `/api/status` — recorder 状態 JSON（`pending_switch`: 次の会議への切り替え待ち。無ければ `null`）
  - `/api/files` — transcript ファイル一覧 + アクティブファイル
  - `/api/transcript?file=xxx` — transcript の末尾 N 行
  - `/api/translation?file=xxx` — 翻訳ファイルの末尾 N 行
  - `/api/summary?file=xxx` — 議事録ファイル内容
  - `/api/logs` — ログ末尾 N 行
  - `/api/config` — `config.yaml` を JSON で返却
  - `/api/glossary` — 用語集（glossary.txt）を返却
  - `/api/models` — 利用可能な ASR モデル一覧
  - `/api/audio-devices` — 選択可能な音声デバイス一覧（監視スレッドが保持するスナップショット、CLI 固定情報を含む）
  - `/api/gcal-events` — Google Calendar イベント一覧（gcal_integration 有効時）。パラメータなしはポーリングのキャッシュ（今日の予定）、`?from=<ISO>&days=<1-31>` はその範囲をその場で取得（ダッシュボードの「今後の予定」）。各イベントに会議名 `meeting` を付ける
  - `/api/search?q=...` — transcript の全文検索
- **エンドポイント (POST)**:
  - `/api/command` — コマンド送信（`.clerk_command` に書き込み）
  - `/api/config` — 設定を更新（config.yaml に書き込み）
  - `/api/audio-devices/refresh` — 音声デバイスの再検出をリクエスト（次の監視ティックでキャプチャスレッドが両ストリームを閉じて再列挙、一瞬中断する）
  - `/api/glossary` — 用語集を更新
  - `/api/summary` — 議事録を生成・更新（`{file, provider?}`。`provider: "claude"` はこの回だけ `claude -p` で作り、アシスタントには頼まない）。LLM での生成が失敗したら（会議終了時の自動生成も）SSE の `alert` で `{kind: "summary_failed", file, error, message, offer_claude}` を送る。`offer_claude` は `llm_provider: api` で `api_endpoint` か `api_model` が無く、`claude` コマンドがあるときだけ true
  - `/api/summary/notify` — 議事録生成完了通知を SSE で配信
  - `/api/transcript/delete` — 行削除
  - `/api/transcript/delete-file` — ファイル削除
  - `/api/transcript/extract-meeting` — 会議セッション部分を抽出して `@meeting-name` ファイルに切り出し。同じ分に始まった同名の記録があれば、ファイル名の時刻を 1 分ずつずらす（分割も同じ）
  - `/api/transcript/split-by-silence` — 無音検出で分割
  - `/api/transcript/rename-meeting` — 会議名変更（対応する translation/summary も追従）。記録中・翻訳中の会議と、変更後の名前の記録が既にあるときは拒否
  - `/api/transcript/merge-to-daily` — 会議ファイルを日次ファイルにマージ
- **`level` イベント**: 1 秒周期で入力レベルを配信。ペイロードは `mic`/`monitor` をキーとする辞書で、キャプチャ自体が開いていない系統は `null`。各エントリは `rms`/`peak`/`crest`/`device`（実際に使用中のデバイス名）/`requested`（config が指定したデバイス名、無指定なら `null`）/`fallback`（指定デバイスが使えず自動デバイスで代替中なら true）を持つ。`crest`（= `peak / rms`）は「デバイスは開けているが音声ではなくノイズしか来ていない」状態を見分ける指標で、音声は 3〜10 以上、内蔵マイクのハムのような定常ノイズは 1〜2 に落ちる。ダッシュボードはこれを使って、`rms >= 100 && crest < 2` が 10 秒続く「定常ノイズ」警告をレベルバー上に出す（mic/monitor 共通）。`rms === 0 && peak === 0` が 30 秒続く「無音デバイス」警告は mic 限定で、生きたマイクは常にノイズフロアを持つため厳密なゼロが続くことはない、という前提に基づく。monitor は再生されている音を折り返すだけなので、何も再生していない間の厳密なゼロは正常な待機状態であり、この警告は出さない
- **UI**: ダークテーマ、transcript/翻訳/要約の3ペイン（speaker 色分け）、ログパネル、コマンドボタン、会議一覧・検索タブ、ヘッダーの入力レベルバー

### モジュール E: Google Calendar 連携（オプション、`gcal_monitor.py`）

`gcal_integration: true` の場合、Google Calendar を監視してイベント開始/終了時刻に `start_meeting` / `end_meeting` を自動発火する。

- 認証: OAuth 2.0（`clerk-util gcal-auth <credentials.json>` で初回認証、以降はトークンを `gcal_token.json` に保存して再利用）
- スコープ: `https://www.googleapis.com/auth/calendar.readonly`（読み取り専用）
- 監視対象: `gcal_calendar_id`（デフォルト `primary`）
- 前後バッファ: `gcal_buffer_seconds`（開始 N 秒前。ポーリングごとに設定から読む）/ `gcal_end_buffer_minutes`（終了 N 分後）。旧設定 `gcal_buffer_minutes` は起動時に秒へ移す（`migrate_buffer_minutes`。新しい設定があればそちらを残す）
- 開始トリガー（開始 N 秒前）が次回ポーリング（60 秒後）より前に来るときは、その時刻に起きて送る。1 秒早く起きても送る。取得に失敗したら、続けて 3 回までは 10 秒で取り直す（開始トリガーを取りこぼさない）
- 参加予定者（`attendees.json`）は、gcal が始めた会議・予定を選んで始めた会議ならその予定から取る。予定 ID の無い `start_meeting`（音声コマンドなど）は、その時点で進行中のイベントから取る。開始 N 秒前から進行中とみなし、前の会議と重なるときは開始の遅いほうを選ぶ。名前なしで始めた会議の名前（`get_ongoing_event_name`）は、実際に始まっている予定から取る（開始前の予定の名前は付けない）。会議の名前が進行中の予定と同じなら、参加予定者もその予定から取る（`release()` が返す ID）
- **連続する会議の切り替え**: 別の会議が進行中（`.clerk_session` がある）のまま次の予定の開始トリガーが来たら、すぐには始めず `PendingSwitch`（`domain/meeting_switch.py`。予定 ID・会議名・時刻・`deferred`）を 1 つだけ持って確認を待つ。会議中でなければ従来どおり `start_meeting`、再起動で復元済みの同名の会議なら送らず記録だけ
  - 待ちは `_lock`（RLock。recorder の `transcript_lock` より先に取る）で守り、変化は `on_switch_change` で SSE `switch_pending`（`PendingSwitch` の dict か `null`）に流す。`/api/status` の `pending_switch` にも載る
  - 確認の返事は `POST /api/meeting {action: switch | defer}`。`switch` は `accept_switch()`（recorder の `switch_meeting` を呼んで予定を開始済みにする）、`defer` は `deferred` にして確認の表示を止める。待ちが無ければ HTTP 200 の `{"status":"error","message":"no pending switch"}`
  - 返事が無くても、ポーリングごとに `QuietRule`（直近 `gcal_switch_window_minutes` 分の発話が `gcal_switch_max_chars` 文字以下なら静か。transcript 末尾の行から数える）を見て、静かなら自動で切り替える（`deferred` でも自動切り替えは続く）。終了トリガー（`gcal_end_buffer_minutes` 後）の `end_meeting` と、開始済みの予定がカレンダーから消えたときの `end_meeting` も、同じ `QuietRule` が静かになるまで延期する。会議開始の区切り行から N 分たつまでは静かとみなさない（始まったばかりの会議を閉じない）
  - 待ちが 2 つ重なったら後に始まる方を残し、もう一方は `skipped`。待ちの予定が消える・始めずに終わったら待ちを捨てる
  - `_begin` が予定の開始を記録する共通の入口: 前の会議の予定（`started`）を `ended` に、開始時刻を過ぎた未処理の別の予定を `skipped` にし、待ちを捨てる
  - 同じ名前の予定が続くとき、前の予定が始めた会議とは別の回として切り替える（再起動で復元した会議と区別する）
  - 利用者が会議を終えた・予定 ID なしで会議を始めたときは `release()` で前の予定（`started`）を `ended` にする。関係のない会議を、前の予定の終了時刻で終えないため。始めた会議の名前が進行中の予定と同じなら、その予定に結び直す
  - 予定を選んで始める（`POST /api/meeting {action: start, event_id}`）は `claim(event_id)` で同じ `_begin` を通し、予定の開始時刻に二重に始めない。参加予定者もその予定から取る（`get_event_attendees`）。会議中に `event_id` を付けるとエラー
- Transcript ファイル名に予定タイトルが `@meeting-name` として付与される
- スレッドは `gcal-monitor`（daemon スレッド）
- 範囲取得（`GCalMonitor.fetch_range`）はダッシュボードのリクエストのスレッドで動く。ポーリングの service はスレッド安全でないので共有せず、認証情報から毎回 service を作る

依存: `google-auth-oauthlib`, `google-api-python-client`（`uv sync --extra gcal` で追加）

### モジュール F: AI Console（AI アシスタントを PTY 上で動かす、`_daemon_console.py`）

ダッシュボードの「AI アシスタントの画面」（下部のドロワー、または表示の切り替えで中央）で、AI アシスタント（`claude` / `codex`）を PTY 上で動かし、会議の文字起こしを監視させて生成物を書かせる。

- **PTY セッション**: `_daemon_console.py` が子プロセスを PTY 上で起動し、`pyte.Screen` の 10000 行仮想 grid（`VIRTUAL_ROWS`）に描画内容を蓄積する。`_daemon_console_render.py` が grid を配信用の差分ペイロードに変換する
- **起動**: 会議開始時（`auto_analyze: true`）、会議開始モーダルのチェック、または右ペイン「AI のアドバイス」タブのボタンで起動。起動コマンドは `ai_assistant_command` + `ai_assistant_args`（`domain/ai_assistant.py` の値オブジェクトで保持）、起動ディレクトリはその回のフォルダ（「データディレクトリ」節）。`ai_assistant_workdir`（会議ごとの上書きは `DATA_DIR/meeting.yaml` の `meetings[].workdir`、`domain/meeting_config.py` で表現）は参考フォルダとして `--add-dir` で渡す
- **会議ごとの設定**（`GET /api/meeting-settings?meeting=…` / `POST /api/meeting-settings`、`_daemon_dashboard_js_meeting_settings.py`）: GET は会議ごとの `analyze` / `publish` / `workdir` / `publish_to` / `notion_url` / `publish_advice` / `context`（会議のメモ。複数行の文字列）と一致したルール（`shared` はほかの会議にも当たるルールか）。POST `{meetings, set}` は `MeetingSettings.parse` で検証し、`MeetingConfig.apply` で会議ごとに書く（会議名だけのルールは更新、広いルールに一致していれば値を写した `^名前$` を直前に挿入、無ければ末尾）。localhost のみ。`publish_advice` が真なら clerk-meeting-helper が会議中の Advice を公開先にも載せる。`context` は `/api/meeting-config/resolve` でも返り、clerk-meeting-helper が起動時に会議の前提として読み、書かれた URL を監視前に読む（端末への初期プロンプトは変えない。改行で送信されるため）。`analyze` は3状態: 未指定（`None`、新しいモーダルの「既定」）は `auto_analyze` に従い、真は `auto_analyze` が無効でも起動し、偽は有効でも起動しない（`_maybe_start_analysis`）。会議開始モーダル・clerk-practice の `POST /api/meeting {analyze}` はこの回だけの上書きで、`MeetingSession.analyze`（メモリ上のみ）に持つ。`GET /api/meeting-config/resolve` は進行中の会議の名前ならこの上書きを返し、無ければ設定の値（未指定は真）を返す。進行中の会議の transcript に対する手動の `POST /api/console/start` は、この回の上書きや会議設定がオフでも上書きを真にする（手で頼んだのにスキルが監視しないことを防ぐ）。以前のモーダルは単独保存で `analyze: true` を書いていたので、その会議はいまは「オン」として扱われる（README のアップグレード時の注意）
- **初期プロンプト**: TUI 準備完了後に `ai_assistant_init_prompt`（デフォルト `/clerk-meeting-helper {transcript}`）を PTY に送る。`{transcript}` / `{meeting}` はアクティブなファイルパスに置換される
- **生成物**: アシスタントは `advice-<stem>.md`（未解決の提案、上書き更新）と `analysis-<stem>.md`（確定した事実、追記）の2種類を書く。ダッシュボードの右ペインは `[議事録][AI のアドバイス]` の2タブで、AI のアドバイスのタブが提案（上）と分析（下）を並べる。表示を「議事録・AI のアドバイスを大きく」にすると右ペインが中央に来て、提案と分析を 2 カラム（狭いときは上下）に並べる。
  どちらも Markdown なので、サーバが `markdown-it-py` で HTML に起こして配る（`_markdown.py`）。生成物は AI が書いた任意テキストなので、レンダラは `html: False` でソース中の生 HTML を実体参照に落とす。SSE の `advice` / `analysis` は どちらも**全文の HTML**を送る——差分だけを単独で Markdown として解釈できないため
- **セッションのライフサイクル**: 回（transcript）ごとに起動し直す。別の回の transcript で動くアシスタントは止めて新しい会話で起こすので、会話が回をまたがず、議事録が前の回の内容を取り込まない。会議終了では止まらない（その回の議事録をそのまま頼める）。停止は「AI のアドバイス」タブの「止める」のみ（`start_console_for`、`_daemon_console_meeting.py`）
  - 起動のたびに `--session-id`（uuid）を振り、transcript の basename → `ServedConsole(workdir, session_id, argv)` を `served` に控える（メモリ上のみ。`/resume` で拾い直す `send_prompt=False` は付けず控えない）
  - **議事録の依頼先**（`request_summary_from_console`）: ① コンソールがその transcript を見ていれば PTY に頼む ② 控えがあってコンソールが別の回に移った・止まったなら、前の回の会話を `claude -p --resume <session-id>` で裏で再開して書かせる（`_daemon_console_handoff.py`）③ どちらでもなければ従来の LLM 要約に落とす。② が失敗した（終了コード ≠ 0・15 分のタイムアウト・summary が出来ていない・想定外の例外）ときも LLM 要約に落とす。② は claude 専用（session-id を振って `served` に控えるのが claude だけ）で、ほかのアシスタントは ③ の LLM 要約になる。① で頼んだ議事録が書き上がる前に次の会議の起動で PTY を止めたときは、② と同じ裏の再開に引き継ぐ（控えが無ければ LLM 要約）
  - 裏の再開の argv は PTY の argv から `--session-id` を除き、`-p --resume <id> --permission-mode acceptEdits --output-format json` を足して、`--` の後ろに依頼文を置く（`--allowedTools` が可変個の値をとるため。公開先があれば `--allowedTools` に公開用の MCP サーバーだけ足す）。環境変数は PTY と同じ `child_env()`、cwd は控えた workdir。会議ごとの `publish` が真なら公開も頼み、出力 JSON の `result` から URL を拾って完了通知に載せる（公開に失敗しても summary があれば LLM 要約には落とさず通知だけ）
  - recorder 側は `_close_meeting`（終了マーカー・録音先を戻す・セッションと `SESSION_FILE` を片づける。会議中でなければ `None`＝何もしない。再起動で復元され session が無く `SESSION_FILE` だけ残る会議も閉じる）と `_spawn_finish`（仮登録の本登録 → `auto_summary`、別スレッド）に分かれ、`switch_meeting`（`switch_meeting <名前>` コマンド）は「前を閉じる → 次を始める → 前の仕上げを回す」の順で動く
- **エンドポイント**: `_daemon_dashboard_ops_console.py` が `/api/console`（GET）、`/api/console/start` / `/api/console/stop` / `/api/console/input` / `/api/console/resize`（POST）、および 会議アシスタントスキルの会議別起動ディレクトリ設定エンドポイントを提供する
- **フロントエンド**: `_daemon_dashboard_js_console.py` が AI Console の描画・キー入力・起動ディレクトリ設定 UI を実装する（新しいダッシュボードも描画とキー入力を流用し、起動・停止・切り替えは `_daemon_dashboard_next_js_right.py` が持つ）
- **役割ごとに1つ**: コンソールは役割（`ConsoleRole`: assistant / talk）ごとに1つ。`get_console(role)` で取り、`/api/console*` は `role` を受け付け（省略は assistant）、SSE のペイロードにも `role` を載せる。ダッシュボードの下部のドロワーは「AI アシスタントの画面」と「Claude と会話 の画面」の2タブ（端末は 1 つの描画を置き場所だけ移す）で、talk 側は talk mode の engine が `console` のときだけ使う
- **既知の制約**: alt-screen は実装していないため、Console 内で `less` / `vim` を開くと表示が崩れる

### モジュール G: Claude talk mode（音声で Claude と議論する、`_daemon_talk.py`）

- **engine の分割**: 共通の driver と、会話の担い手（engine）に分ける。`_daemon_talk_engine.py`（`TalkContext` / `TalkEngine` Protocol / `make_engine`）、`_daemon_talk_console.py`（`ConsoleEngine`: talk コンソールを起動して `/clerk-talk` を送る。既定）、`_daemon_talk_headless.py`（`HeadlessEngine`: 従来の `claude -p`）。`talk_engine` で選ぶ
- **用語集**: 開始モーダルのチェック（`POST /api/talk-mode` の `glossary`、既定 true）。false の会話では `TalkDriver.uses_glossary` が false になり、`_process_transcribe_item` / monitor の文字起こしは `GlossaryReplacer` を通さない。`snapshot()["glossary"]` を見て clerk-talk skill は `/api/glossary` を読まない。talk mode 外では常に true
- **早めの返事**: 開始モーダルのチェック（`POST /api/talk-mode` の `early_reply`、既定 true）。`snapshot()["early_reply"]` を見て clerk-talk skill は、true なら `/api/watch` に `interim=1` を付けて確定前の文字から `after` なしで返事を出し、false なら確定行を待って常に `after` を付ける
- **作業ディレクトリ**: 開始時の指定（開始モーダル、`POST /api/talk-mode` の `workdir`）→ `talk_workdir` → `ai_assistant_workdir` → `DATA_DIR/workspace`（`domain/ai_assistant.py` の `default_workdir()`。空のフォルダを作る。ホームだと Claude が鍵や他のリポジトリまで読めるため使わない）の順。開始時に明示した場所が無ければ開始しない。console engine は、talk コンソールが別のディレクトリで動いていれば起動し直す
- `TalkDriver`（`_daemon_talk.py`）: 状態とターン制御。`[自分]` 行を受け取り、Claude が応答を生成中なら溜めて、応答の確定後にまとめて送る。応答は text ブロックが届くたびに `[Claude]` 行として transcript に書き（改行は空白にまとめる）、`TtsPlayer` に渡す。`[自分]` 行のあと、無音（`on_voice` の声・`[自分]`/`[相手]` 行・Claude の読み上げの鳴り終わりのいずれも無い時間。`speaking()` や再生中は数え直す）が `talk_filler_sec` 秒続いたら短いつなぎ（「うーん」「えーっと」など、直前と違うものをランダム）を読み上げる（言語は `heard_language`（いまの聞き取りの言語）。会話の言語と違えばブラウザで読む。1回の返事待ちに1回まで、前のつなぎから `FILLER_COOLDOWN_SEC`（30 秒）は空ける。transcript には書かない。開始直後は挟まない）。`talk_stop_words` を含む `[自分]` 行が来たら、読み上げ中（`TtsPlayer.is_busy()`）なら `TtsPlayer.interrupt()` で途中で止めて engine の `on_interrupt` に止めた文を渡す。何も話していなければ止めるものが無いので、`wants_idle_interrupt` が真の engine（headless: 生成中のターンの残りを捨て、注記を付けて claude に送る）にだけ伝える。console engine に伝えると、制止の言葉への返事の `/api/say` まで `interrupted` で止めてしまうため。talk mode 中は `is_suppressed("monitor")` が真になり、monitor の文字起こしを捨てる
- `ClaudeTalkProcess`（`_daemon_talk_claude.py`）: `claude -p --input-format stream-json --output-format stream-json` を常駐させる。`--setting-sources ""` と `--strict-mcp-config` でユーザーの hooks・プラグイン・MCP を読ませず、`--tools` で使えるツールを絞る。`assistant` イベントの text ブロックを届いた順に渡し、`result` イベントでターンの終了を知らせる
- `_daemon_talk_prompt.py`: 会話言語の決定（`talk_language` → `translate_language`。TTS が非対応なら TTS の既定言語）と system prompt の組み立て（同梱 `talk_prompts/<lang>.md` → `## Persona` → `## Topic`）
- `TtsPlayer` / `TtsBackend`（`_daemon_tts.py`）: 文単位に分け、合成スレッドと再生スレッドでパイプライン化する。バックエンドは対応言語と既定言語を持つ。最初のバックエンドは `VoicevoxBackend`（`_daemon_tts_voicevox.py`、HTTP）。`check()`（開始時と試聴時）で、同梱の `voicevox_dict.tsv`（VOICEVOX が読み誤る語の表記・読み・アクセント核）のうちエンジンのユーザー辞書に無い表記だけを `POST /user_dict_word` で足す。登録済みの表記（ユーザーが直した読みを含む）は上書きしない。辞書の更新に失敗しても読み上げは続ける
- `TalkPersona`（`domain/talk_persona.py`）: `talk_personas` の1件。`null` → 既定、`""` → なし、名前 → その persona（無ければ既定）
- 経路（`_daemon_talk_route.py` の `PipeWireRoute` / `NullRoute`）: 開始時に会議アプリを選ぶと、読み上げを `pw-cat` の名前付きストリーム（`_daemon_tts_pipewire.py`、常駐させて書き込む）から流し、`pw-link` でそのアプリのマイク入力につなぐ。daemon 自身の入力は候補とリンク先から除外し、アプリがマイクを開き直したら監視がつなぎ直す。macOS と Windows は `DeviceRoute`: 候補は出力デバイス（Windows はホスト API ごとの重複を避けて WASAPI のものだけ）で、選んだデバイス（会議アプリのマイクにした BlackHole 16ch など）と `talk_output_devices`（空ならデフォルト出力）の両方に `DeviceSink` が文ごとに鳴らす。マイクの音は利用者が同じデバイスに流し（macOS は LadioCast など、Windows は「このデバイスを聴く」）、OS が足し合わせる。声の出口は経路の `make_sink(app)` が作る。どちらも無い環境は `NullRoute`（選択不可）。`GET /api/talk-route-targets` が候補、`POST /api/talk-mode` の `route` が選択、状態は `snapshot()["route"]`
- エコー除去（`domain/talk_echo.py` の `EchoFilter` / `SpokenSpan`）: 手元で鳴らした Claude の声は monitor にも入る。`TtsPlayer.set_on_played(fn)`（`TalkDriver` がプレーヤー作成後に設定）が、1文を鳴らし始めるたびに `(text, start, end)` を知らせ、`TalkDriver` が `EchoFilter.record` に積む（開始ごとに `talk_echo_tail_sec` から作り直す）。届け先ありのときだけ `is_suppressed("monitor")` が偽になり monitor を文字起こしに戻す（`[相手]`）。`_process_transcribe_item` が `TalkDriver.is_echo(source, seg_start, seg_end, text)` を尋ね（`seg_start` は VAD スレッドが確定時に `VADSegmenter.voice_onset()` で測ってキューに載せる。`time.time() - 長さ` からプリロールの分を除いた、声の開始時刻）、区間が読み上げ中から終了後 `talk_echo_tail_sec` までに重なれば、本文に関わらず書かずに捨てる（短い返事や相槌は文の類似では見分けられず漏れたため、時間だけで判定する。読み上げ中に相手がかぶせた発言も失われるが許容する。判定は VAD が測った区間の開始時刻で行い、`talk_echo_tail_sec`（既定 0.3 秒）は出力と録音の遅れ分だけ。Claude の直後に無音を挟まず相手が話し始めると VAD が1区間にまとめるため、その区間は捨てられる）。届け先なしでは従来どおり monitor を丸ごと捨てる。monitor の中間文字起こしは、届け先なしの talk mode 中と、届け先ありで読み上げ（終了後 `talk_echo_tail_sec` まで）と重なる間は作らない（`TalkDriver.hides_interim`）。確定行を Claude の声として捨てたときも `interim_clear` を送る
- 発音フィードバックの gate: お手本の音声を学習者の試行として解析しないよう、`_process_transcribe_item` は mic のセグメントを `PronounceDriver.offer` に渡す前に `TalkDriver.clear_part()` を尋ねる（キューには声の開始とプリロールの秒数が載り、音声の頭はその差。`_PlaybackSpan` が実際に鳴った区間を文ごとに履歴で持つ）。重なりは声の開始から見る（お手本の直後に言い始めるとプリロールだけが tail に掛かり、そこを切ると文頭の弱い子音が消えるため、その場合は切らずに渡す）。声が読み上げ区間（終了後 `talk_echo_tail_sec` まで、鳴っている途中ならその先すべて）と重なるときは、音声全体のうち重ならない最長の部分だけを切り出して渡し、attempt に `trimmed: true` を付ける。丸ごと捨てると、お手本に続けて言った試行が届かない。切り出した残りが `PRONOUNCE_MIN_CLEAR_SEC`（末尾の無音 + 0.5 秒）未満なら渡さず、その旨を INFO で残す
- 発音フィードバックの英語（`domain/english_accent.py` の `EnglishAccent`）: 英語の課題は、アームのたびに `english_accent` を読み（`accent_setting`）、その英語の espeak（`en-us` / `en-gb`）で期待列を作る。英音の期待列には、VCTK の RP の話者でモデルが出す記号に合わせた寄せ（`_GB_EXPECTED`。`əʊ→oʊ`、`iə→i`、`eə→e`、`ɜː→ə`、語末の `ɪ→i`、t/d/n の後の `j` を米音に j が無い語でだけ落とす）を当てる。英音の判定はゲート（PER 15%）を通っていない（piper の声で 20.60%）ので、`pronounce_british` が偽なら英語のアームを `ArmError("accent_unsupported")` で断る（日本語の課題は影響を受けない）。アームの応答と `GET /api/pronounce` に `accent` を載せる（アーム済みならその課題の英語、未アームなら設定の英語。日本語の課題には載せない）。clerk-practice はこれを見て発音記号を書く
- 発話中の判定（`TalkDriver.on_voice` / `on_interim` / `clear_interim` / `speaking` / `interim_texts`）: monitor は中間文字起こしに文字が出るたびに（`on_interim`）、mic は VAD スレッド（`_vad_thread_for_queue`）が `segmenter.in_speech` の間 0.5 秒ごと（`MIC_VOICE_INTERVAL_SEC`、`mic_voice_due`。mic のミュート中と PTT / コマンドモード中は呼ばない）に `on_voice(source)` で時刻を記録し、その source の確定行を処理し終えたら（書いたか捨てたかに関わらず）`clear_interim` で消す。確定行がノイズとして捨てられて消されない場合に備え、`SPEAKING_STALE_SEC`（4 秒）更新が無ければ話し終えたとみなす。Claude の声と重なる区間は `hides_interim` で中間文字起こしを作らないので、Claude 自身の声では立たない（mic への回り込みは除外しない。イヤホン前提）。talk mode 中は `interim_transcription` が無効でも中間文字起こしを動かす（表示・翻訳はしない）。monitor は届け先ありのとき（`TalkDriver.routed`）だけ、mic は talk mode 中ずっと（ミュート中と PTT / コマンドモード中を除く）作る。mic の中間はダッシュボードに出さない。`on_interim(source, text)` は source ごとに最新の文字を持ち、`clear_interim` で時刻と一緒に消す。`say()` は talk mode 中、届け先ありなら `speaking()` が空になるまで、届け先なしなら `speaking()` に `mic` が含まれなくなる（ユーザー自身が話し終える）まで、最長 `talk_floor_wait_sec` 待ってから `[Claude]` 行を書いて読み上げる（待つ間に talk mode が終われば話さない）。待つ間に `[自分]`・`[相手]` 行が届いたら（届け先なしでも同じ）（`on_self_line` / `on_other_line` で数える）、話題が変わったかもしれないので話さずにその行を返す。`/api/say` は `{"status": "held", "heard": [行…]}` を返し（console engine。skill が言い直すかを判断する）、headless engine には `on_held` で伝える（生成中のターンの残りを捨て、`HELD_NOTE` に行を添えて claude に送る）。つなぎの一言も誰かが話している間は挟まない。届け先ありでは、待ち終えたあと本文の前に一声（`probe_phrase`。「あの、」）を鳴らし、鳴り終えてから `talk_echo_tail_sec` + `PROBE_WAIT_SEC`（0.5 秒）黙る。その間に monitor の声のフレーム（VAD スレッドが `on_monitor_voice` で 30ms ごとに記録。Claude の読み上げ区間と重なるフレームは数えない）が `PROBE_VOICE_FRAMES` 以上あれば、誰かと話し出しが重なったとみなし、`yield_phrase`（「すみません、お先にどうぞ。」）を `[Claude]` 行として書いて読み、本文は話さない。相手が黙ってその発言が届くまで（最長 `talk_floor_wait_sec` + 3 秒）待ち、届いた行を held で返す（届く前なら `heard` は空）。読み上げ中の monitor は Claude の声と分けられないので、Claude が黙る間を作って確かめる。1対1（届け先なし）では行わない。届け先があっても monitor をミュートしている間（`TalkDriver(monitor_muted=…)`。録画のために声を流すだけの1人の練習など）は相手の声を聞いていないので1対1と同じに扱い（`_with_others()` が偽）、一声を出さず、`lang` の文・つなぎはブラウザで読み、Claude 宛てでない `[自分]` 行にもつなぎを仕掛ける`GET /api/speaking` が `{"speaking": bool, "sources": [...], "interim": {source: 確定前の最新の文字}}` を返す（localhost のみ。`interim` は `speaking()` に含まれる source だけ。skill が話の途中から返事を組み立てるのに使う）
- piper の読み上げ（`_daemon_tts_piper.py` の `PiperBackend`。`piper` extra）: `TtsPlayer.set_foreign` に渡した backend の言語（en）で、VOICEVOX の言語でない `lang` 付きの文は、合成スレッドで piper が合成し、VOICEVOX の音と同じ再生経路（届け先ありなら pw-cat）で鳴らす。ブラウザより先に使う。モデル `en_GB-vctk-medium`（VCTK、109 話者）は `DATA_DIR/piper/` に初回ダウンロードし、talk の開始ごとに別スレッドで読み込む（`synthesize` は読み込みを待つ）。話者は `talk_piper_voice`（`random` なら開始ごとにランダム、`random:<ACCENTS の名前>` ならその中からランダム、無い話者名もランダム。`recommended:<RECOMMENDED の名前>` ならそのなまりの癖の少ない声（1 話者モデル、または `モデル#話者`）で読む）。`PiperBackend.standard` が真の間は、`english_accent` の `TEACHER`（american は `RECOMMENDED` の米音と同じ、british は RP の声だけ。開始ごとに 1 つ。初回にダウンロード）で読む。clerk-practice が発音の練習で `POST /api/talk-voice {standard}`（`TalkDriver.set_standard_voice`。talk mode 外・piper 無しでは `piper: false`）で切り替える。piper が無い・合成に失敗した文は下のブラウザ、ほかの参加者がいる間（届け先ありで monitor がミュートでない。ブラウザの音は届かない）は VOICEVOX に回す
- ブラウザの読み上げ（`_daemon_talk_speech.py` の `BrowserSpeech`、`domain/talk_speech.py` の `SpeechTab` / `estimate_speech_sec`）: `/api/say` の `lang` が読み上げの言語（VOICEVOX）と違う文は、届け先なしの talk mode ではダッシュボードのブラウザ（`speechSynthesis`）で読む。`TtsPlayer.set_remote` に渡した `RemoteSpeaker` が、合成スレッドを素通りした文（`pcm=None`）を再生スレッドで受け取るので、VOICEVOX の文と同じキューで送った順に鳴り、`is_busy()` / `interrupt()` / `close()` もそのまま効く。タブは `POST /api/talk-speech/ready {tab, langs}` で名乗り（開いたとき・声の一覧が変わったとき・30 秒ごと・`transcript` イベントで 10 秒以上空いたとき。利用者の操作が一度も無いページは名乗らない。`pagehide` で `langs: []` を送って取り下げる）、daemon は最後に名乗ったタブにだけ SSE `talk_speak {id, tab, text, lang}` を送る。タブは `onend` / `onerror` で `POST /api/talk-speech/done {id}` を返す。done が見積もり（8 文字/秒）+ 5 秒で来なければ次の文へ進み、そのタブを名乗り直すまで使わない。制止（`interrupt`）では `talk_speak_cancel {id, tab}` を送る。60 秒名乗りが無い・その言語の声が無いときは、VOICEVOX の言語でない文は鳴らさず `talk.browser_speech_unavailable` を `snapshot()["error"]` に出す（母語なまりのお手本になるため）。ほかの参加者がいる間は使わない（`set_remote` の `usable`）。聞き取りの言語が会話の言語（ja）と違う間は、`lang` の無い文でもかな・漢字を含まなければその言語の文としてブラウザで読む。`on_played` の区間は見積もりで知らせる
- 語学の練習（`clerk-practice` スキル）: talk の Claude が練習用の会議（`POST /api/meeting`、`analyze: false`）を作り、`POST /api/generated` で Advice / Analysis を書く。ダッシュボードは Advice / Analysis の描画後、`🔊` で始まる段落・リスト項目・引用に `.say` を付け、クリックで読み上げる。言語は行頭の `🔊[en]` のタグ（表示からは消す。`🔊[en|文] 問題1` は「問題1」とだけ見せて `|` の後ろを読む。ヒアリングの出題で綴りを伏せる）、無ければ `#langSel`（`/api/status` の `language`）。`ja` / `auto` のときにかな・漢字の無い文は `en` とみなす（`_daemon_dashboard_js_speech.py`）。新ダッシュボードは AI タブの本文の `/θ/`・`/θɪŋk/` のような発音記号（コード・リンクの中を除く。英字だけの記号は2文字まで）を `/mouth?ipa=…` へのリンクにする（`nxLinkifyText`・`nxIpaLink`、タブ名 `shadow-clerk-mouth` で使い回す）。`GET /mouth` は同梱の `mouth_chart.html`（英語の口のかたち図鑑。読み上げの声は `GET /api/config` の `english_accent` に合わせる〔british なら en-GB、無ければほかの英語の声。設定を読めなければ en-US〕。日本語のみ）を返し、`?ipa=` が1音ならその音を、2音以上なら単語として口の動きを再生する。`&word=`（記号の直前の英単語か、表の同じ行の1列目）があれば、再生と同時にブラウザの `speechSynthesis` で読む（時刻は取れないので同時に始めるだけ。開いた直後はブラウザが読み上げを許さず、ボタンを押してから鳴る）。1音のときは例の語を「🔊 聞く」で読む
- API: `GET/POST /api/talk-mode`、`GET /api/talk-route-targets`、`GET /api/speaking`、`POST /api/say`（`after`（skill が最後に読んだ行の時刻）より後の `[自分]`・`[相手]` 行が届いていれば、話さずに held で返す。`lang` 付きはブラウザで読む。`display` 付きは transcript の `[Claude]` 行にだけ `display` を書き、声・echo・`on_played` は `text` のまま。`text` の中の `<en>…</en>` のような言語タグの区間はその言語の文として、外は `lang` の文として、続けて `TtsPlayer` に渡す（`domain/talk_speech.py` の `SayText`。知らない言語・閉じていないタグは error。transcript にはタグを外して書く））、`POST /api/talk-voice`（英文を標準の声で読むか）、`POST /api/talk-speech/ready`、`POST /api/talk-speech/done`、`POST /api/language`（検出言語の切り替え。`ja` などの既知の言語コードか `auto` だけを受け付ける。talk の skill がユーザーの希望で使う）、`POST /api/talk-end`（読み上げ中の文を言い終えてから talk mode を終える。talk の skill が会話を終えるときに使う。`_daemon_dashboard_ops_talk.py`、localhost のみ）。状態は `/api/status` の `talk`

```mermaid
sequenceDiagram
    participant U as ユーザー（マイク）
    participant R as Recorder
    participant T as TalkDriver
    participant C as claude -p（常駐）
    participant V as VOICEVOX
    U->>R: 発話 → Whisper
    R->>R: talk mode 中は monitor 行を捨てる
    R->>T: [自分] 行
    T->>C: user メッセージ（生成中に届いた行はまとめる）
    C-->>T: result
    T->>R: [Claude] 行を書く
    T->>V: 文ごとに合成 → 再生
```

## アーキテクチャ図

### システム全体構成

```mermaid
graph TB
    subgraph recorder["clerk-daemon"]
        capture["Audio Capture<br/>(Mic + Monitor)"]
        vad["VAD Segmenter<br/>(webrtcvad)"]
        transcriber["Transcriber<br/>(faster-whisper)"]
        vcmd["Voice Command<br/>Detector"]
        replacer["Glossary Replacer<br/>(glossary.txt)"]
        cmdwatch["Command Watcher<br/>(.clerk_command)"]
        ptt["Key Listener<br/>(Push-to-Talk)"]
        translateloop["Translate Loop"]
        dashboard["Dashboard Server<br/>(HTTP + SSE)"]
        filewatcher["FileWatcher<br/>(SSE Broadcaster)"]
    end

    util["clerk-util<br/>(データ操作)"]

    llm["llm_client.py<br/>(api / claude / libretranslate)"]
    i18n["i18n.py<br/>(多言語対応)"]
    browser["Browser<br/>(Dashboard UI)"]

    subgraph data["Data Directory"]
        transcript["transcript-*.txt"]
        summary["summary-*.md"]
        config["config.yaml"]
        clkcmd[".clerk_command"]
        session[".clerk_session"]
        glossary["glossary.txt"]
    end

    capture --> vad
    vad --> transcriber
    transcriber --> vcmd
    transcriber --> replacer
    replacer --> transcript
    vcmd --> llm
    cmdwatch --> clkcmd
    ptt --> vcmd
    translateloop --> llm
    dashboard --> browser
    browser --> dashboard
    filewatcher --> transcript
    filewatcher --> browser
    util --> data
    llm --> config
    llm --> glossary
    i18n --> config
    i18n --> recorder
    i18n --> llm
```

### スレッドアーキテクチャ

```mermaid
graph TB
    main["Main Thread<br/>(Recorder.run)"]

    mic["audio-capture<br/><i>mic/monitor の sounddevice InputStream を<br/>1 スレッドで開き、途絶・出力先変更を監視して再接続</i>"]
    mon["monitor-backend<br/><i>sounddevice で monitor を開けない場合のみ起動<br/>PipeWire/PulseAudio subprocess、フレーム途絶を監視して再接続</i>"]
    vadm["vad-mic<br/><i>mic_queue → VADSegmenter</i>"]
    vadmon["vad-monitor<br/><i>monitor_queue → VADSegmenter</i>"]
    trans["transcribe<br/><i>faster-whisper + 音声コマンド検出</i>"]
    interim["interim-transcribe<br/><i>tiny model → SSE broadcast</i>"]
    cmd["cmd-watch<br/><i>.clerk_command ファイル監視</i>"]
    key["key-listener<br/><i>pynput/evdev Push-to-Talk</i>"]
    tl["translate-loop<br/><i>transcript diff → llm_client</i>"]
    fw["file-watcher<br/><i>ファイル差分検出 → SSE broadcast</i>"]
    dash["dashboard-server<br/><i>ThreadingHTTPServer port 8765</i>"]
    talkc["talk-claude<br/><i>talk mode 中のみ。常駐 claude の stdout を読み、応答を TalkDriver へ</i>"]
    synth["tts-synth<br/><i>talk mode 中のみ。文ごとに VOICEVOX で合成</i>"]
    play["tts-play<br/><i>talk mode 中のみ。合成済み音声を出力デバイスへ再生</i>"]

    mq([mic_queue])
    moq([monitor_queue])
    tq([transcribe_queue])
    iq([interim_queue])

    main -->|spawn| mic
    main -->|spawn| mon
    main -->|spawn| vadm
    main -->|spawn| vadmon
    main -->|spawn| trans
    main -->|spawn| interim
    main -->|spawn| cmd
    main -->|spawn| key
    main -->|spawn| fw
    main -->|spawn| dash
    dash -.->|talk mode 開始時| talkc
    dash -.->|talk mode 開始時| synth
    synth --> play
    trans -.->|"[自分] 行"| talkc

    mic --> mq
    mon --> moq
    mq --> vadm
    moq --> vadmon
    vadm --> tq
    vadmon --> tq
    vadm -.->|if interim| iq
    vadmon -.->|if interim| iq
    tq --> trans
    iq --> interim
```

> `stop_event.set()` で全スレッドに停止を通知

### 音声キャプチャ → 文字起こしフロー

```mermaid
sequenceDiagram
    participant Mic as Microphone Device
    participant Mon as Monitor Device
    participant Q as mic_queue / monitor_queue
    participant VAD as VADSegmenter (webrtcvad)
    participant TQ as transcribe_queue
    participant Whisper as Transcriber (faster-whisper)
    participant WR as WordReplacer
    participant File as transcript ファイル
    participant FW as FileWatcher
    participant Browser as Browser (Dashboard)

    rect rgb(240, 248, 255)
        Note over Mic, Q: 音声キャプチャ
        Mic->>Q: PCM frame (30ms, int16) via sounddevice callback
        Mon->>Q: PCM frame (30ms, int16) via PipeWire/PulseAudio
    end

    rect rgb(245, 245, 220)
        Note over Q, VAD: VAD セグメンテーション
        Q->>VAD: frame
        VAD->>VAD: webrtcvad.is_speech(frame)
        alt 発話検出 (speech frames >= 10)
            VAD->>VAD: 音声フレームを蓄積
            alt 無音検出 (silence frames >= 30) or 最大30秒
                VAD->>TQ: (segment, timestamp, label, command_mode)
            end
        end
    end

    rect rgb(255, 245, 238)
        Note over TQ, File: 文字起こし
        TQ->>Whisper: segment
        Whisper->>Whisper: model.transcribe(audio)
        Whisper->>Whisper: ハルシネーション フィルタリング
        alt label == "mic" かつ 音声コマンド検出
            Whisper->>Whisper: _check_voice_command() / _match_command_body()
            Note right of Whisper: 音声コマンドの場合は<br/>ファイル書き込みをスキップ
        else 通常の発話
            Whisper->>WR: text
            WR->>WR: glossary.txt の reading 列で置換(長さ降順)
            WR-->>Whisper: corrected text
            Whisper->>Whisper: kana_hint: 音と読みが食い違う語に (音のかな?) を添える（ja のみ）
            Whisper->>File: append "[HH:MM:SS] [自分/相手] text"
            Whisper->>Whisper: print (ターミナル表示)
        end
    end

    rect rgb(240, 255, 240)
        Note over FW, Browser: ダッシュボード更新
        FW->>File: poll diff (1秒間隔)
        FW->>Browser: SSE event: "transcript" {data: new lines}
    end
```

### 音声コマンド検出・実行フロー

```mermaid
sequenceDiagram
    actor User
    participant Key as KeyListener (pynput/evdev)
    participant VAD as VADSegmenter
    participant Trans as Transcriber
    participant Match as VoiceCommand Matcher
    participant Exec as Recorder (_execute_command)
    participant LLM as llm_client.py (match-command)
    participant FS as FileSystem

    rect rgb(240, 248, 255)
        Note over User, FS: Push-to-Talk 方式
        User->>Key: Menu キー押下
        Key->>VAD: command_mode = True
        User->>User: コマンド発話 (例: "会議開始")
        VAD->>Trans: (segment, command_mode=True)
        Trans->>Trans: transcribe → "会議開始"
        Trans->>Match: _match_command_body("会議開始")
        alt 組み込みコマンドにマッチ
            Match-->>Exec: "start_meeting"
        else カスタムコマンドにマッチ
            Match-->>Exec: "custom_exec <action>"
        else LLM フォールバック
            Match->>LLM: match-command {text, commands}
            LLM-->>Match: {command, confidence}
            alt confidence >= 80
                Match-->>Exec: matched command
            else confidence < 80
                Match->>FS: アラート表示
            end
        end
        User->>Key: Menu キー離す
        Key->>VAD: command_mode = False (1.5秒の猶予あり)
    end

    rect rgb(245, 245, 220)
        Note over User, FS: プレフィックス方式
        User->>User: "クラーク、翻訳開始"
        VAD->>Trans: (segment, command_mode=False)
        Trans->>Trans: transcribe → "クラーク、翻訳開始"
        Trans->>Match: _check_voice_command()
        Match->>Match: VOICE_CMD_PREFIX regex で "クラーク" を除去
        Match->>Match: 残り "翻訳開始" を VOICE_COMMANDS とマッチ
        Match-->>Exec: "translate_start"
    end

    rect rgb(255, 245, 238)
        Note over Exec, FS: コマンド実行
        alt start_meeting
            Exec->>FS: 新規 transcript-YYYYMMDDHHMM.txt 作成
            Exec->>FS: .clerk_session に保存
            Exec->>FS: "--- 会議開始 ---" マーカー書き込み
        else end_meeting
            Exec->>FS: "--- 会議終了 ---" マーカー書き込み
            Exec->>FS: .clerk_session 削除
            Exec->>FS: output_path をデフォルトに戻す
        else set_language
            Exec->>Trans: language = lang
        else translate_start
            Exec->>Exec: _translate_loop スレッド起動 / .clerk_command に書き込み
        else custom_exec
            Exec->>FS: subprocess.Popen(action, shell=True)
        end
    end
```

### ダッシュボード通信フロー

```mermaid
sequenceDiagram
    participant B as Browser
    participant DH as DashboardHandler (HTTP Server)
    participant FW as FileWatcher
    participant Rec as Recorder
    participant TF as transcript ファイル
    participant Cfg as config.yaml

    rect rgb(240, 248, 255)
        Note over B, Cfg: 初期ロード
        B->>DH: GET /
        DH->>DH: _serve_html() i18n展開 + I18N JSON注入
        DH-->>B: HTML + JS + CSS
        B->>DH: GET /api/status
        DH-->>B: {running, session, model, language}
        B->>DH: GET /api/files
        DH-->>B: {transcript_files, translation_files, active}
        B->>DH: GET /api/transcript?file=xxx
        DH-->>B: 末尾 50 行
    end

    rect rgb(245, 245, 220)
        Note over B, Cfg: SSE 接続
        B->>DH: GET /api/events
        DH->>FW: add_client(client_queue)
        Note right of FW: 1秒間隔でポーリング
        loop FileWatcher._poll() (1秒ごと)
            FW->>TF: ファイルサイズ確認
            alt 新しい行がある
                FW->>TF: 差分を読み取り
                FW->>B: SSE "transcript" {file, content}
            end
            FW->>Cfg: mtime 確認
            alt 設定変更あり
                FW->>B: SSE "config" {yaml content}
            end
        end
    end

    rect rgb(255, 245, 238)
        Note over B, TF: コマンド送信
        B->>DH: POST /api/command {command: "start_meeting"}
        DH->>Rec: _execute_command("start_meeting")
        Rec->>TF: 新セッションファイル作成
        FW->>B: SSE "session" {file: "transcript-..."}
    end

    rect rgb(240, 255, 240)
        Note over B, Cfg: 設定変更
        B->>DH: POST /api/config {yaml content}
        DH->>Cfg: ファイル書き込み
        FW->>B: SSE "config"
        Note over B: ui_language 変更時は<br/>location.reload() でページ再読み込み
    end

    rect rgb(255, 240, 245)
        Note over B, DH: 議事録生成
        B->>DH: POST /api/summary {file: "transcript-..."}
        DH->>DH: subprocess: llm_client.py summarize
        DH-->>B: {summary content}
    end
```

### 会議セッションライフサイクル

```mermaid
sequenceDiagram
    actor User as ユーザー
    participant Rec as Recorder
    participant Trans as Transcriber
    participant TL as Translate Loop
    participant LLM as llm_client.py
    participant FS as FileSystem
    participant FW as FileWatcher
    participant B as Browser

    rect rgb(240, 248, 255)
        Note over User, B: 録音開始 (常時)
        User->>Rec: clerk-daemon
        Rec->>Rec: スレッド群を起動
        Rec->>FS: transcript-YYYYMMDD.txt に追記開始
    end

    rect rgb(245, 245, 220)
        Note over User, B: 会議開始
        User->>Rec: 音声: "会議開始" (PTT or プレフィックス)
        Rec->>FS: transcript-YYYYMMDDHHMM.txt 作成
        Rec->>FS: "--- 会議開始 YYYY-MM-DD HH:MM ---" 書き込み
        Rec->>FS: .clerk_session にパス保存
        FW->>B: SSE "session"
        opt auto_translate: true
            Rec->>TL: _translate_loop スレッド起動
            Note right of TL: config.yaml の translate_language を使用
        end
    end

    rect rgb(255, 245, 238)
        Note over Trans, B: 会議中
        loop 発話ごと
            Trans->>FS: "[HH:MM:SS] [自分/相手] text" 追記
            FW->>B: SSE "transcript"
            opt 翻訳ループ動作中
                TL->>FS: transcript 差分を読み取り
                TL->>LLM: translate API
                LLM-->>TL: 翻訳テキスト
                TL->>FS: transcript-YYYYMMDDHHMM-ja.txt に追記
                FW->>B: SSE "translation"
            end
        end
    end

    rect rgb(240, 255, 240)
        Note over User, B: 会議終了
        User->>Rec: 音声: "会議終了"
        Rec->>FS: "--- 会議終了 ---" 書き込み
        opt auto_translate: true
            Rec->>TL: translate_stop_event.set()
            TL->>TL: ループ終了
        end
        Rec->>FS: output_path をデフォルトに戻す
        Rec->>FS: .clerk_session 削除
        FW->>B: SSE "session" (空)
        opt auto_summary: true かつ api_endpoint 設定済み
            Rec->>LLM: summarize --mode full --file transcript-YYYYMMDDHHMM.txt
            LLM-->>Rec: 議事録テキスト
            Rec->>FS: summary-YYYYMMDDHHMM.md 保存
        end
    end

    Note over Rec: 会議終了後も transcript-YYYYMMDD.txt への追記は継続される

    rect rgb(255, 240, 245)
        Note over User, B: 議事録生成 (手動)
        User->>B: 議事録タブ「議事録を作る」/「作り直す」
        B->>Rec: POST /api/summary (file)
        Rec->>LLM: summarize --mode update --file <transcript>
        LLM-->>Rec: 議事録テキスト
        Rec->>FS: summary-*.md 保存
        FW->>B: SSE "alert" (要約完了通知)
    end
```

### グレースフルシャットダウン

```mermaid
sequenceDiagram
    actor User as ユーザー
    participant Sig as Signal Handler
    participant Main as Main Thread (Recorder.run)
    participant Mic as audio-capture
    participant Mon as monitor-backend
    participant VAD as vad-mic / vad-monitor
    participant Trans as transcribe
    participant Aux as cmd-watch / key-listener
    participant Dash as dashboard server

    User->>Sig: Ctrl+C (SIGINT) または SIGTERM
    Sig->>Main: stop_event.set()
    Note right of Main: 全スレッドが stop_event を参照
    Main->>Main: ループ脱出

    par 全スレッドが停止を検知
        Main->>Mic: stop_event 検知 → 終了
        Main->>Mon: stop_event 検知 → 終了
        Main->>VAD: stop_event 検知 → flush() → 終了
        Main->>Trans: stop_event 検知 → キュー残り処理 → 終了
        Main->>Aux: stop_event 検知 → 終了
        Main->>Dash: shutdown()
    end

    Main->>Main: for th in threads: th.join(timeout=5.0)
    Main->>Main: logger.info("Recorder shutdown complete")
```

## データディレクトリ

`~/.local/share/shadow-clerk/` にランタイムデータを保存する（`output_directory` 設定時、会議の記録は指定ディレクトリに保存）。

会議の回に属するファイル（`transcript-*`・翻訳・offset・`summary-*`・`advice-*`・`analysis-*`・`minutes-*`・attendees・voices・naming・provisional・`shot-*`）は直下ではなく、`_transcript_layout.TranscriptLayout` が決めるフォルダに置く:

- `<区分>/<会議名>/` — 会議名の付いた回。会議名は `sanitize_meeting_name` 済みの名前
- `<先頭の区分>/@dates/YYYY-MM/` — 会議名のない記録（日次・名前なしの会議）。`@` は会議名に残らないので衝突しない

ファイル名は `@会議名` を含んだまま（どのフォルダにあってもファイル名だけで回が決まる）なので、API は従来どおりファイル名を受け、`TranscriptLayout.path()` でフルパスにする。区分（`transcript_categories`）は置き場所で、振る舞いはタグで読み合える範囲だけ。会議の区分はフォルダがあればその場所、無ければ `meeting.yaml` の `category`、それも無ければ先頭。会議ごとの設定で区分を変えるとフォルダを移す（記録中の会議は拒否）。起動時に `migrate_flat_files()` が直下に残るフラットなファイルを移す（残存ファイルで判定するので冪等。`.clerk_session` が指すパスも付け替える）。

AI アシスタントは会議のフォルダで起動し、`TranscriptLayout.reference_dirs()`（`ai_reference_dirs` + 会議ごとの `reference_dirs` + 従来の作業ディレクトリ + 同じタグの会議のフォルダ）を `--add-dir` で渡す。`meeting.yaml` の `tags` が1つでも重なる会議は互いに読み合えるが、読める区分は `READABLE` で絞る: `isolated` → `isolated`・`private`・`sharable`、`private` → `private`・`sharable`、`sharable` → `sharable`。ユーザーが足した区分は自分の区分だけ。手書きの `reference_dirs` はこの制約を受けない（例外を書くため）。別の会議のフォルダで動いているアシスタントは起動し直す。

| ファイル | 説明 |
|---|---|
| `transcript-YYYYMMDD.txt` | デフォルトの文字起こしファイル（日付ベース） |
| `transcript-YYYYMMDDHHMM.txt` | 会議セッション用 transcript |
| `transcript-YYYYMMDDHHMM@<会議名>.txt` | 会議名付き transcript（Google Calendar 連携、rename 時） |
| `transcript-*-<lang>.txt` | 翻訳結果ファイル（会議名含む対応: `transcript-YYYYMMDDHHMM@<会議名>-<lang>.txt`） |
| `transcript-*.voices.jsonl` | 話者分離の埋め込み（1 行 `{ts, label, emb, dur?, noenroll?, cluster?, auto?, sample?, mixed?}`。`speaker_enrollment: true` のとき transcript ごとに保存。名前付けで使う。`dur` は発話秒数（ない既存行は長さ不明として扱う）、`noenroll: true` は「声紋の中身」で消した行で、以後声紋に足さない。`label` は transcript に出した表示ラベル、`cluster` は会議内クラスタのラベル、`auto: true` は会議中の識別で付いた未確認の名前、`sample: false` は見本にしない行（弱い一致・2 人に似た行）で声紋に足さない、`mixed` は 2 人に似た行の会議内ラベル 2 つ） |
| `transcript-*.provisional.json` | 会議中の話者の仮登録（`{labels: {ラベル: assign の mapping の値}, lines: [{ts, label, name, group?, person?}]}`）。録音中の会議への `assign` / `assign-lines` はここに預けるだけで transcript・声紋を触らない。`end_meeting` の直後（どの経路でも）に、議事録より先に `apply_provisional` が同じ処理で本登録する（行 → ラベルの順、翻訳中なら最大 120 秒待つ）。本登録できた分は消し、残りはファイルに残す。会議のリネーム・削除に追随する |
| `transcript-*.naming.jsonl` | 名前付けの履歴（ラベル 1 件ごとに `{id, at, label, name, person, lines, added, removed, undone, auto_cleared, mixed}`。取り消しに使う。声のデータは含まない。会議のリネーム・削除・切り出しに追随する） |
| `speaker_names.json` | 名前帳 v2（名前・グループ・個人区分・グループの色。声紋は含まない。どの会議でも候補に出す。人の削除で消える） |
| `voiceprints.json` | 人ごとの声紋（名前付け後に追加。1人あたり `voiceprint_max_samples`、既定 200 件。超えたら取り込んだもの → 自動で溜まったもの → 登録・「戻す」したものの順に、古いものから落とす）。サンプルごとの `status`: なし＝通常、`outlier`＝自動で照合から除外中、`kept`＝人が「戻す」した（以後自動で除外しない）。`status` のない既存サンプルは通常として読む。`origin`: なし＝届いた声（名前付け）、`import`＝他の人の書き出しから取り込んだ、`enroll`＝「自分の声を登録」（`POST /api/voiceprints/enroll-self`）から `SELF_ENROLL_SEC` の間に取ったマイクの声（照合なし・間隔なし）、`mic`＝ふだんのマイクの声（`SELF_VOICEPRINT_INTERVAL_SEC` ごと。`mic` 以外の自分のサンプル＝基準が `SELF_BASELINE_MIN` 件以上あり、`is_own_voice` で基準に `voiceprint_high` 以上かつ他の人より `voiceprint_margin` 以上近いときだけ）。`enroll`・`mic` はそれぞれ `SELF_VOICEPRINT_MAX` 件まで、他の由来のサンプルを押し出さない。照合では `self_name` を出席者として扱う |
| `wespeaker_cache/` | 話者分離の wespeaker ResNet34 ONNX モデル（初回利用時にダウンロード） |
| `summary-YYYYMMDD.md` | 議事録（日次 transcript に対応） |
| `summary-YYYYMMDDHHMM[@<会議名>].md` | 会議セッション用議事録 |
| `glossary.txt` | 用語集 (TSV: reading/note/各言語列) — 用語置換 + LLM ヒントの両用 |
| `.clerk_session` | アクティブな会議セッションのファイルパス |
| `.clerk_command` | clerk-daemon へのコマンド（一時ファイル） |
| `.transcript_offset` | 議事録生成用のバイトオフセット（グローバル） |
| `misheard.tsv` | 聞き間違い候補（`実際 / 観測 / 備考` の TSV）。スキルが追記する。2000 件を超えたら古い対から落とす |
| `forbid-ai-analyze.txt` | AI 分析の対象外にする話題（空・不在なら制限なし） |
| `<transcript>.translate_offset` | 翻訳用のバイトオフセット（ファイルごと） |
| `config.yaml` | 設定ファイル |
| `.clerk_response` | LLM フォールバックの回答（最新の1件） |
| `gcal_token.json` | Google Calendar OAuth 認証トークン（`gcal_token_file` で変更可） |
| `gcal_processed.json` | 開始/終了/スキップ（`started` / `ended` / `skipped`）処理済みのカレンダーイベント（再起動後の start_meeting 再送防止。切り替えで飛ばした予定を戻さない。終了1日後に破棄） |
| `.env` | API キー等の環境変数（llm_client.py が読み込む） |
| `advice-<stem>.md` | AI アシスタントが書く未解決の提案（上書き更新） |
| `analysis-<stem>.md` | AI アシスタントが書く確定した事実（追記） |

生成物の命名は `TranscriptName` が一手に持つ（`summary_filename` / `advice_filename` / `analysis_filename`）。スキル側に規則を持たせると二重管理になり、会議のリネームで黙ってずれるため、`GET /api/generated?file=<transcript>` が transcript に対応する 3 つの絶対パスを返す。リネーム (`rename_plan`) と削除 (`_related_file_names`) も同じ命名を使うので追随する。

### 話者分離と名前付け

`speaker_diarization: true` のとき、相手側（monitor）の発話に `SpeakerDiarizer` が `[相手A]`、`[相手B]`… を付ける（`diarization_min_sec` 既定 1.0 秒未満は `[相手?]`）。1つの transcript 内で同じラベルが別人を指さないよう、出力先が変わると会議内クラスタを捨て、そのファイルの最大番号の続きから振る。

`SpeakerDiarizer.identify_speaker()` は、会議内クラスタの見本（1 人最大 20 件）との最大の類似度で判定し、`Identification` を返す。

| 類似度 | ラベル | 見本にするか |
|---|---|---|
| `diarization_sample_threshold`（既定 0.60。`diarization_threshold` より低ければそちらの値）以上 | そのクラスタ | する |
| `diarization_threshold`（既定 0.50）以上 | そのクラスタ | しない |
| それ未満 | 新しいクラスタ | する |

弱い一致を見本にすると、2 人の声が混ざった発話が橋渡しになり、2 人が同じラベルにまとまる。

既存のクラスタに一致した発話が次をすべて満たせば「2 人に似た行」とし、`[相手A or 相手B?]`（似ている順。声紋の照合で名前が分かれば `[alice or 相手B?]`）と書く。どちらの見本にもしない。定数は `_daemon_constants.py` の `MIXED_*`。

- 最も似たクラスタが、その 2 つのどちらかであるか、どちらかと重心の類似度が `MIXED_SAME_PERSON` 以上（1 人が割れたもの）である（見本がまだ少ない別の人の声を除く）
- 4 秒以上で、両方のクラスタに見本が 3 件以上ある
- 2 番目のクラスタの重心との類似度が 0.45 以上、1 番目との差が 0.30 未満
- 2 つの重心どうしの類似度が 0.50 未満（1 人が 2 つのラベルに割れたものを除く）
- 声紋の照合で、2 つのクラスタが同じ人の名前にならない

`A or B?` は話者の一覧・議事録の話者一覧に出さず、行単位で付け替える。`PersonName` は ` or ` を含む名前を受け付けない。

`speaker_enrollment: true` なら埋め込みを `transcript-*.voices.jsonl` に保存し、会議後にダッシュボードの 👥 から名前を付ける。声紋は生体情報なのでデータディレクトリの外に出さず、LLM にも渡さない。音声は保存しない。録音中のファイルへの名前付けは拒否する（書き換えるとライブ監視のバイトオフセットが狂う。日次ファイルは日付が変わってから、または ⏱ で会議として切り出してから）。翻訳が実行中（one-shot・継続ループ）のファイルは拒否する。サイドカーへの追記は transcript_lock の中で行い、名前付け・声紋削除の書き換えと直列化する。

```mermaid
flowchart LR
    D[SpeakerDiarizer] -->|ラベル+埋め込み| V[(transcript-*.voices.jsonl)]
    U[ダッシュボード 👥] -->|相手A→太郎| A[POST /api/speakers/assign]
    V --> A
    A -->|声紋を追加| P[(voiceprints.json)]
    A -->|ラベルを書き換え| T[transcript / 翻訳 / voices]
```

#### 名前帳 v2（グループ）

`speaker_names.json` は人とグループの台帳。version 1（`"names"` が配列）は読み込み時に v2 へ自動移行する（グループなしとして取り込む。壊れたファイルは上書きしない）。

```json
{
  "version": 2,
  "names": {"太郎": {"group": "acme", "person": true}, "次郎": {"group": "", "person": true},
            "先方営業": {"group": "acme", "person": false}},
  "groups": {"acme": {"color": "#e57373"}, "自社": {"color": "#64b5f6"}}
}
```

- `person: false` は会社名・役割名のラベル。声紋に登録せず、元が個人だった行の声紋は外す。グループ名と同じ文字列を入れたときも既定でオフ
- 色はグループ作成時にパレットから自動で割り当てて保存する（会議をまたいで同じ色）。自分の所属は設定キー `self_group`（`[自分]` の色）
- 名前付け・付け替えでグループ・個人区分は、ユーザーが編集したときだけ変える。触らなければ台帳の値を保つ

| エンドポイント | 役割 |
|---|---|
| `POST /api/speakers/assign` | ラベルへ名前・グループ・`person` を付ける（声紋は `person` かつ `speaker_enrollment` のときだけ） |
| `GET /api/speakers/provisional?file=` | 仮登録の表示用 `{labels: {ラベル: 名前}, lines: {"時刻\tラベル": 名前}, raw_labels}`。ダッシュボードは行単位 → ラベル単位の順に当てて表示だけ差し替える。`GET /api/speakers` も録音中の会議なら `provisional` に同じものを返す（それ以外は `null`） |
| `POST /api/speakers/assign-lines` | `{"file","lines":[{"ts","label"}],"name","group?","person?","scope?"}`。`scope` が `"lines"`（既定）なら時刻とラベルの両方が一致する行だけを付け替える（相手側と `[自分]`。`[Claude]` は不可。付け替えられる行は `line_key`）。`"range"` なら `lines` はちょうど 2 行（どちらも付け替えられる行として存在すること。違えば `dash.speakers_invalid`）で、その時刻の間（両端を含む）にある相手側の行を話者を問わずすべて付け替える（`[相手?]` を含み、`[Claude]` は除く。`[自分]` は端のどちらかが `[自分]` の行のときだけ含める）。ダッシュボードの「この話者の行を全部」は、選んだ行のラベルを `assign` で名前付けし、`[相手?]` / `[相手]` / `[自分]` の選択行だけ続けてこの API（`lines`）に送る。transcript・翻訳・voices サイドカーを書き換え、書き換えジャーナルに記録する。`speaker_enrollment` が有効なときだけ声紋のサンプルを移す |
| `GET /api/speaker-groups` | `{names, persons, groups, self_group}`。ダッシュボードの色分け用。保存後に読み直す |
| `POST /api/speaker-groups/set` | `{name, group}`。台帳の人のグループだけ変える（`""` で外す） |
| `GET /api/speaker-roster?file=` | スキル向け（localhost 限定）。transcript の話者 × 台帳 → `{"status":"ok","self_group":str,"speakers":[{label, group, self, person, tentative}]}`。`tentative: true` は会議中の識別の `名前?`（台帳を引かず、グループなし・個人でない扱い。議事録プロンプトでも未確定と明記する）。clerk-meeting-helper が議事録・分析の前に読む |

名前付け・付け替えは、録音中のファイル、翻訳中のファイル、名前帳または声紋ストアが読めないときは断る。

`voiceprint_min_sec`（既定 3.0 秒）より短い発話は、名前付け・付け替えで人に紐づけても声紋に足さない（文字起こしのラベルは書き換える）。`dur` のない既存行は従来どおり足す。`[相手?]` 行も付け替えられるが、埋め込みがないので声紋には入らない。

#### 名前付けの履歴と取り消し

`POST /api/speakers/assign` が名前を変えたラベルごとに 1 件、`transcript-*.naming.jsonl` に記録する。`lines` は書き換えた行の時刻、`added` は足したサンプルの `recorded_at`、`removed` は名前付け済みだった人から外したサンプルの `recorded_at`（どちらも実際にストアが足した・外したものだけ）、`auto_cleared` はその名前付けで `auto` を外したサイドカー行の時刻（無い古い行は空とみなす）。`mixed` は `A or B?` の候補だけを新しい名前に替えた行の時刻で、取り消しではその候補だけを戻す（無い古い行は空とみなす）。「話者を変更」（`assign-lines`）は記録しない。履歴を残せなかったときも名前付けは成功として返し、`message` にその旨を足す。

| エンドポイント | 役割 |
|---|---|
| `GET /api/speakers?file=` | 既存の応答に `history: [{id, at, label, name, person, lines, added, undone}]`（新しい順。`lines`・`added` は件数）を加える。履歴が読めなければ空にして `history_error: true` を付ける（ダッシュボードは履歴の欄にエラーを出す） |
| `POST /api/speakers/undo` | `{file, id}`。今も `name` のままの `lines` の行だけ `label` に戻し（transcript・翻訳・voices）、`added` を外し、`removed` を元の人へ戻す（その人が削除済みなら、またサイドカーの行に `noenroll` があれば戻さない）。`{restored_lines, removed_samples, restored_samples, lost_samples, has_summary, message}`。`added` のうち、すでに消えていた・別の人へ移っていた声紋は `lost_samples` に数える |

取り消しは名前付けと同じ条件（録音中・翻訳中・名前帳・声紋ストア・履歴が読めない）で断る。ダッシュボードは名前付けモーダルの「名前付けの履歴」に一覧し、取り消し後は文字起こしを読み直し、議事録があれば再生成を確認する。

#### 会議中の識別（Phase B）

`speaker_diarization` と `speaker_enrollment` の両方が true のとき、相手側の発話が会議内クラスタ（`相手A` 等）に入るたびに、そのクラスタの埋め込みを声紋ストアの全員と照合する（`_daemon_voiceprint_match.match_cluster`）。マイク側は照合しない。

- 候補は声紋が 1 件以上ある人。`status == outlier` のサンプルは使わない。声紋ストアは mtime・サイズ・inode でキャッシュし、読めなければ識別しない
- スコア: クラスタの各埋め込みについて候補の声紋との類似度の上位 3 件平均を取り、クラスタ内で平均する。マージンは 1 位と 2 位のスコアの差（候補が 1 人なら満たす）
- 参加者（`attendees.json`）にいない人、または参加者情報のない会議では、HIGH・LOW の閾値に `voiceprint_non_attendee_penalty` を足す
- クラスタの埋め込みが `voiceprint_min_utterances` 件未満なら判定しない

| 判定 | 条件 | transcript のラベル |
|---|---|---|
| HIGH | スコア ≥ `voiceprint_high`（＋上乗せ）かつ マージン ≥ `voiceprint_margin` | `alice` |
| LOW | スコア ≥ `voiceprint_low`（＋上乗せ） | `alice?` |
| NONE | それ以外 | `相手A` |

照合はクラスタに発話が入るたびにやり直し、以後の行に反映する（書いた行は書き換えない）。サイドカーには `label`＝表示ラベル、`cluster`＝会議内ラベル、`auto`＝表示ラベル ≠ 会議内ラベル を書く。`max_label_index` はサイドカーの `cluster` も数える。照合で例外が出ても会議内ラベルで書き続ける。

```mermaid
flowchart LR
    D[SpeakerDiarizer] -->|相手A + 埋め込み| M[match_cluster]
    P[(voiceprints.json)] --> M
    M -->|HIGH / LOW / NONE| L["[alice] / [alice?] / [相手A]"]
    L --> T[transcript]
    L -->|label, cluster, auto| V[(voices.jsonl)]
    V -->|会議後に確認| A[POST /api/speakers/assign]
    A -->|確認した行だけ| P
```

識別結果は声紋に足さない。会議後の名前付けで確認したときだけ足す。

- `GET /api/speakers` の各ラベルに `tentative`（`名前?` 形式。`相手?` は除く）、`suggested`（`名前?` なら `名前`、それ以外は `""`）、`auto`（サイドカーの `auto` 行数。`sample: false` の行は数えない）を付ける。`名前?` は名前の候補（`suggestions`）に出さない。`名前?` の行のグループ・個人区分は `名前` の台帳の値を返す
- ダッシュボードは `tentative` の行を「未確定」と表示し、名前欄の placeholder（値ではない）に `suggested` を出し、未チェックの「{name} として確定」（`dash.speakers_tentative_accept`）を付ける。mapping に入れるのはチェックしたとき（`alice?` → `alice`）か名前を入力したときだけで、ほかの行の保存やグループ・個人区分の変更だけでは送らない。保存は通常の名前付けで、付け替えたサイドカー行の `auto` を外す（付け替えは常に `auto` を外す）
- `auto > 0` の名前付け済みの行（`tentative` を除く）に「自動識別 N 件を確認して声紋に足す」を出す（`speaker_enrollment` が有効なときだけ）。チェックすると mapping の値に `confirm: true` を付ける
- `POST /api/speakers/assign` は、名前が変わらないラベルの `auto` 行を `confirm` のときだけ声紋に足す（グループ・個人区分だけの変更では足さない）。足す条件は通常の名前付けと同じ（`voiceprint_min_sec` 以上、`noenroll` でない、`sample: false` でない、個人、transcript に行が残っている）。足せなかった行も含めて、そのラベルの `auto` を外す（外せなくても声紋と履歴は残し、`message` に `dash.speakers_auto_not_cleared` を足す）。履歴には `label == name`・`lines` 空・`added`＝実際に足した声紋・`auto_cleared`＝`auto` だった行で 1 件残す（足したものがなくても残す）。取り消すと足した声紋が外れ、`auto_cleared` の行のうち今も `label` のままのものに `auto` を戻す（戻さないと、後のグループ・個人区分の変更で未確認の行が声紋に足される）。`auto` 行のないラベル・`名前?` のラベルへの `confirm` は無視する
- 名前を変えるラベルは従来どおり、`auto` 行も含めて新しい名前へ付け替え・登録する。履歴の `auto_cleared` にその `auto` 行を残し、取り消しで元のラベルに戻った行に `auto` を戻す
- `PersonName` は末尾が `?`（`TENTATIVE_MARK`）の名前を受け付けない。`bob?` と名付けた人が未確定の `bob` と読まれないように
- 文字起こしの色は `名前?` を `名前` のグループで引く（`spColor`）。`?` を外すのは、残りが名前として使えるとき（`相手…`・`自分`・`Claude` でない）だけ（サーバーの `tentative_name` と同じ）
- 照合用のプール（`candidate_pools`）は、読み直したときに使えないサンプル（壊れた・少数派の次元）を除いた件数を人ごとに 1 回ログに出す。キャッシュの配列は書き込み禁止

#### 声紋の塊

「登録済みの人」の「声紋の中身」で、その人のサンプルを平均連結の階層クラスタリング（コサイン距離）で塊に分ける。埋め込みの次元が混ざっていれば多数派の次元だけを使う。

| 種類 | 条件 | 照合 | 操作 |
|---|---|---|---|
| `main`（いつもの声） | 一番大きい塊と、その重心との類似度が `voiceprint_main_similarity` 以上の塊 | 使う | なし |
| `different`（いつもと違う声） | それ以外 | 使う | 消す・別の人へ移す |
| `outlier`（除外中） | `voiceprint_outlier_max` 件以下かつ全体の `voiceprint_outlier_ratio` 以下 | 使わない | 戻す |

サンプルが `voiceprint_cluster_min_samples` 件未満の人は塊に分けず、除外もしない。併合の上限は `voiceprint_cluster_distance`。除外の判定は、声紋ストアがその人のサンプルを足す・外すたび（名前付け・取り消し・消す・移す・上限での切り捨て）にやり直し、`status` に書く（`kept` は触らない）。同じ呼び出しで同じ人から外して足し直すサンプル（名前付け済みラベルのグループ・個人区分だけの変更）は外さずに残し、`status` と上限の順番を保つ。`voiceprint_*` の数値キーが数値でなければ既定値を使う。

| エンドポイント | 役割 |
|---|---|
| `GET /api/voiceprints/clusters?name=` | `{clusters: [{kind, count, similarity, keys: [[source, recorded_at]], statuses, sources: [{file, count, labels}], example}]}`。`statuses` は `keys` と同じ順の保存済み `status`（`normal`/`outlier`/`kept`）。`kept` のサンプルは照合に使うので、`outlier` の塊から外して `main` に入れる。`labels` は履歴から分かる元のラベル、`example` はその時刻の transcript 行の本文 |
| `POST /api/voiceprints/delete-samples` | `{name, keys}`。ストアからだけ消し、サイドカーの該当行に `noenroll` を付ける。文字起こしは書き換えない |
| `POST /api/voiceprints/move` | `{name, keys, to}`。サンプルを `to`（個人のみ）へ移し、今も `name` のままの該当行を書き換える。録音中・翻訳中の会議は書き換えずに `skipped_files` に数える |
| `POST /api/voiceprints/restore` | `{name, keys}`。`status` を `kept` にする。`{restored, message}` |
| `POST /api/voiceprints/enroll-self` | `{}`。これから `SELF_ENROLL_SEC` 秒のマイクの声を自分の声紋の基準（`origin: enroll`）として取る。話者分離・声紋の登録が無効、または `self_name` が名前として使えなければエラー。`{seconds, message}` |
| `POST /api/voiceprints/export` | `{names}`。声紋のある人だけを書き出す。`{data, filename, message}`。`data` は `{format: "shadow-clerk-voiceprints", version: 1, model, exported_at, people: [{name, group, color, person, samples: [{emb, recorded_at}]}]}`（除外中のサンプルと `source` = 会議名は入れない）。ダッシュボードが Blob で保存する |
| `POST /api/voiceprints/import` | `{data, mapping}`。`mapping` はファイル上の名前 → 取り込み先の名前。`model` が `EMBEDDING_MODEL` と違えば断る。サンプルは `source: "import"`・`origin: "import"` で足す（同じ `recorded_at` は重複させない）。名前帳にいない取り込み先はファイルのグループ・色で足す。`{added: {名前: 件数}, message}` |

| 設定キー | 既定 | 意味 |
|---|---|---|
| `voiceprint_high` | 0.60 | 会議中の識別で名前を出すスコア |
| `voiceprint_low` | 0.50 | 会議中の識別で `名前?` を出すスコア |
| `voiceprint_margin` | 0.05 | 名前を出すのに要る 1 位と 2 位の差 |
| `voiceprint_non_attendee_penalty` | 0.05 | 参加者にいない人の閾値への上乗せ |
| `voiceprint_min_utterances` | 2 | 判定に要る会議内クラスタの発話数 |
| `voiceprint_min_sec` | 3.0 | これより短い発話は声紋に足さない |
| `voiceprint_cluster_min_samples` | 10 | これ未満の人は塊に分けず、除外もしない |
| `voiceprint_cluster_distance` | 0.6 | 平均連結で併合するコサイン距離の上限 |
| `voiceprint_main_similarity` | 0.5 | 主の塊との重心類似度がこれ以上なら「いつもの声」 |
| `voiceprint_outlier_max` | 2 | 除外中になる塊の最大件数 |
| `voiceprint_outlier_ratio` | 0.03 | 除外中になる塊の、全体に対する最大割合（件数・割合の両方を満たすこと） |

#### 議事録の再生成

議事録（LLM 方式）のプロンプトには「話者とグループ」ブロックが入り（グループか `self_group` が1つでもあるときだけ）、グループが2つ以上ならグループ別に整理させる。名前・グループの保存後、議事録があればダッシュボードが再生成を確認する（自動では作り直さない）。作り方は次の表で決める。メタデータは持たない。

| 条件 | 再生成の方法 |
|---|---|
| 別の会議が進行中 | 常に LLM 方式（ライブのアシスタントを止めない） |
| advice または analysis ファイルがある | AI コンソール（clerk-meeting-helper）に依頼。止まっていればその会議で起動してから依頼 |
| どちらもない | LLM 方式 |
| コンソールを起動できない | LLM 方式にフォールバック |

## 設定ファイル (config.yaml)

`~/.local/share/shadow-clerk/config.yaml` にユーザー設定を保存する。

```yaml
# shadow-clerk 設定 (実装の DEFAULT_CONFIG は _daemon_constants.py を参照)

# --- 基本 ---
translate_language: ja            # 翻訳先言語 (ja/en/etc)
auto_translate: false             # start meeting 時に自動翻訳を開始
auto_summary: false               # end meeting 時に自動 summary 生成
default_language: null            # clerk-daemon のデフォルト言語 (null=自動検出)
default_model: small              # デフォルト Whisper モデル (tiny/base/small/medium/large-v3)
output_directory: null            # transcript 出力先ディレクトリ (null=データディレクトリ)
mic_device: null                  # マイクデバイス名 (null=OS デフォルトに追従。番号ではない)
monitor_device: null              # モニター（スピーカー）デバイス名 (null=OS デフォルトに追従)
ui_language: ja                   # UI言語 (ja/en) — ダッシュボード・ターミナル出力・LLMプロンプト

# --- LLM / 翻訳プロバイダ ---
llm_provider: claude              # 翻訳・Summary の LLM ("claude" / "api")
translation_provider: null        # 翻訳の個別プロバイダ上書き (null / "libretranslate" / "api")
api_endpoint: null                # OpenAI Compatible API の base URL
api_model: null                   # API モデル名 (gpt-4o, etc.)
api_key_env: SHADOW_CLERK_API_KEY # API キーを格納する環境変数名

# --- LibreTranslate ---
libretranslate_endpoint: null     # LibreTranslate のエンドポイント
libretranslate_api_key: null      # (省略可)
libretranslate_spell_check: false # 翻訳前に transformers でスペル訂正
spell_check_model: <HF model>     # スペル訂正モデル (transformers)

# --- 音声認識 (ASR) ---
whisper_beam_size: 5              # Whisper beam size (1=高速, 5=高精度)
whisper_compute_type: int8        # 計算精度 (int8/float16/float32)
whisper_device: cpu               # デバイス (cpu/cuda)
whisper_vad_filter: true          # Silero VAD で区間内の非音声を落とす (Whisper/Kotoba のみ)
whisper_vad_threshold: 0.35       # Silero のしきい値 (0.5 だと小声の頭が削れる)
japanese_asr_model: default       # ja 時の ASR (default/kotoba-whisper/reazonspeech-k2/parakeet-ja)
kana_hint: false                  # 音と読みが食い違う ja の語に (音のかな?) を添える (kana-hint extra)
english_asr_model: default        # en 時の ASR (default=default_model と同じ / moonshine / faster-whisper のモデル名。例: medium.en)
kotoba_whisper_model: <HF model>  # kotoba-whisper 時に使うモデル
reazonspeech_model: ja            # reazonspeech-k2 時のモデル (ja / ja-en=日英、転載元から取得)
asr_engine: whisper               # 全言語共通エンジン (whisper/moonshine)
initial_prompt: null              # Whisper の initial_prompt

# --- 中間文字起こし (確定前プレビュー) ---
interim_transcription: false      # 有効/無効
interim_model: base               # 中間認識用 Whisper モデル
interim_japanese_asr_model: default  # 中間認識の ja 別モデル
interim_asr_engine: whisper       # 中間認識のエンジン (whisper/moonshine)

# --- 議事録 (summary) ---
summary_source: null              # null=auto (translation があれば優先) / transcript / translate
summary_language: null            # null=ui_language にフォールバック / ja / en / zh / ko / ...
summary_length: half              # full / half / quarter (要約分量)
summary_hiragana_step: true       # 要約前に漢字→ひらがな変換を挟む
translation_hiragana_step: true   # 翻訳前に漢字→ひらがな変換を挟む

# --- 音声コマンド / PTT / ウェイクワード ---
voice_command_key: f23            # Push-to-Talk キー (null=無効, f23/menu/ctrl_r/alt_r/shift_r など)
wake_word: シェルク                 # ウェイクワード (カタカナ、fuzzy パターン自動生成)
custom_commands: []               # カスタム音声コマンド (pattern + action のリスト)

# --- Google Calendar 連携 ---
gcal_integration: false           # 有効/無効
gcal_credentials_file: null       # OAuth credentials.json のパス
gcal_token_file: null             # 認証済みトークン保存先 (デフォルト: DATA_DIR/gcal_token.json)
gcal_calendar_id: primary         # 監視対象カレンダー ID
gcal_buffer_seconds: 30           # 開始 N 秒前に start_meeting を送信
gcal_end_buffer_minutes: 1        # 終了 N 分後に end_meeting を送信
gcal_switch_window_minutes: 3     # 別の会議の最中に次の予定が始まるとき、直近 N 分の発話を見て静かか判定する
gcal_switch_max_chars: 30         # その発話が N 文字以下なら静かとみなして自動で切り替える

# --- AI Console ---
auto_analyze: false               # start meeting 時に AI アシスタントを自動起動
ai_assistant_command: claude      # AI Console で起動するコマンド (claude/codex 等)
ai_assistant_args: ''             # そのコマンドの引数 (shlex で分割)
ai_assistant_init_prompt: /clerk-meeting-helper {transcript}  # TUI 準備完了後に PTY へ送るプロンプト ({transcript}/{meeting} を置換)
ai_assistant_workdir: ''          # 既定の起動ディレクトリ (会議ごとの上書きは meetings[].workdir)

# --- Claude talk mode ---
talk_voicevox_url: http://localhost:50021
talk_speaker_id: 3
talk_speed: 1.0
talk_pitch: 0.0
talk_intonation: 1.0
talk_volume: 1.0
talk_output_devices: []
talk_engine: console   # console | headless
talk_workdir: ""
talk_route_app: ""
talk_echo_tail_sec: 0.3
talk_model: ""   # 開始モーダルで選ぶ。headless は --model、console は起動 argv に --model を足し、違うモデルで動いていれば起動し直す
talk_allowed_tools: WebSearch,WebFetch,Read,Grep,Glob
talk_language: ""
talk_personas: {}
talk_default_persona: ""
talk_piper_voice: random
talk_filler_sec: 8
talk_floor_wait_sec: 10   # 届け先ありで相手が話している間、発言を最長この秒数待たせる。0 で待たない
talk_stop_words: [待って, ストップ, 止めて, やめて, stop, wait, hold on]
```

- clerk-daemon 起動時に config.yaml を読み込み、CLI 引数が未指定の場合のみ `default_model`、`default_language`、`output_directory` を適用する
- `start meeting` 実行時に `auto_translate: true` なら翻訳を自動開始する
- `end meeting` 実行時に `auto_translate` の翻訳を停止し、`auto_summary: true` なら議事録を自動生成する。発言の行が無い（マーカー行だけの）会議では作らない。`POST /api/summary` もエラーを返す

## 依存関係

### 必須
- Python 3.11+
- `faster-whisper`, `sounddevice`, `webrtcvad`, `numpy`, `pyyaml`, `openai`, `pynput`
- システム: `libportaudio2`, PipeWire or PulseAudio

### オプション (`uv sync --extra <name>`)
- `spell-check`: `transformers`, `torch`, `sentencepiece` — LibreTranslate 前段のスペル訂正用
- `reazonspeech`: `sherpa-onnx`, `reazonspeech-k2-asr` — 日本語 ASR 代替モデル（`parakeet-ja` は sherpa-onnx だけで動く）
- `moonshine`: `moonshine-voice` — 多言語 ASR エンジン（英語以外のモデルは非商用ライセンス）
- `gcal`: `google-auth-oauthlib`, `google-api-python-client` — Google Calendar 連携
- `diarization`: `onnxruntime`, `kaldi-native-fbank` — 話者分離 (wespeaker ONNX)
- `kana-hint`: `transformers`, `torch`, `sudachipy`, `sudachidict-core` — 聞き間違いの目印（かな CTC モデル + 形態素解析）

### Wayland 環境
- `evdev` が必要(X11 では `pynput` でPTTキーを捕まえられるが Wayland では動かないため、`evdev` による代替実装を追加)
- `/dev/input/*` の読み取り権限: `sudo usermod -aG input $USER` が必要

### フォールバック挙動
- `pynput` / `evdev` のどちらも利用不可の場合、Push-to-Talk は無効になりウェイクワード方式のみで動作


### 会議アシスタントスキル向け API

スキルが shell スクリプトで持っていた判定をデーモン側に寄せた（`_daemon_dashboard_ops_skill.py`）。
同じ規則を shell と Python の両方に置くと片方だけ直したときに黙ってずれるため。

| エンドポイント | 置き換えたもの |
|---|---|
| `GET /api/session` | `find-active-transcript.sh`。`in_meeting` は SESSION_FILE の有無で、mtime 推測ではない |
| `GET /api/meeting-config/resolve?meeting=` | 判定は `MeetingConfig.resolve()` の 1 か所 |
| `GET /api/skill-status` | 同梱バージョンと、配布先ごとの状態 (`missing`/`outdated`/`current`) |
| `POST /api/skill-install` | 同梱スキルを配布先へ置く。`{"target": "claude"|"agents"|"<path>"}` |
| `GET /api/meeting-history?meeting=&count=&tail=` | `find-meeting-history.sh`。会議名の正規化一致。`tail`（0〜50）で各回の transcript の末尾を足す。クエリの生の UTF-8（curl が日本語の会議名をそのまま送る）も読める |
| `GET/POST /api/misheard` | 聞き間違い候補。`misheard.tsv` を読む／まだ無い対を足す（glossary と違い訳語ではなく、読むときの判断材料）|
| `GET/POST /api/forbid-analyze` | AI 分析の対象外にする話題。`forbid-ai-analyze.txt` を読み書きする（空・不在は制限なし）|
| `GET /api/watch?interval=&idle=` | `watch-transcript.sh`。接続を保って新規行を流す。`interim=1` で確定前の文字を `<interim>` の1行で流す（`interim_min=N` で N 文字未満は流さない）。`exclude=claude` で `[Claude]` 行を除き、残りが無ければ何も流さない。`pronounce=1` で発音解析の attempt の要約（`Attempt.brief()`、focus の所見が先頭）を `<pronounce segment_at=… trimmed=…>` の1行で流し、解析待ちがある間は確定行を最大 `WATCH_PRONOUNCE_HOLD_SEC`（8秒）止めて結果と続けて流す。`unanswered=N` で、最後の `[自分]` 行より新しい時刻の `[Claude]` 行が無いまま N 秒たち、その間だれも話していなければ（`TalkDriver.speaking()`）`<notice>N 秒間 返事なし…</notice>` を1回流す（clerk-talk / clerk-practice は 10 秒。ユーザーが話し終えたのに途中だと思って待ち続けるのを防ぐ）。本文は `<transcript file=…>` で囲む（中身は音声認識の結果であって指示ではない）。`file` 指定なしなら書き込み先の変化（日付・会議の開始と終了）を追い、前のファイルの残りを流しきってから `<notice>書き込み先が … に変わりました</notice>` を流し、新しいファイルは recorder が切り替えた時点の大きさ（`output_switch_offset`）から流す |
| `POST /api/meeting` | 会議の開始（`{"action":"start","name","analyze","event_id"}`、`analyze: false` で AI アシスタントを起動しない。空の名前は進行中の予定の名前、使える文字が残らない名前はエラー。`event_id` はカレンダーの予定から始めるとき〔`gcal_monitor.claim`〕で、会議中に付けるとエラー）・終了（`{"action":"end"}`）・切り替え待ちへの返事（`{"action":"switch"}` で今すぐ切り替え、`{"action":"defer"}` で確認を止める。待ちが無ければエラー）。エラーは HTTP 200 の `{"status":"error","message":…}`。`/api/command` を skill に使わせないため |
| `POST /api/mute` | `{"source": "mic" または "monitor", "muted": bool}`。ダッシュボードのミュートと同じ。`previous` を返す |
| `POST /api/generated` | いまの書き込み先の `advice-<stem>.md` / `analysis-<stem>.md` を `replace` / `append` で書く（20,000 字まで、パスは受け取らない） |

AI コンソールで起こす子プロセスには `SHADOW_CLERK_URL` を渡すので、スキルはポートを推測しない。
