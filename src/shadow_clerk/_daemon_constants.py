"""Shadow-clerk daemon: 定数・デフォルト設定"""
from __future__ import annotations

import os
import re
import sys
import unicodedata
from shadow_clerk import DATA_DIR, CONFIG_FILE

# --- オプショナル依存パッケージ ---
try:
    from pynput import keyboard as pynput_keyboard
    _HAS_PYNPUT = True
except ImportError:
    pynput_keyboard = None  # type: ignore[assignment]
    _HAS_PYNPUT = False

try:
    import evdev
    from evdev import ecodes as _ecodes
    _HAS_EVDEV = True
except ImportError:
    evdev = None  # type: ignore[assignment]
    _ecodes = None  # type: ignore[assignment]
    _HAS_EVDEV = False

# --- 定数 ---
SAMPLE_RATE = 16000
CHANNELS = 1
DTYPE = "int16"
FRAME_DURATION_MS = 30  # webrtcvad フレームサイズ
FRAME_SIZE = int(SAMPLE_RATE * FRAME_DURATION_MS / 1000)  # 480 samples

# VAD パラメータ
VAD_MODE = 3  # 0-3, 3が最も積極的に音声検出
SPEECH_FRAMES_THRESHOLD = 10  # 発話検出に必要な連続フレーム数 (~300ms)
SILENCE_FRAMES_THRESHOLD = 30  # 無音検出に必要な連続フレーム数 (~900ms)
# 発話検出より前に保持して頭に付けるフレーム数 (~300ms)。webrtcvad は θ s f のような
# 息だけの弱い子音を非音声とみなすので、無いと文頭の子音が切り落とされる
VAD_PRE_ROLL_FRAMES = 10
# 読み上げと重なる部分を除いたあと、発音の解析に渡す最短の長さ(秒)。末尾の無音 (~0.9秒) + 短い文 (~0.5秒)
PRONOUNCE_MIN_CLEAR_SEC = SILENCE_FRAMES_THRESHOLD * FRAME_DURATION_MS / 1000 + 0.5
SELF_VOICEPRINT_INTERVAL_SEC = 60.0  # マイクの声から自分の声紋を取る最短の間隔（毎回取ると CPU を食う）
SELF_VOICEPRINT_MAX = 30  # マイク由来の自分の声紋の保存件数（由来ごとに、届いた声のサンプルとは別に数える）
# 2 人に似た発話（「A or B?」）とみなす条件
MIXED_MIN_SEC = 4.0  # これより短い発話は 1 人でも似方が不安定なので調べない
MIXED_MIN_SAMPLES = 3  # 両方の話者に必要な見本の件数
MIXED_SECOND_MIN = 0.45  # 2 番目の話者の重心との最低の類似度
MIXED_MAX_GAP = 0.30  # 1 番目と 2 番目の類似度の差の上限（未満）
MIXED_SAME_PERSON = 0.50  # 重心どうしがこれ以上似ていれば、1 人が 2 つのラベルに割れたものとみなす
SELF_ENROLL_SEC = 60.0  # 「自分の声を登録」を押してからマイクの声を基準として取る時間
SELF_BASELINE_MIN = 3  # 自動で取り始めるのに要る基準の件数（自動で取った分は数えない。他の人の声が混ざって基準がずれないように）
MIN_SEGMENT_DURATION = 0.5  # 最小セグメント長(秒)
MAX_SEGMENT_DURATION = 30.0  # 最大セグメント長(秒)
INTERIM_MAX_DURATION = 10.0  # interim 転写に渡す直近音声の最大長(秒)

