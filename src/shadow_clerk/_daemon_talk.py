"""Shadow-clerk daemon: Claude talk mode（音声で Claude と議論する）

[自分] 行を engine（会話の担い手）に渡し、engine の応答を [Claude] 行として transcript に書きつつ読み上げる。
TTS・monitor の抑制・制止・つなぎの一言はここが持つ。
"""
from __future__ import annotations

import datetime
import logging
import os
import re
import threading
import time
from collections import deque
from typing import Any, Callable

from shadow_clerk._daemon_config import load_config
from shadow_clerk._daemon_talk_engine import TalkContext, TalkEngine, TalkStartError, make_engine
from shadow_clerk._daemon_talk_route import TalkRoute, make_route
from shadow_clerk._daemon_talk_prompt import (filler_phrase, probe_phrase, requested_language, resolve_talk_language,
                                              yield_phrase)
from shadow_clerk._daemon_talk_speech import BrowserSpeech
from shadow_clerk._daemon_tts import TtsBackend, TtsError, TtsPlayer, make_backend, make_player
from shadow_clerk._daemon_tts_piper import make_foreign_backend
from shadow_clerk.domain import (EchoFilter, Language, SayText, SpeechTab, SpokenSpan, Speaker, TalkPersona, TalkVoice,
                                 TranscriptLine)
from shadow_clerk.domain.ai_assistant import AiAssistantConfig
from shadow_clerk.i18n import t

__all__ = ["TalkDriver", "TalkStartError", "one_line", "now_timestamp", "stop_pattern", "resolve_talk_workdir"]

logger = logging.getLogger("shadow-clerk")

def one_line(text: str) -> str:
    """transcript の1行形式を壊さないよう、改行と連続空白を1つの空白にまとめる"""
    return " ".join(text.split())


def now_timestamp() -> str:
    return datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def stop_pattern(words: object) -> re.Pattern[str] | None:
    """制止の言葉の照合パターン。英数字の語は単語単位で照合する（"wait" が "waiter" に当たらないように）"""
    if not isinstance(words, list):
        return None
    alts = [rf"\b{re.escape(w)}\b" if w.isascii() else re.escape(w)
            for w in (str(x).strip() for x in words) if w]
    return re.compile("|".join(alts), re.IGNORECASE) if alts else None


def _line_texts(lines: list[TranscriptLine]) -> list[str]:
    return [tl.format().rstrip("\n") for tl in lines]


def _float_setting(config: dict, key: str, default: float, lo: float, hi: float) -> float:
    try:
        value = float(config.get(key, default))
    except (TypeError, ValueError):
        return default
    return value if lo <= value <= hi else default


def resolve_talk_workdir(config: dict, requested: str | None) -> str:
    """会話役の作業ディレクトリ。開始時の指定 → talk_workdir → ai_assistant_workdir → DATA_DIR/workspace。

    開始時に明示された場所が無いときは黙ってホームに落とさない。違うリポジトリで作業を始めてしまうため
    """
    if requested and requested.strip():
        path = os.path.expanduser(requested.strip())
        if not os.path.isdir(path):
            raise TalkStartError(t("talk.workdir_missing", path=path))
        return path
    return AiAssistantConfig.from_config(config).resolve_workdir(str(config.get("talk_workdir") or ""))


# つなぎどうしの最短間隔（秒）。返事待ちのたびに挟むと、うるさく同じ言葉が続いて聞こえる
FILLER_COOLDOWN_SEC = 30.0
# 中間文字起こしがこの秒数更新されなければ話し終えたとみなす（確定行が捨てられて消されなかったときの保険）
SPEAKING_STALE_SEC = 4.0
_FLOOR_POLL_SEC = 0.1
MIC_VOICE_INTERVAL_SEC = 0.5  # mic の VAD が声を検出している間、on_voice を呼ぶ間隔
# 届け先ありの会議で話し出す前に一声出して黙る秒数（反響の遅れ talk_echo_tail_sec の後）。
# その間に monitor に PROBE_VOICE_FRAMES 以上の声のフレーム（30ms）があれば、誰かと話し出しが重なった
PROBE_WAIT_SEC = 0.5
PROBE_VOICE_FRAMES = 5
_PROBE_PLAY_LIMIT_SEC = 3.0  # 一声の再生を待つ上限
_VOICE_RECENT_SEC = 1.0  # 譲った後、monitor のこの秒数に声が無ければ相手は黙った
_YIELD_LINE_WAIT_SEC = 3.0  # 譲った後、相手が黙ってから発言の確定行を待つ上限
# talk 終了後もこの秒数はモニターの文字起こしを捨てる（stop() の後もキューに積まれた音声が ASR を通ってくる）
STOP_MONITOR_GRACE_SEC = 5.0
# かな・漢字を含む文は日本語。聞き取りの言語が英語でも、日本語の説明は VOICEVOX で読む
_JA_SCRIPT_RE = re.compile(r"[\u3040-\u30ff\u3400-\u9fff]")