# 音声ストリーム監視 (サスペンド復帰・出力デバイス切替からの自動復帰)
# 正常時のコールバックは SAMPLE_RATE/FRAME_SIZE ≒ 33 回/秒 で、無音の sink でも
# 途切れない。数秒の途絶は即ストリーム死亡を意味する。
STREAM_STALL_SEC = 15.0  # フレーム途絶をこの秒数で死亡と判定
STREAM_CHECK_INTERVAL = 2.0  # ウォッチドッグのチェック間隔(秒)
STREAM_RESOLVE_INTERVAL = 10.0  # デフォルト Sink 変更チェックの間隔(秒)
STREAM_RETRY_SEC = 5.0  # 再接続失敗時の待機(秒)
STREAM_DEGRADED_RETRY_SEC = 30.0  # 一部デバイスを開けなかった場合の再試行間隔(秒)
# 再試行は全ストリームの張り替えを伴い音が欠ける。空振りが続く間は指数的に伸ばす
STREAM_DEGRADED_RETRY_MAX_SEC = 300.0

# wpctl / pactl / pw-dump などローカル IPC の呼び出しタイムアウト(秒)。
# いずれもローカルのサウンドサーバーに聞くだけで通常は数十ミリ秒で返る。
# 待たされる = サーバーが刺さっているということなので、長い上限を置いても
# 復帰は早まらない。これらはキャプチャスレッド上で同期的に走り、shutdown の
# join は 5 秒なので、その予算に収まる長さにしておく必要がある
IPC_TIMEOUT_SEC = 1.5

# 終了時、全スレッドの join に使える合計時間(秒)。個別に上限を持たせると
# 応答しないスレッドの数だけ待ち時間が積み上がり、clerk-util restart の
# 停止待ち予算を超えてしまうため、全体の期限として使う
SHUTDOWN_JOIN_BUDGET_SEC = 5.0

# --- AI Console (PTY) ---
# 実表示行数ぶんしか grid が無いと、TUI の cursor up による再描画が
# スクロールアウトした行に届かず、古い版がスクロールバックに残る。
# grid を長く取れば cursor up が必ず届くのでこの重複は起きない。
# PTY は1本しか立てず、pyte の buffer は疎なので長くしても実害がない。
# 押し出された行を退避する処理はあえて持たない。
VIRTUAL_ROWS = 10000
# 子に伝える実際の端末の高さ。VIRTUAL_ROWS とは別物——pyte 側の margins は
# screen.lines (常に VIRTUAL_ROWS) 基準で決まるので、実 PTY の行数を小さく
# しても index() によるスクロールは起きず grid は変わらず育つ(cmd.exe で
# 80 行出力しても 24 行の PTY で欠けないことを確認済み)。
# 一方で実行数を VIRTUAL_ROWS 本体に合わせると、Windows の ConPTY 上で
# Claude Code の fullscreen レンダラーが壊れ、本文の直後から入力欄の手前
# (2000行超) までが常に空行になる現象を確認した(Linux の POSIX pty では
# 再現しない)。Windows だけ実端末らしい行数を伝えて回避する。
# POSIX pty では VIRTUAL_ROWS のまま伝える。低く伝えると、子が行番号を絶対
# 指定する描画や全面の描き直しが grid の上端 (0〜49 行) に入り、その下に古い
# 画面が残る。クライアントは max_row までを見せるので、古い入力欄だけが見え、
# 打った文字が上端の見えない位置に出て「入力できない」ように見える。
CONSOLE_PTY_ROWS = 50 if sys.platform == "win32" else VIRTUAL_ROWS
DEFAULT_COLS = 120
# ブラウザが決めた列数を覚えておく先。デーモンを再起動するたびに 120 桁へ
# 戻ると、子はページが幅を報せてくるまでその幅で描き、その履歴が残る
CONSOLE_COLS_FILE = os.path.join(DATA_DIR, "console.cols")
# AI 分析の対象外にする話題。空・不在なら「どんな会話でも分析する」。
# スキル (src/shadow_clerk/skills/clerk-meeting-helper) がこのファイルを読む
FORBID_ANALYZE_FILE = os.path.join(DATA_DIR, "forbid-ai-analyze.txt")
# 聞き間違い候補。glossary が訳語の表なのに対し、こちらは「読み取るときに
# 文脈で判断が要る対」を貯める。どちらも transcript には適用しない
MISHEARD_FILE = os.path.join(DATA_DIR, "misheard.tsv")
CONSOLE_TICK_SEC = 0.1            # grid の差分を配信する間隔(秒)
# grid が非空でこの秒数変化しなければ TUI 起動完了とみなす。Claude Code は起動直後に
# 警告を数行出してから 0.6〜0.8 秒黙り、そのあと入力欄を描く。0.5 秒ではこの間を
# ready と誤判定するので、間を越える 1.0 秒にする(誤判定は打ち直しでも救うが、
# 普段の経路で打ち直しに頼らないため)
CONSOLE_READY_QUIET_SEC = 1.0
CONSOLE_READY_TIMEOUT_SEC = 15.0  # ready 判定の上限(秒)。超えたら諦めて送る
# 初期プロンプトの本文と Enter の間に置く待ち。TUI (Ink 等) は 1 回の read で
# 届いた末尾の CR を「送信」ではなく貼り付けの一部として吸収してしまうため、
# 本文が入力欄に収まったのを見てから Enter を別の書き込みとして送る
CONSOLE_BELOW_CURSOR_ROWS = 8     # カーソルより下に TUI が描く行を拾う窓の深さ
CONSOLE_SUBMIT_DELAY_SEC = 0.4
# 上の CR を送っても、TUI 側の入力ハンドラがまだ描画に追いついていないと
# 「送信」ではなく改行として吸収され、入力欄に居座ることがある(実機で確認: 見た目は
# 静止していても、この時点ではまだ Enter を受け付けていない)。入力欄の内容が
# 変わるまで、間隔を空けて Enter を送り直す
CONSOLE_SUBMIT_RETRY_SEC = 2.0
CONSOLE_SUBMIT_MAX_RETRIES = 5
# ready を誤判定して入力欄が出る前に本文を打つと、本文は捨てられる。本文が画面に
# 出るのをこの秒数待ち、出なければ打ち直す
CONSOLE_TYPE_VERIFY_SEC = 1.5
CONSOLE_TYPE_MAX_RETRIES = 3
CONSOLE_TYPE_SCAN_ROWS = 20       # 折り返した本文を探すためカーソルより上を見る行数

# SSE クライアントごとのキューの上限。tick スレッドが 100ms ごとに console
# イベントを積むため、追いつけないクライアント（タブが背景に回った、
# ネットワークが詰まった等）を無制限のキューで放置すると際限なくメモリを
# 食う。上限を超えたクライアントは _broadcast 側で切断し、EventSource の
# 自動再接続 + full snapshot での復帰に委ねる。
# console のペイロードは 1 件が大きくなりうる（グリッドの dirty 行を
# render_rows したもの）ため、件数の上限だけでは実質的なメモリ上限に
# ならない。grid が VIRTUAL_ROWS に達したときのリセットでペイロードを
# 小さく保つ対策（_daemon_console._emit_diff）と合わせても、上限の桁数
# 自体を1桁下げて安全側に倒しておく
SSE_QUEUE_MAXSIZE = 100

DEFAULT_CONFIG = {
    "translate_language": "en",
    "auto_translate": False,
    "auto_summary": False,
    "default_language": None,
    "default_model": "small",
    "output_directory": None,
    # 文字起こしの置き場所の区分。先頭が既定（非公開側）で、会議名のない記録もそこに入る
    "transcript_categories": ["private", "sharable", "isolated"],
    "llm_provider": "claude",
    "api_endpoint": None,
    "api_model": None,
    "api_key_env": "SHADOW_CLERK_API_KEY",
    # reasoning/thinking モデルで interim・翻訳の思考過程出力を抑制する
    # (Qwen3 等の vLLM で enable_thinking=false を送る)。要約は品質のため常に思考する。
    "api_disable_thinking": False,
    "claude_cli_path": "claude",
    "claude_cli_model": "haiku",
    "translation_claude_model": None,  # null = claude_cli_model に従う
    "custom_commands": [],
    "dashboard_port": 8765,  # clerk-daemon の待ち受けと clerk-util の送り先。--dashboard-port が優先
    "gui_scale": 0,          # clerk-util gui の表示倍率。0 は自動検出
    "initial_prompt": None,
    # 音声デバイス。null = OS のデフォルトに追従。値はデバイス名（番号は不安定）
    "mic_device": None,
    "monitor_device": None,
    "voice_command_key": "f23",
    "wake_word": "シェルク",
    "whisper_beam_size": 5,        # beam_size (1=高速, 5=高精度)
    "whisper_compute_type": "int8", # int8/float16/float32
    "whisper_device": "cpu",       # cpu/cuda
    "whisper_vad_filter": True,    # Silero VAD で区間内の非音声を落とす
    "whisper_vad_threshold": 0.35, # 0.5 (既定) だと小声の発話の頭が削れる
    # 話者分離 (diarization extra)。声紋の保存は speaker_enrollment を別に有効にしたときだけ
    "speaker_diarization": False,
    "speaker_enrollment": False,
    "diarization_threshold": 0.50,  # コサイン類似度。これ以上で最も似た話者のラベルを付ける
    "diarization_sample_threshold": 0.60,  # これ以上の発話だけ話者の見本にする（弱い一致が別の人をつなぐのを防ぐ）
    "diarization_min_sec": 1.0,     # 識別する発話の最短秒数
    "voiceprint_max_samples": 200,  # 1人あたりの声紋の保存件数
    "voiceprint_min_sec": 3.0,  # これより短い発話は声紋に足さない
    "voiceprint_cluster_min_samples": 10,  # これ未満の人は塊に分けず、除外もしない
    "voiceprint_cluster_distance": 0.6,  # 平均連結で併合するコサイン距離の上限
    "voiceprint_main_similarity": 0.5,  # 主の塊との重心類似度がこれ以上なら「いつもの声」
    "voiceprint_outlier_max": 2,  # 除外中になる塊の最大件数
    "voiceprint_high": 0.60,  # 会議内クラスタをこのスコア以上（かつマージン以上）で名前と断定する
    "voiceprint_low": 0.50,  # このスコア以上なら「名前?」（未確定）
    "voiceprint_margin": 0.05,  # 断定に必要な 1 位と 2 位のスコア差
    "voiceprint_non_attendee_penalty": 0.05,  # 参加者外の人に当てるとき閾値に足す値
    "voiceprint_min_utterances": 2,  # クラスタの発話がこれ未満なら名前を出さない
    "voiceprint_outlier_ratio": 0.03,  # 除外中になる塊の、全体に対する最大割合
    "self_group": "",
    "self_name": "",  # 自分の名前。話者分離と声紋の登録が有効なら、マイクの声から自分の声紋を取る
    "interim_transcription": False,
    "interim_translation": True,  # interim_transcription の出力を翻訳して dashboard に流す
    "interim_translation_provider": None,  # null=auto / "api" / "libretranslate" / "claude"
    "interim_model": "base",
    "ui_language": "ja",
    "translation_provider": None,
    "libretranslate_endpoint": None,
    "libretranslate_api_key": None,
    "libretranslate_spell_check": False,
    "spell_check_model": "mbyhphat/t5-japanese-typo-correction",
    "summary_source": None,
    "summary_language": None,
    "summary_hiragana_step": True,
    "summary_length": "half",
    "translation_hiragana_step": True,
    "japanese_asr_model": "default",  # default / kotoba-whisper / reazonspeech-k2 / parakeet-ja
    "kotoba_whisper_model": "kotoba-tech/kotoba-whisper-v2.0-faster",
    "english_asr_model": "default",
    "interim_japanese_asr_model": "default",
    # whisper / moonshine。japanese_asr_model が default 以外なら ja はそちらが優先
    "asr_engine": "whisper",
    "interim_asr_engine": "whisper",
    "reazonspeech_model": "ja",  # ja / ja-en (日英バイリンガル)
    "reazonspeech_precision": "fp32",  # fp32 / int8 / int8-fp32 (fp16 は無効)
    # Google Calendar 連携
    "gcal_integration": False,
    "gcal_credentials_file": None,   # OAuth credentials.json のパス
    "gcal_token_file": None,         # 認証済みトークンの保存先 (default: DATA_DIR/gcal_token.json)
    "gcal_calendar_id": "primary",
    "gcal_buffer_seconds": 30,       # 開始 N 秒前に start_meeting を送信
    "gcal_end_buffer_minutes": 1,    # 終了 N 分後に end_meeting を送信
    "gcal_switch_window_minutes": 3, # 次の会議へ切り替える前に見る直近の分数
    "gcal_switch_max_chars": 30,     # その間の発話がこの文字数以下なら切り替える
    # AI Console
    "auto_analyze": False,
    # 議事録を AI コンソール側に作らせる。会議を生で見ていて過去回も
    # 読んでいるぶん質が上がる。コンソールが走っていなければ従来どおり
    # LLM で作る——落とさないと議事録が 1 つも出来ない
    "auto_summary_via_console": True,
    "ai_assistant_command": "claude",
    "ai_assistant_args": "",
    "ai_assistant_init_prompt": "/clerk-meeting-helper {transcript} {lang}",
    "ai_assistant_workdir": "",
    # 会議中の AI が、会議のフォルダのほかに参考にしてよいフォルダ（全会議共通）。相対パスはデータフォルダから
    "ai_reference_dirs": [],
    # 任意パスの配布先を覚える。組み込み (claude/agents) は常に見るので入らない
    "skill_install_targets": [],
    # Welcome モーダルで「再度表示しない」が選ばれたか。config.yaml の有無は
    # 初回の印にならない——clerk-util read-config が既定値のファイルを書くため
    "welcome_dismissed": False,
    # 更新モーダルで「あとで」を押された版。同じ版では二度と出さない
    "skill_update_dismissed_version": "",
    # Claude talk mode
    "talk_voicevox_url": "http://localhost:50021",
    "talk_speaker_id": 3,           # VOICEVOX のスタイル ID
    "talk_speed": 1.0,              # 話速 0.5〜2.0
    "talk_pitch": 0.0,              # 音高 -0.15〜0.15
    "talk_intonation": 1.0,         # 抑揚 0.0〜2.0
    "talk_volume": 1.0,             # 音量 0.0〜2.0
    "talk_output_devices": [],      # 再生先のデバイス名。空ならデフォルト出力
    "talk_model": "",               # 空なら claude の既定
    "talk_allowed_tools": "WebSearch,WebFetch,Read,Grep,Glob",
    "talk_language": "",            # 空なら translate_language。TTS 非対応ならその既定言語
    "talk_personas": {},            # name → 性格・応答の仕方
    "talk_default_persona": "",
    "talk_engine": "console",        # console = AI Console の talk 枠 + clerk-talk skill / headless = claude -p
    "talk_route_app": "",            # 最後に選んだ「Claude の声を届ける先」のアプリ名（開始モーダルの初期値）
    "talk_echo_tail_sec": 0.3,       # 読み上げ終了後この秒数までに始まった monitor の行を Claude の声とみなす（再生・録音の遅れ分）
    "talk_workdir": "",              # 会話役の作業ディレクトリ。空なら ai_assistant_workdir → DATA_DIR/workspace
    "english_accent": "american",    # 練習する英語（american / british）。発音の判定・発音記号・図鑑の声・お手本の声を揃える
    "pronounce_british": False,      # イギリス英語の発音を判定するか。ゲート（PER 15%）を通っていないので既定 off（試験的）
    "talk_piper_voice": "recommended:american",    # ja 以外の文を読む piper の声。random / random:<なまり>（VCTK から会話ごとに選ぶ）/ recommended:american|british / p239 などで固定
    "talk_filler_sec": 8,           # [自分] 行のあと応答がこの秒数来なければ「えーっと」などを挟む。0 で無効
    "talk_floor_wait_sec": 10,       # 届け先ありで相手が話している（中間文字起こしに文字がある）間、話し出すのを最長この秒数待つ。0 で待たない
    # 読み上げ中・生成中にこれを含む発言があれば止める。部分一致なので「まとめて」に当たる
    # 「とめて」のような短いかなは入れない。英数字の語は単語単位で照合
    "talk_stop_words": ["待って", "ストップ", "止めて", "やめて", "stop", "wait", "hold on"],
    # 発音フィードバック（音素レベル）
    "pronounce_enabled": False,      # 既定 off。モデルが 1.2GB あるので明示的に有効化させる
    "pronounce_model": "facebook/wav2vec2-xlsr-53-espeak-cv-ft",
    "pronounce_device": "cpu",
    "pronounce_idle_unload_sec": 600,  # この秒数使われなければモデルを解放する
    "pronounce_threads": 0,          # torch のスレッド上限。0 なら torch の既定にまかせる
    "kana_hint": False,              # 既定 off。かな認識モデルが 1.2GB あり、kana-hint extra が要る
}