# "Claude、〇〇して" のような Claude 宛ての依頼・質問を検出する
# 先頭に Claude（日本語 ASR では「クロード」）があり、依頼（て形・ください・お願い、英語は Can you … など）
# または疑問（?）で終わる。句点と、聞き取りのかな注記「(まとめた?)」（kana_hint）は落としてから見る
_CLAUDE_REQUEST_RE = re.compile(
    r'^(?:[Cc]laude|クロード)[、,。]?\s*(?:'
    r'.+(?:[てで](?:ください|下さい|ほしい|みて|くれ|くれない)?|(?:お|ご)[^、。]*(?:ください|下さい)'
    r'|お願い(?:します|いたします|できますか)?|[?？]|ませんか[?？]?)$'
    r'|(?:(?:can|could|would|will) you|please|tell|show|explain|summari[sz]e|give|help|what|how|why|when|where|who|which)\b)',
    re.IGNORECASE)
_LINE_TAIL_RE = re.compile(r'(?:\s*\([^()]*\?\)|[\s。．.!！])+$')
# 進行形・です/ます形で終わる場合は依頼ではない（例: "Claudeにやらせてます"）
_NON_REQUEST_SUFFIX_RE = re.compile(r'(?:います|ています|てます|ていた|いた|いる|ている)$')


def _is_addressed_to_claude(text: str) -> bool:
    """Claude 宛ての依頼・質問か。多人数会議で応答が必要かを判定する"""
    text = _LINE_TAIL_RE.sub("", text)
    return bool(_CLAUDE_REQUEST_RE.match(text)) and not bool(_NON_REQUEST_SUFFIX_RE.search(text))


def mic_voice_due(last: float, now: float, muted: bool, command_mode: bool) -> bool:
    """mic の VAD が声を検出中に on_voice を呼ぶか。ミュート中と PTT / コマンドモード中は呼ばず、呼ぶのは間隔ごと"""
    return not (muted or command_mode) and now - last >= MIC_VOICE_INTERVAL_SEC
_HEARD_LINES_MAX = 20  # 待つ間に届いた発言として返す最大行数

class _PlaybackSpan:
    """読み上げた区間の履歴。マイクの gate に使う。

    開始で開き、実際に鳴り終わった時刻で閉じる。開いている間は、開始より後をすべて読み上げとみなす
    （長い文の途中で VAD が閉じたセグメントは、終了前に文字起こしスレッドへ届く）。

    1文ごとに開閉するので**履歴として持つ**。1区間だけ保持して上書きすると、文1の最中に
    始まったセグメントが、文2が始まった後に届いたときに素通りする（お手本を学習者の発話として
    解析してしまう）。monitor 用の EchoFilter は見積もりで前倒しに記録する別物で、意味を変えない
    """

    def __init__(self, tail_sec: float = 0.3, keep_sec: float = 60.0) -> None:
        self._tail = tail_sec
        self._keep = keep_sec
        self._lock = threading.Lock()
        self._spans: list[list[float | None]] = []  # [start, end or None]

    @property
    def tail(self) -> float:
        return self._tail

    def open(self, start: float) -> None:
        with self._lock:
            self._spans.append([start, None])
            horizon = start - self._keep  # 開いたままの区間は残し、閉じて十分古いものだけ捨てる
            self._spans = [s for s in self._spans if s[1] is None or s[1] >= horizon]

    def close(self, end: float) -> None:
        with self._lock:
            for span in reversed(self._spans):
                if span[1] is None:
                    span[1] = end
                    break

    def clear_part(self, seg_start: float, seg_end: float) -> tuple[float, float]:
        """セグメントのうち、どの読み上げ区間（終了後 tail_sec を含む）とも重ならない最長の部分。

        重なるセグメントを丸ごと捨てると、学習者の試行が届かない。マイクは読み上げも拾うので、
        お手本の直後に言い始めると、お手本の残響と試行が1つのセグメントにつながる。
        重なった部分だけを切り落とす。開いたままの区間（鳴っている途中）はその先をすべて覆う。
        物音で VAD が先に開き、お手本がセグメントの中で鳴った場合も、重なりで判定するので素通りしない（設計書 §10）
        """
        with self._lock:
            blocked = sorted((start, float("inf") if end is None else end + self._tail)
                             for start, end in self._spans)
        best, cur = (seg_start, seg_start), seg_start
        for start, end in blocked:
            if min(start, seg_end) - cur > best[1] - best[0]:
                best = (cur, min(start, seg_end))
            cur = max(cur, end)
        if seg_end - cur > best[1] - best[0]:
            best = (cur, seg_end)
        return best