# セッションファイル
SESSION_FILE = os.path.join(DATA_DIR, ".clerk_session")
PID_FILE = os.path.join(DATA_DIR, "daemon.pid")
LOG_FILE = os.path.join(DATA_DIR, "daemon.log")
GLOSSARY_FILE = os.path.join(DATA_DIR, "glossary.txt")
CONFIG_PRESETS_FILE = os.path.join(DATA_DIR, "config-presets.yaml")
TALK_PRESETS_FILE = os.path.join(DATA_DIR, "talk-presets.yaml")
# 最初から入っている「Claude と会話」のモード。消すと talk-presets.yaml の removed_builtins に残り、出なくなる。
# 同じ名前で保存すれば、保存したほうが使われる
BUILTIN_TALK_PRESETS: tuple[dict, ...] = (
    {"name": "英語の練習", "fields": {"topic": "英語の練習をしたい", "skill": "clerk-practice"}},
    {"name": "Japanese Lesson", "fields": {"topic": "I want to practice Japanese.", "skill": "clerk-practice"}},
    {"name": "会議の振り返り", "fields": {"topic": "会議での自分の話し方を振り返りたい",
                                        "skill": "clerk-conversation-retrospective"}},
)

# 音声コマンド検出パターン生成
# 既知のウェイクワードには Whisper の誤認識揺れを許容するパターンを用意
_KNOWN_WAKE_PATTERNS: dict[str, str] = {
    "シェルク": r"(?:sheruku|シェル[クグ]|シエル[クグ]|シュル[クグ])",
    "クラーク": r"(?:clerk|[ブプグクフ][ラー]{1,3}[ーッ]?[クゴグ]|フランク)",
}

# 清音/濁音/半濁音グループ（各文字がどのグループに属するか）
_DAKUTEN_GROUPS: list[str] = [
    "カガ", "キギ", "クグ", "ケゲ", "コゴ",
    "サザ", "シジ", "スズ", "セゼ", "ソゾ",
    "タダ", "チヂ", "ツヅ", "テデ", "トド",
    "ハバパ", "ヒビピ", "フブプ", "ヘベペ", "ホボポ",
]
_CHAR_TO_GROUP: dict[str, str] = {}
for _g in _DAKUTEN_GROUPS:
    for _ch in _g:
        _CHAR_TO_GROUP[_ch] = _g

# 小書き↔通常ペア
_KOGAKI_PAIRS: dict[str, str] = {}
for _pair in ["ァア", "ィイ", "ゥウ", "ェエ", "ォオ", "ャヤ", "ュユ", "ョヨ", "ッツ"]:
    for _ch in _pair:
        _KOGAKI_PAIRS[_ch] = _pair


def _generate_katakana_pattern(word: str) -> str:
    """カタカナ文字列から Whisper 誤認識揺れを許容する正規表現パターンを生成。

    非カタカナ入力は re.escape() にフォールバック。
    """
    # None/空文字はそのまま escape
    if not word:
        return re.escape(word or "")
    # カタカナ判定（長音符も許容）
    if not all(
        '\u30A0' <= ch <= '\u30FF' or ch == 'ー' for ch in word
    ):
        return re.escape(word)

    parts: list[str] = []
    for ch in word:
        if ch == 'ー':
            parts.append('ー?')
        elif ch in _CHAR_TO_GROUP:
            group = _CHAR_TO_GROUP[ch]
            # 小書きペアも含める
            chars = set(group)
            for g_ch in group:
                if g_ch in _KOGAKI_PAIRS:
                    chars.update(_KOGAKI_PAIRS[g_ch])
            parts.append(f'[{"".join(sorted(chars))}]')
        elif ch in _KOGAKI_PAIRS:
            parts.append(f'[{_KOGAKI_PAIRS[ch]}]')
        else:
            parts.append(re.escape(ch))

    kata_pat = ''.join(parts)

    # ひらがなバリアント生成（カタカナ→ひらがな: U+30A0→U+3040 差分=0x60）
    hira_pat = ''.join(
        chr(ord(ch) - 0x60) if '\u30A1' <= ch <= '\u30F6' else ch
        for ch in kata_pat
    )

    return f'(?:{kata_pat}|{hira_pat})'