class TalkDriver:
    def __init__(self, write_line: Callable[[TranscriptLine], None], *,
                 config_loader: Callable[[], dict] = load_config,
                 backend_factory: Callable[[dict, TalkVoice | None], TtsBackend] = make_backend,
                 player_factory: Callable[[TtsBackend, dict, Callable[[str], None]], TtsPlayer] = make_player,
                 foreign_factory: Callable[[dict], TtsBackend | None] = make_foreign_backend,
                 engine_factory: Callable[[str], TalkEngine] = make_engine,
                 route_factory: Callable[[], TalkRoute] = make_route,
                 sink_factory: Callable[[], Any] | None = None,
                 clock: Callable[[], str] = now_timestamp,
                 speech: BrowserSpeech | None = None,
                 heard_language: Callable[[], str | None] = lambda: None,
                 monitor_muted: Callable[[], bool] = lambda: False) -> None:
        self._write_line = write_line
        self._heard_language = heard_language  # いま聞き取っている言語（ユーザーが話している言語）
        self._monitor_muted = monitor_muted
        self._config_loader = config_loader
        self._backend_factory = backend_factory
        self._player_factory = player_factory
        self._foreign_factory = foreign_factory
        self._engine_factory = engine_factory
        self._route_factory = route_factory
        self._sink_factory = sink_factory
        self._clock = clock
        self._speech = speech or BrowserSpeech()
        self._lock = threading.Lock()
        self._active = False
        self._engine: Any = None
        self._engine_name = ""
        self._player: Any = None
        self._foreign: Any = None
        self._route: Any = None
        self._sink: Any = None
        self._echo = EchoFilter()
        self._playback = _PlaybackSpan()
        self._topic = ""
        self._persona: TalkPersona | None = None
        self._glossary = True
        self._early_reply = True  # 確定行を待たずに中間文字起こしから返事を出すか（skill が読む）
        self._skill = ""  # clerk-talk が最初に切り替える skill（空なら議題に沿って話す）
        self._lang = Language.JA
        self._language = ""
        self._workdir = ""
        self._credit = ""
        self._error = ""
        self._filler_sec = 0.0
        self._stop_re: re.Pattern[str] | None = None
        self._said = 0  # 話した回数。つなぎのタイマーが「その後に話したか」を見る
        self._filler_said = -1  # 最後につなぎを挟んだときの _said。1回の返事待ちに1回まで
        self._filler_at = float("-inf")  # 最後につなぎを挟んだ時刻（monotonic）
        self._filler_last = ""
        self._filler_timer: threading.Timer | None = None
        self._sound_at = float("-inf")  # 最後に誰かの声（mic・monitor・行・Claude の読み上げ）があった時刻（monotonic）
        self._probe_last = ""
        self._floor_wait_sec = 0.0
        self._heard: dict[str, float] = {}  # source → 中間文字起こしに文字が出た最後の時刻（monotonic）
        self._interim: dict[str, str] = {}  # source → 確定前の最新の中間文字起こし
        self._monitor_voice: deque[float] = deque(maxlen=400)  # 届け先ありで monitor に声があったフレームの時刻（time.time()）
        self._lines_seen = 0  # talk mode 中に届いた [自分]・[相手] 行の数
        self._last_display: tuple[str, int] | None = None  # 最後に書いた display と、そのときの _lines_seen
        self._recent_lines: deque[TranscriptLine] = deque(maxlen=_HEARD_LINES_MAX)
        self._stopped_at: float = float("-inf")  # stop() を呼んだ時刻（monotonic）
        self._was_routed = False  # stop() した会話が届け先ありだったか。猶予中の monitor の扱いを決める

    def start(self, topic: str, persona: str | None, workdir: str | None = None,
              route: str | None = None, glossary: bool = True, early_reply: bool = True, skill: str = "",
              voice: TalkVoice | None = None) -> None:
        """voice を渡せば、この会話はその声で読む（モードの声）。None なら文ごとに config の声を読む"""
        with self._lock:
            if self._active:
                return
            config = self._config_loader()
            resolved = resolve_talk_workdir(config, workdir)
            backend = self._backend_factory(config, voice)
            try:
                backend.check()
            except TtsError as e:
                raise TalkStartError(str(e)) from e
            lang = resolve_talk_language(requested_language(config), backend)
            chosen = TalkPersona.resolve(TalkPersona.all_from_config(config.get("talk_personas")),
                                         persona, config.get("talk_default_persona"))
            route_obj, sink = None, None
            if route:
                route_obj = self._route_factory()
                if not route_obj.available():
                    raise TalkStartError(t("talk.route_unavailable"))
                sink = self._sink_factory() if self._sink_factory else route_obj.make_sink(route)
                try:
                    source_port = sink.start()
                except TtsError as e:
                    raise TalkStartError(str(e)) from e
                player = TtsPlayer(backend, sink.play, self._report_error)
            else:
                player = self._player_factory(backend, config, self._report_error)
            foreign = self._foreign_factory(config)
            player.set_foreign(foreign)  # ja 以外の文は piper で読み、届け先にも流す
            player.set_remote(self._speech, lambda: not self._with_others())  # piper が無ければダッシュボードのブラウザで読む
            tail_sec = _float_setting(config, "talk_echo_tail_sec", 0.3, 0.0, 30.0)
            echo = EchoFilter(tail_sec=tail_sec)
            player.set_on_played(lambda text, s, e: echo.record(SpokenSpan(s, e, text)))
            player.set_on_span(self._playback_span)
            name = "headless" if config.get("talk_engine") == "headless" else "console"
            filler_sec = _float_setting(config, "talk_filler_sec", 0.0, 0.0, 600.0)
            floor_wait_sec = _float_setting(config, "talk_floor_wait_sec", 10.0, 0.0, 60.0)
            stop_re = stop_pattern(config.get("talk_stop_words"))
            try:
                if route_obj is not None:
                    route_obj.connect(route, source_port)
                engine = self._engine_factory(name)
                engine.start(TalkContext(topic, chosen, lang, resolved, config,
                                         self._engine_say, self._engine_ended))
            except Exception:
                if route_obj is not None:
                    route_obj.disconnect()
                if sink is not None:
                    sink.stop()  # play スレッドが pw-cat への書き込みで詰まっていても、先に止めれば close が待たされない
                player.close()
                raise
            self._engine, self._engine_name, self._player, self._foreign = engine, name, player, foreign
            self._route, self._sink, self._echo = route_obj, sink, echo
            self._playback = _PlaybackSpan(tail_sec=tail_sec)
            self._topic, self._persona, self._lang, self._glossary = topic, chosen, lang, glossary
            self._language, self._workdir, self._early_reply, self._skill = lang.value, resolved, early_reply, skill
            self._credit, self._error = backend.credit(), ""
            self._filler_sec, self._floor_wait_sec, self._stop_re = filler_sec, floor_wait_sec, stop_re
            self._active = True  # つなぎは [自分] 行のあとだけ。口火の前に挟むと最初の質問より先に話してしまう
            logger.info("talk: 開始 (engine=%s, topic=%r, persona=%s, language=%s)",
                        name, topic, chosen.name if chosen else "-", lang.value)

    def stop(self, player: Any = None) -> None:
        """talk mode を終える。player を渡すと、その再生器の会話のときだけ終える"""
        with self._lock:
            if not self._active or (player is not None and self._player is not player):
                return
            self._active = False
            self._stopped_at = time.monotonic()
            self._was_routed = self._route is not None
            engine, player = self._engine, self._player
            route, sink = self._route, self._sink
            self._engine = self._player = self._route = self._sink = None
        # engine の後始末（子の終了待ち）と再生の後始末はロックの外で
        engine.stop()
        if route is not None:
            route.disconnect()
        if sink is not None:
            sink.stop()  # player.close の前に止める（play スレッドの書き込み待ちを解く）
        player.close()
        logger.info("talk: 終了")

    def route_targets(self) -> dict:
        """届ける先の候補。同じアプリの録音ストリームは1つにまとめる（つなぐときはアプリ単位）"""
        route = self._route_factory()
        if not route.available():
            return {"available": False, "targets": []}
        seen: dict[str, str] = {}
        for target in route.targets():
            seen.setdefault(target.app, target.label)
        return {"available": True, "targets": [{"app": a, "label": label} for a, label in seen.items()]}

    @property
    def active(self) -> bool:
        return self._active

    @property
    def uses_glossary(self) -> bool:
        """用語集で文字起こしを置き換え、skill に読ませるか。talk mode 外では常に使う"""
        return not self._active or self._glossary

    @property
    def routed(self) -> bool:
        """届け先ありの talk mode か。会議のほかの参加者に声が届く"""
        return self._active and self._route is not None

    def _with_others(self) -> bool:
        """ほかの参加者と話しているか。届け先があっても monitor をミュートしていれば相手の声を聞いていない
        （録画のために声を流しているだけの1人の練習など）ので、1対1と同じに扱う"""
        return self._route is not None and not self._monitor_muted()

    def on_voice(self, source: str) -> None:
        """source が話している。monitor は中間文字起こしに文字が出たとき、mic は VAD が声を検出している間。
        確定行の処理（clear_interim）か SPEAKING_STALE_SEC の無更新で消える"""
        self._heard[source] = self._sound_at = time.monotonic()

    def on_interim(self, source: str, text: str = "") -> None:
        """source の中間文字起こしに文字が出た。最新の文字を、確定行が来るまで interim_texts() で渡す"""
        self.on_voice(source)
        if text:
            self._interim[source] = text

    def clear_interim(self, source: str) -> None:
        self._heard.pop(source, None)
        self._interim.pop(source, None)

    def speaking(self) -> list[str]:
        """話している source（monitor は中間文字起こし、mic は VAD）。transcript の確定行を待つより早く「話している」と分かる"""
        now = time.monotonic()
        return sorted(s for s, at in list(self._heard.items()) if now - at < SPEAKING_STALE_SEC)

    def on_monitor_voice(self, at: float) -> None:
        """届け先ありの talk mode で、monitor のフレーム（30ms）に声があった。Claude の声も含む（数えるときに除く）"""
        self._monitor_voice.append(at)

    def _monitor_voice_after(self, since: float) -> int:
        """since より後の、Claude の読み上げ（終了後 tail まで）と重ならない monitor の声のフレーム数"""
        return sum(1 for at in list(self._monitor_voice) if at > since and not self._echo.overlaps(at, at))

    def interim_texts(self) -> dict[str, str]:
        """話している source の、確定前の最新の文字。軽いモデルの文字なので誤認識を含む"""
        live = self.speaking()
        return {s: t for s, t in list(self._interim.items()) if s in live}

    def _monitor_filtered(self, routed: bool) -> bool:
        """monitor の文字起こしを routed（届け先あり）/ 非 routed の規則で扱う期間か。
        talk 中はいまの経路、stop() 後 STOP_MONITOR_GRACE_SEC 秒間は終えた会話の経路で見る
        （キューに積まれた音声が stop() 後も ASR を通ってくるため）"""
        if self._active:
            return (self._route is not None) == routed
        return self._was_routed == routed and time.monotonic() - self._stopped_at < STOP_MONITOR_GRACE_SEC

    def is_suppressed(self, source: str) -> bool:
        """この source の文字起こしを捨てるか。届け先が無い talk mode の monitor（Claude の声しか来ない）"""
        return source == "monitor" and self._monitor_filtered(routed=False)

    def is_echo(self, source: str, seg_start: float, seg_end: float, text: str) -> bool:
        """届け先ありの talk mode で、monitor の区間が Claude の読み上げ中（終了後 tail まで）か。text は使わない（時間だけで判定）"""
        return source == "monitor" and self._monitor_filtered(routed=True) and self._echo.overlaps(seg_start, seg_end)

    def _playback_span(self, start: float, end: float | None) -> None:
        if end is None:
            self._playback.open(start)
        else:
            self._playback.close(end)
            self._sound_at = time.monotonic()

    def clear_part(self, seg_start: float, seg_end: float) -> tuple[float, float]:
        """セグメントのうち読み上げ区間と重ならない最長の部分。発音フィードバックの gate（設計書 §8.1、§10）"""
        return self._playback.clear_part(seg_start, seg_end)

    def hides_interim(self, source: str, seg_start: float, seg_end: float) -> bool:
        """中間文字起こしを出さないか。Claude の声が混ざる monitor の区間（確定行は is_echo で別に判定する）"""
        return self.is_suppressed(source) or self.is_echo(source, seg_start, seg_end, "")

    def on_other_line(self, line: TranscriptLine) -> None:
        """[相手] 行が書かれた。届け先ありの会議で Claude 宛ての依頼・質問なら engine に渡して応答させる
        (届け先なしでは monitor は Claude 自身の声しか来ないので数えるだけ)"""
        with self._lock:
            if not self._active:
                return
            self._note_line_locked(line)
            if self._route is None or not _is_addressed_to_claude(line.text):
                return
            engine = self._engine
            self._arm_filler_locked()
        logger.info("talk: [相手] が Claude に依頼: %r", line.text.strip())
        engine.on_self_line(line.text)

    def _note_line_locked(self, line: TranscriptLine) -> None:
        self._sound_at = time.monotonic()
        self._lines_seen += 1
        self._recent_lines.append(line)

    def on_self_line(self, line: TranscriptLine) -> None:
        with self._lock:
            if not self._active:
                return
            self._note_line_locked(line)
            engine = self._engine
            if self._stop_re is not None and self._stop_re.search(line.text):
                busy = self._player.is_busy()
                cut = self._player.interrupt() if busy else ""
                self._said += 1  # 止めたあとにつなぎを挟まない
                if busy or engine.wants_idle_interrupt:
                    engine.on_interrupt(cut)
                logger.info("talk: 制止 (busy=%s, cut=%r)", busy, cut)
            # routed（多人数会議）では Claude 宛ての発言だけ応答する。制止の言葉は常に渡す
            elif self._with_others() and not _is_addressed_to_claude(line.text):
                return
            else:
                self._arm_filler_locked()
        engine.on_self_line(line.text)

    def set_standard_voice(self, standard: bool) -> bool:
        """英文を標準的な声（発音のお手本）で読むか、会話ごとに選んだなまりの声で読むか。piper が無ければ False"""
        with self._lock:
            foreign = self._foreign if self._active else None
        if foreign is None or not hasattr(foreign, "standard"):
            return False
        foreign.standard = standard
        logger.info("talk: 英語の声を%sにします", "標準の声" if standard else "なまりのある声")
        return True

    def api_say(self, text: str, lang: Language | None = None, display: str | None = None,
                after: str | None = None) -> dict:
        """/api/say の応答。制止の直後（console engine）なら話さずに止めた文を、
        相手が話し終えるのを待つ間に発言が届いたら話さずにその発言を返す。
        after（skill が最後に読んだ行の時刻）より後の [自分]・[相手] 行があれば、読まずに返事を作ったので話さずにその行を返す"""
        with self._lock:
            if self._active:
                cut = self._engine.consume_interrupt()
                if cut is not None:
                    return {"status": "interrupted", "cut": cut}
                if after is not None and (unread := [ln for ln in self._recent_lines if ln.timestamp > after]):
                    return {"status": "held", "heard": _line_texts(unread)}
                self._said += 1
        heard = self.say(text, lang, display)
        return {"status": "ok"} if heard is None else {"status": "held", "heard": _line_texts(heard)}

    def _engine_say(self, text: str) -> None:
        with self._lock:
            if not self._active:
                return
            self._said += 1
            engine = self._engine
        heard = self.say(text)
        if heard is not None:
            engine.on_held(text, _line_texts(heard))

    def end_after_speech(self, timeout: float = 30.0) -> bool:
        """読み上げ中の文を言い終えてから talk mode を終える。待たずに返る。talk mode 外なら False

        talk の skill が自分から会話を終えるときに使う。すぐ止めると締めの言葉が途中で切れ、
        呼んだ子プロセス自身もその場で終了させられて応答を受け取れない
        """
        with self._lock:
            if not self._active:
                return False
            player = self._player
        threading.Thread(target=self._end_when_quiet, args=(player, timeout),
                         name="talk-end", daemon=True).start()
        return True

    def _end_when_quiet(self, player: Any, timeout: float) -> None:
        deadline = time.monotonic() + timeout
        while player.is_busy() and time.monotonic() < deadline:
            time.sleep(0.2)
        self.stop(player)  # 待つ間にユーザーが止めて始め直した会話は終えない

    def _engine_ended(self, reason: str) -> None:
        self._report_error(reason)
        self.stop()

    def _arm_filler_locked(self, delay: float | None = None) -> None:
        if self._filler_sec <= 0:
            return
        if self._filler_timer is not None:
            self._filler_timer.cancel()
        self._filler_timer = threading.Timer(self._filler_sec if delay is None else delay, self._filler,
                                             args=(self._said,))
        self._filler_timer.daemon = True
        self._filler_timer.start()

    def _filler(self, said: int) -> None:
        """返事待ちのあいだ、無音（誰の声も Claude の読み上げも無い時間）が talk_filler_sec 続いたらつなぎを挟む。
        行が届いた時刻から数えると、一続きの発言が複数の行に分かれたとき、言い終えた直後に挟んでしまう"""
        with self._lock:
            if (not self._active or self._said != said or self._filler_said == said
                    or time.monotonic() - self._filler_at < FILLER_COOLDOWN_SEC):
                return
            busy = bool(self.speaking()) or self._player.is_busy()
            rest = self._filler_sec if busy else self._sound_at + self._filler_sec - time.monotonic()
            if rest > 0:
                self._arm_filler_locked(rest)
                return
            lang = self._context_language_locked()
            player, phrase = self._player, filler_phrase(lang, self._filler_last)
            self._filler_said, self._filler_at, self._filler_last = said, time.monotonic(), phrase
            other = self._other_language_locked(lang)
            silent = time.monotonic() - self._sound_at
        logger.info("talk: つなぎ %r (lang=%s, 無音 %.1f秒)", phrase, lang.value, silent)
        player.speak(phrase, other)

    def _segment_language_locked(self, text: str, lang: Language | None) -> Language | None:
        """英語の会話で lang を付け忘れた文を VOICEVOX で読まない"""
        if lang is None and self._lang == Language.JA and not _JA_SCRIPT_RE.search(text):
            return self._context_language_locked()
        return lang

    def _context_language_locked(self) -> Language:
        """ユーザーがいま話している言語（聞き取りの言語）。auto やほかの参加者がいる（ブラウザの声が届かない）なら会話の言語"""
        heard = Language.coerce(self._heard_language() or "")
        return heard if isinstance(heard, Language) and not self._with_others() else self._lang

    def _other_language_locked(self, lang: Language | None) -> Language | None:
        """lang が読み上げの言語（VOICEVOX）と違えばその言語（piper かブラウザで読む）。同じなら None"""
        return lang if lang is not None and lang != self._lang else None

    # --- 出力 ---

    def say(self, text: str, lang: Language | None = None, display: str | None = None) -> list[TranscriptLine] | None:
        """[Claude] 行を書いて読み上げる。talk mode でなければ一時的な再生器を使う

        display があれば transcript の行にはそれを書く（読むのは text。答えの綴りを見せない語学の練習用）
        text の中の <en>…</en> の区間はその言語で、外は lang で読む（区間ごとに下の lang の扱いに従う）

        lang が読み上げの言語（VOICEVOX）と違えば、その文は piper、無ければダッシュボードのブラウザで読む。ほかの参加者が
        いれば（ブラウザの音は会議アプリに届かない）ブラウザの代わりに VOICEVOX で読む。talk mode の外では lang を見ない
        話し終えるのを待つ間に発言が届いたら、話題が変わったかもしれないので話さずにその発言を返す。
        届け先ありで話し出しが誰かと重なったら、譲って話さずに、その人の発言を返す（届く前なら空）。
        話したとき（話すものが無いとき、待つ間に talk mode が終わったときも）は None
        """
        try:
            said = SayText.parse(one_line(text), lang)
        except ValueError:  # /api/say は弾いている。engine の文にタグもどきがあればそのまま読む
            said = SayText(((one_line(text), lang),), one_line(text))
        if not said.plain or not said.segments:
            return None
        if self._active:
            with self._lock:
                seen, player = self._lines_seen, self._player
            heard = self._wait_for_floor(seen)
            if heard is None:
                return None
            if not heard and self._active and self._with_others() and player is not None and self._collides(player):
                return self._yield_floor(player, seen)
            if heard or (heard := self._lines_since(seen)):
                return heard
        shown = one_line(display or "") or said.plain
        # 紹介の一言とお手本の両方に同じ display を付けると、間に発言が無いまま同じ行が2つ並ぶ。2つ目は書かない
        with self._lock:
            key = (shown, self._lines_seen) if display and self._active else None
            repeated, self._last_display = key is not None and key == self._last_display, key
        if not repeated:
            self._write_line(TranscriptLine(self._clock(), Speaker.CLAUDE, shown))
        with self._lock:
            player = self._player
            parts = [(seg, self._other_language_locked(self._segment_language_locked(seg, lg)))
                     for seg, lg in said.segments]
        if player is not None:
            for seg, other in parts:
                player.speak(seg, other)
            return None
        config = self._config_loader()
        self._speak_once(self._backend_factory(config, None), config, said.plain)
        return None

    def _floor_taken(self) -> bool:
        speaking = self.speaking()
        return bool(speaking) if self.routed else "mic" in speaking

    def _wait_for_floor(self, seen: int) -> list[TranscriptLine] | None:
        """届け先ありなら誰かが、なければ自分（mic）が話し終えるまで待つ（最長 talk_floor_wait_sec）。
        seen 以降に届いた発言を返す。待つ間に talk mode が終われば None"""
        deadline = time.monotonic() + self._floor_wait_sec
        while self._active and self._floor_taken() and time.monotonic() < deadline:
            time.sleep(_FLOOR_POLL_SEC)
        return self._lines_since(seen) if self._active else None

    def _lines_since(self, seen: int) -> list[TranscriptLine]:
        with self._lock:
            n = self._lines_seen - seen
            return list(self._recent_lines)[-n:] if n else []

    def _collides(self, player: Any) -> bool:
        """一声出して少し黙り、その間に monitor に声があれば、誰かと話し出しが重なった。
        一声の後は Claude が黙っているので、monitor の声は他の人のもの（読み上げ中の monitor は Claude の声と分けられない）"""
        self._probe_last = probe_phrase(self._lang, self._probe_last)
        player.speak(self._probe_last)
        deadline = time.monotonic() + _PROBE_PLAY_LIMIT_SEC
        while player.is_busy() and time.monotonic() < deadline:
            time.sleep(_FLOOR_POLL_SEC)
        quiet_from = time.time() + self._playback.tail
        time.sleep(self._playback.tail + PROBE_WAIT_SEC)
        return self._monitor_voice_after(quiet_from) >= PROBE_VOICE_FRAMES

    def _yield_floor(self, player: Any, seen: int) -> list[TranscriptLine]:
        """「お先にどうぞ」と譲り、相手が黙ってその発言が届くまで待つ（最長 talk_floor_wait_sec + 確定待ち）"""
        phrase = yield_phrase(self._lang)
        self._write_line(TranscriptLine(self._clock(), Speaker.CLAUDE, phrase))
        player.speak(phrase)
        logger.info("talk: 話し出しが重なったので譲る")
        deadline = time.monotonic() + self._floor_wait_sec + _YIELD_LINE_WAIT_SEC
        quiet_since: float | None = None
        while self._active and time.monotonic() < deadline:
            if (self.speaking() or player.is_busy()
                    or self._monitor_voice_after(time.time() - _VOICE_RECENT_SEC) >= PROBE_VOICE_FRAMES):
                quiet_since = None
            else:
                quiet_since = quiet_since or time.monotonic()
                if self._lines_since(seen) or time.monotonic() - quiet_since >= _YIELD_LINE_WAIT_SEC:
                    break
            time.sleep(_FLOOR_POLL_SEC)
        return self._lines_since(seen)

    def set_broadcaster(self, fn: Callable[[str, str], None]) -> None:
        """SSE の送り口。ダッシュボード（FileWatcher）が立ち上がってから渡される"""
        self._speech.set_broadcaster(fn)

    def speech_ready(self, tab: SpeechTab) -> None:
        self._speech.ready(tab)

    def speech_done(self, utterance_id: str) -> bool:
        return self._speech.done(utterance_id)

    def preview(self, voice: TalkVoice, text: str) -> None:
        """その声で1回だけ読み上げる（声の設定の試聴）。transcript には書かない。届かなければ TtsError"""
        config = self._config_loader()
        backend = self._backend_factory(config, voice)
        backend.check()
        self._speak_once(backend, config, text)

    def voices(self) -> list[dict]:
        """TTS の話者一覧。届かなければ TtsError"""
        return self._backend_factory(self._config_loader(), None).voices()

    def _speak_once(self, backend: TtsBackend, config: dict, text: str) -> None:
        player = self._player_factory(backend, config, self._report_error)
        # 使い捨てプレーヤーでも gate に記録する。「daemon が出す音はすべて読み上げ区間に載る」を
        # 1か所で保つ。声の試聴（/api/talk-preview）は課題のアーム中にも鳴らせるので、
        # 記録しないとその音声が学習者の発話として解析される
        player.set_on_span(self._playback_span)
        player.speak(text)
        threading.Thread(target=player.close, kwargs={"discard_pending": False},
                         name="talk-say", daemon=True).start()

    def _report_error(self, message: str) -> None:
        self._error = message

    def snapshot(self) -> dict:
        route = self._route
        return {"active": self._active, "engine": self._engine_name, "topic": self._topic,
                "persona": self._persona.name if self._persona else "",
                "persona_instructions": self._persona.instructions if self._persona else "",
                "glossary": self.uses_glossary, "early_reply": self._early_reply, "skill": self._skill,
                "language": self._language, "workdir": self._workdir,
                "credit": self._credit, "error": self._error,
                "route": route.status() if route is not None else {"app": "", "connected": False}}