def build_wake_word_patterns(wake_word: str | None) -> tuple[re.Pattern, re.Pattern]:
    """wake_word 設定値から PREFIX/SUFFIX パターンを生成。

    None/空文字の場合は絶対にマッチしないパターンを返す。
    """
    if not wake_word or not wake_word.strip():
        wake_word = str(DEFAULT_CONFIG["wake_word"])
    pat = _KNOWN_WAKE_PATTERNS.get(wake_word)
    if pat is None:
        pat = _generate_katakana_pattern(wake_word)
    prefix = re.compile(rf"(?i)^[\s]*{pat}[,、\s]*")
    suffix = re.compile(rf"(?i)[,、\s]*{pat}[\s]*$")
    return prefix, suffix


# デフォルトパターン（後方互換）
VOICE_CMD_PREFIX, VOICE_CMD_SUFFIX = build_wake_word_patterns(
    str(DEFAULT_CONFIG["wake_word"])
)
def fold_command_text(text: str) -> str:
    """音声コマンドの照合用に表記をそろえる。全角・半角（NFKC）とひらがな→カタカナ。
    音声認識のエンジンによって「ワンオンワン」が「わんおんわん」になっても同じコマンドに当たるように"""
    return "".join(chr(ord(c) + 0x60) if "ぁ" <= c <= "ゖ" else c for c in unicodedata.normalize("NFKC", text))


def compile_command_pattern(pattern: str) -> re.Pattern:
    """コマンドのパターン（組み込み・custom_commands）。照合する文と同じく fold_command_text でそろえる。
    全角の記号は書いたとおりの文字として扱う（「天気は？」の ？ は NFKC で ? になり、直前の字が省略可になってしまう）"""
    def literal(m: re.Match[str]) -> str:
        folded = unicodedata.normalize("NFKC", m[0])
        return re.escape(folded) if set(folded) & set(r".^$*+?{}[]\|()-") else m[0]
    return re.compile(fold_command_text(re.sub(r"[^\x00-\x7f]", literal, pattern)), re.IGNORECASE)


VOICE_COMMANDS = [
    (compile_command_pattern(r"(言語設定なし|unset\s*language)"), "unset_language"),
    (compile_command_pattern(r"(言語.*(日本語|ja)|language.*ja)"), "set_language ja"),
    (compile_command_pattern(r"(言語.*(英語|en)|language.*en)"), "set_language en"),
    (compile_command_pattern(r"(会議.*開始|start\s*meeting)"), "start_meeting"),
    (compile_command_pattern(r"(会議.*終了|end\s*meeting)"), "end_meeting"),
    (compile_command_pattern(r"(翻訳.*(?:開始|始め)|(?:本|ほん)やく.*(?:開始|始め)|start\s*translat)"), "translate_start"),
    (compile_command_pattern(r"(翻訳.*(?:停止|止め)|(?:本|ほん)やく.*(?:停止|止め)|stop\s*translat)"), "translate_stop"),
]
