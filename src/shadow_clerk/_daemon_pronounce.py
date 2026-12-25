"""Shadow-clerk daemon: 発音フィードバックの突き合わせ（音韻クラス・アライメント・語への帰属）

daemon が持つのは音韻クラスまで。どの差分が意味を持つかの判断と学習者への言い方は
スキル（Claude）の側に置く（設計書 §2）。
"""
from __future__ import annotations

import bisect
import dataclasses
import datetime
import logging
import queue
import threading
import time
import uuid
from functools import lru_cache
from typing import Any, Callable, Sequence

from shadow_clerk._daemon_config import load_config
from shadow_clerk._daemon_constants import SAMPLE_RATE
from shadow_clerk import _daemon_pronounce_kana as kana
from shadow_clerk._daemon_kana_hint import MODEL as KANA_MODEL
from shadow_clerk._daemon_pronounce_ipa import (
    G2PError, PhonemeRecogniser, SharedRecogniser, expected_ipa, has_espeak, has_torch, normalise,
    split_words, word_key,
)
from shadow_clerk.domain import (
    Attempt, EnglishAccent, FocusPhoneme, Language, OpKind, PhonemeOp, PronounceState, PronunciationTask,
    WordComparison,
)

logger = logging.getLogger("shadow-clerk")

# 正規化後のアルファベットに対する母音クラス。æ ɑ ɒ ɔ ɪ ə ɐ ʌ ᵻ ɨ ɜ ɚ は
# 正規化で A O @ R になるのでここには現れない（設計書 §4.1）
VOWELS: frozenset[str] = frozenset({
    "@", "R", "O", "A",                                   # 正規化のクラス記号
    "i", "e", "ɛ", "a", "u", "ʊ", "ʉ", "y", "ø", "œ", "ɤ", "ɯ", "ɘ", "ɞ", "ɵ",
    "aɪ", "aʊ", "ɔɪ", "eɪ", "oʊ", "əʊ", "ɪə", "ɛə", "ʊə",  # 二重母音
})
# スパイクでモデルが実際に出した子音。母音表と合わせて「既知の記号」を成す。
# どちらにも無い記号が来たら、表を広げる必要があるという合図なので WARNING を出す
CONSONANTS: frozenset[str] = frozenset({
    "b", "d", "dʒ", "f", "h", "j", "k", "l", "m", "n", "ŋ", "p", "r", "ɹ",
    "s", "ʃ", "t", "tʃ", "θ", "ð", "v", "w", "z", "ʒ", "ɡ",
})
# 結合記号。表に無い記号を基底文字で引き直すときに外す
_COMBINING = "̩̥̪̝̞̠̃̈"


@lru_cache(maxsize=None)
def is_vowel(symbol: str) -> bool:
    """母音クラスか。母音表にも子音表にも無い記号は、子音として扱って WARNING を1行出す"""
    if symbol in VOWELS:
        return True
    if symbol in CONSONANTS:
        return False
    base = symbol.strip(_COMBINING)
    if base in VOWELS:
        return True
    if base in CONSONANTS:
        return False
    logger.warning("pronounce: 音素クラス表に無い記号 %r を子音として扱います", symbol)
    return False


# 置換のコスト。None はその置換を演算として持たない（不許可）
SubCost = Callable[[str, str], "int | None"]


def _sub_cost(expected: str, actual: str) -> int | None:
    """置換のコスト。クラスをまたぐ置換は演算として持たない（None = 不許可）"""
    if expected == actual:
        return 0
    return 1 if is_vowel(expected) == is_vowel(actual) else None


def align(expected: Sequence[str], actual: Sequence[str],
          sub_cost: SubCost = _sub_cost) -> tuple[tuple[OpKind, str, str], ...]:
    """音韻クラスで重み付けした編集経路。同コストなら same < sub < del < ins の辞書順最小。
    置換コストが 0 の組は same（日本語の無声化のように、記号が違っても同じ音とみなす組がある）。

    末尾からのバックトレースでは「先頭から辞書順最小」にならないので、
    先に接尾コスト表を作り、先頭から貪欲に選ぶ（設計書 §4.1）
    """
    n, m = len(expected), len(actual)
    inf = float("inf")
    # rest[i][j] = expected[i:] と actual[j:] を揃える最小コスト
    rest: list[list[float]] = [[inf] * (m + 1) for _ in range(n + 1)]
    rest[n][m] = 0.0
    for i in range(n, -1, -1):
        for j in range(m, -1, -1):
            if i == n and j == m:
                continue
            best = inf
            if i < n and j < m and (cost := sub_cost(expected[i], actual[j])) is not None:
                best = min(best, cost + rest[i + 1][j + 1])
            if i < n:
                best = min(best, 1 + rest[i + 1][j])
            if j < m:
                best = min(best, 1 + rest[i][j + 1])
            rest[i][j] = best

    ops: list[tuple[OpKind, str, str]] = []
    i = j = 0
    while i < n or j < m:
        cost = sub_cost(expected[i], actual[j]) if i < n and j < m else None
        if cost == 0 and rest[i + 1][j + 1] == rest[i][j]:
            ops.append((OpKind.SAME, expected[i], actual[j]))
            i, j = i + 1, j + 1
            continue
        if cost is not None and cost + rest[i + 1][j + 1] == rest[i][j]:
            ops.append((OpKind.SUB, expected[i], actual[j]))
            i, j = i + 1, j + 1
            continue
        if i < n and 1 + rest[i + 1][j] == rest[i][j]:
            ops.append((OpKind.DEL, expected[i], ""))
            i += 1
            continue
        ops.append((OpKind.INS, "", actual[j]))
        j += 1
    return tuple(ops)


def compare(words: Sequence[str], per_word: Sequence[Sequence[str]], actual: Sequence[str],
            focus: Sequence[FocusPhoneme], sub_cost: SubCost = _sub_cost,
            linked: Sequence[str] | None = None) -> tuple[WordComparison, ...]:
    """語ごとの期待列と発話全体の実測列を突き合わせ、語ごとの対応に切り分ける。

    アライメントは連結した期待列に対して1回だけ掛け、期待側の index で語に帰属させる。
    ins は直前に消費した期待音素の語に付く。同名の語が複数あっても境界の位置で引くので混ざらない

    linked は、続けて言ったときの期待列（かなの長音。per_word を連結したものと同じ長さ）。これと突き合わせ、元の表記で返す
    """
    expected = [p for seq in per_word for p in seq]
    # bounds[i] = i 語目の期待列が始まる位置。語の長さが 0 でも破綻しないよう右端で引く
    bounds: list[int] = []
    total = 0
    for seq in per_word:
        bounds.append(total)
        total += len(seq)
    focused = _focus_positions(words, per_word, focus)

    def word_at(position: int) -> int:
        # words が空でないことは呼び手の保証（arm() が語の無い課題文を弾く）。
        # 空のまま来ると、戻り値をどう作っても下の ops_of[index] が IndexError になる
        return max(0, min(bisect.bisect_right(bounds, min(position, total - 1 if total else 0)) - 1,
                          len(words) - 1))

    ops_of: list[list[PhonemeOp]] = [[] for _ in words]
    actual_of: list[list[str]] = [[] for _ in words]
    consumed = 0
    for kind, exp_sym, act_sym in align(linked or expected, actual, sub_cost):
        index = word_at(consumed - 1 if kind is OpKind.INS else consumed)
        if kind is not OpKind.INS and exp_sym != expected[consumed]:
            exp_sym, act_sym = expected[consumed], expected[consumed] if kind is OpKind.SAME else act_sym
        ops_of[index].append(
            PhonemeOp(kind, exp_sym, act_sym, kind is not OpKind.INS and consumed in focused))
        if act_sym:
            actual_of[index].append(act_sym)
        if kind is not OpKind.INS:
            consumed += 1
    return tuple(WordComparison(words[i], tuple(per_word[i]), tuple(actual_of[i]), tuple(ops_of[i]))
                 for i in range(len(words)))


def _focus_positions(words: Sequence[str], per_word: Sequence[Sequence[str]],
                     focus: Sequence[FocusPhoneme]) -> set[int]:
    """focus が指す音素が、連結した期待列の何番目かを集める。見つからないものは黙って捨てる
    （POST の時点で検証済み。ここは防御的な処理）"""
    keys = [word_key(w) for w in words]
    starts: list[int] = []
    total = 0
    for seq in per_word:
        starts.append(total)
        total += len(seq)
    out: set[int] = set()
    for item in focus:
        hits = [i for i, key in enumerate(keys) if key == word_key(item.word)]
        if item.index >= len(hits):
            continue
        at = hits[item.index]
        inside = [i for i, sym in enumerate(per_word[at]) if sym == item.phoneme]
        if item.phoneme_index < len(inside):
            out.add(starts[at] + inside[item.phoneme_index])
    return out


_ARM_TTL_SEC = 300.0
_MAX_ATTEMPTS = 3
_QUEUE_SIZE = 4
_TIME_FORMAT = "%Y-%m-%d %H:%M:%S"
# pronounce_idle_unload_sec が 0（解放しない）のときの、キュー待ちの刻み
_IDLE_POLL_SEC = 60.0
# ワーカーが例外から復帰するときの小休止。ホットループを避ける
_WORKER_ERROR_PAUSE_SEC = 1.0
# ワーカーに渡すセグメントの上限（秒）。課題の発話は短いので、MAX_SEGMENT_DURATION (30秒)
# いっぱいまで伸びた区間は試行ではない。解析が失敗する一番ありそうな入力でもある
_MAX_SEGMENT_SEC = 15.0
# actual_ipa() の連続失敗をいくつ見たら unavailable にするか。
# 1本の変なセグメントで機能を止めず、恒久的な故障は見えるようにする
_MAX_ANALYSE_FAILURES = 3


def accent_setting(config: dict) -> tuple[EnglishAccent, bool]:
    """練習する英語と、その英語で判定するか。英音の判定はゲート（PER 15%）を通っていないので、
    pronounce_british で有効にしたときだけ試験的に判定する（improvement/pronunciation-feedback.md）"""
    accent = EnglishAccent.from_config(config)
    return accent, accent is EnglishAccent.AMERICAN or bool(config.get("pronounce_british"))


class ArmError(Exception):
    """課題を受け付けられない。expected を添えると、正しい記号で再 POST させられる"""

    def __init__(self, message: str, expected: list[dict] | None = None) -> None:
        super().__init__(message)
        self.message = message
        self.expected = expected


class PronounceDriver:
    """課題のアーム、解析ワーカー、結果の保持。

    daemon は判定しない。期待IPAと実測IPAの語ごとの対応を返して終わり（設計書 §2）
    """

    def __init__(self, recogniser_factory: Callable[[Language], Any] | None = None,
                 clock: Callable[[], float] = time.time,
                 accent_loader: Callable[[], tuple[EnglishAccent, bool]] | None = None) -> None:
        self._clock = clock
        # アームのたびに設定を読む（キャッシュしない）。アーム済みの課題は、そのときの英語で判定し続ける
        self._accent_loader = accent_loader or (lambda: accent_setting(load_config()))
        self._accent = EnglishAccent.AMERICAN
        self._factory = recogniser_factory or self._default_recogniser
        self._recogniser: Any = None
        self._recogniser_lang: Language | None = None   # 載せるモデルは1つ。言語が変われば差し替える
        self._lock = threading.Lock()
        self._queue: queue.Queue[tuple[str, Any, str, str] | None] = queue.Queue(maxsize=_QUEUE_SIZE)
        self._pending = 0
        self._arm_id = ""
        self._task: PronunciationTask | None = None
        self._words: tuple[str, ...] = ()
        self._per_word: tuple[tuple[str, ...], ...] = ()
        self._expires = 0.0
        self._attempts: list[Attempt] = []
        self._seq = 0           # 積んだ attempt の通し番号。/api/watch が新しいものだけ流すのに使う
        self._loading = False
        self._load_error = ""
        self._fail_streak = 0   # actual_ipa() の連続失敗数
        self._worker = threading.Thread(target=self._run, name="pronounce", daemon=True)
        self._worker.start()

    # --- 設定と依存 -----------------------------------------------------

    @staticmethod
    def _default_recogniser(language: Language) -> Any:
        """日本語はかな認識モデル、ほかは設定の音素認識モデル"""
        config = load_config()
        device, threads = str(config.get("pronounce_device") or "cpu"), int(config.get("pronounce_threads") or 0)
        if language is Language.JA:   # kana_hint と同じモデル。同じ device なら1つを共有する
            return SharedRecogniser(KANA_MODEL, device, threads, "pronounce")
        return PhonemeRecogniser(str(config.get("pronounce_model") or ""), device, threads)

    @staticmethod
    def _enabled() -> bool:
        return bool(load_config().get("pronounce_enabled"))

    def _expected_of(self, word: str, language: Language, accent: EnglishAccent) -> tuple[str, ...]:
        """1語の正規化後の期待IPA。テストで差し替えられるようメソッドにしてある"""
        return expected_ipa(word, language, accent)

    def _expected_words(self, text: str, language: Language, accent: EnglishAccent
                        ) -> tuple[tuple[str, ...], tuple[tuple[str, ...], ...]]:
        """課題文の語と語ごとの期待列。日本語は空白で割れないので、分かち書きと読みを sudachi に任せる"""
        if language is Language.JA:
            return kana.expected_words(text)
        words = split_words(text)
        return words, tuple(self._expected_of(w, language, accent) for w in words)

    @staticmethod
    def _actual_of(recogniser: Any, pcm: Any, language: Language) -> tuple[str, ...]:
        return kana.actual_morae(recogniser.decode(pcm)) if language is Language.JA else recogniser.actual_ipa(pcm)

    def _unavailable(self) -> str | None:
        """使えない理由。使えるなら None。言語ごとの読みの依存は、アームのときに G2PError で弾く"""
        if not has_torch() or not (has_espeak() or kana.has_sudachi()):
            return "not_installed"
        return None if self._enabled() else "disabled"

    # --- アーム ---------------------------------------------------------

    def arm(self, task: PronunciationTask) -> dict:
        """課題を受け付ける。拒否は ArmError（呼び手が status: error にする）"""
        if (reason := self._unavailable()) is not None:
            raise ArmError(reason)
        accent = EnglishAccent.AMERICAN
        if task.language is not Language.JA:
            accent, judged = self._accent_loader()
            if not judged:
                raise ArmError("accent_unsupported")
        if task.free:
            return self._commit(task, (), (), [], accent)
        if any(ch.isdigit() for ch in task.text):
            raise ArmError("text must not contain digits; spell numbers out")
        try:
            words, per_word = self._expected_words(task.text, task.language, accent)
        except G2PError as e:
            raise ArmError(str(e)) from e
        if not words:
            raise ArmError("text has no words")
        if task.language is not Language.JA:
            task = self._normalise_focus(task)
        self._check_focus(task, words, per_word)
        return self._commit(task, words, per_word,
                            [{"word": w, "ipa": list(ipa)} for w, ipa in zip(words, per_word)], accent)

    def _commit(self, task: PronunciationTask, words: tuple[str, ...],
                per_word: tuple[tuple[str, ...], ...], expected: list[dict], accent: EnglishAccent) -> dict:
        with self._lock:
            self._arm_id = uuid.uuid4().hex
            self._task, self._words, self._per_word, self._accent = task, words, per_word, accent
            self._expires = self._clock() + _ARM_TTL_SEC
            self._attempts = []
            self._fail_streak = 0     # 課題が変われば、前の課題で数えた連続失敗は切れたとみなす
            arm_id, expires = self._arm_id, self._expires
        self._start_loading(task.language)
        logger.info("pronounce: アームしました (%s)", "自由発話" if task.free else f"{len(words)} 語")
        with self._lock:
            state = self._state_locked(None)
        out = {"status": "ok", "id": arm_id, "state": state.value,
               "expires_at": _format_time(expires), "expected": expected}
        if task.language is not Language.JA:
            out["accent"] = accent.value
        return out

    def _start_loading(self, language: Language) -> None:
        """最初の POST でモデルの取得を始める。初回は 1.2GB のダウンロードがある（設計書 §9）。
        読み込みが終わるまで state は loading。API スレッドは塞がない"""
        with self._lock:
            if self._loading:
                return
            self._load_error = ""       # 次の POST で再試行できるようにする
            if (self._recogniser is not None and self._recogniser_lang is language
                    and self._recogniser.loaded):
                return
            self._fail_streak = 0
            self._loading = True
        threading.Thread(target=self._load, args=(language,), name="pronounce-load", daemon=True).start()

    def _load(self, language: Language) -> None:
        error = ""
        try:
            self._get_recogniser(language).load()
        except Exception as e:
            logger.warning("pronounce: モデルを読み込めませんでした: %s", e)
            error = str(e) or type(e).__name__
        with self._lock:
            self._load_error = error     # loading を下ろすのと同時に見せる（armed に見える瞬間を作らない）
            self._loading = False

    def _fail(self, error: Exception) -> None:
        """使えないことを state に出す。
        消えるのは、解析が1回でも成功したときと、モデルを読み直す _start_loading() のとき"""
        with self._lock:
            self._load_error = str(error) or type(error).__name__

    def _get_recogniser(self, language: Language) -> Any:
        """認識器を1個だけ作る。lock の外で作ると、並行して 1.2GB を取得しに行く窓ができる。
        言語が変われば作り直し、前のモデルは解放する（1.2GB を2つ抱えない）"""
        with self._lock:
            old = None
            if self._recogniser is None or self._recogniser_lang is not language:
                old, self._recogniser = self._recogniser, self._factory(language)
                self._recogniser_lang = language
            recogniser = self._recogniser
        if old is not None and old is not recogniser and old.loaded:
            old.unload()
        return recogniser

    @staticmethod
    def _normalise_focus(task: PronunciationTask) -> PronunciationTask:
        """focus の記号を期待列と同じ正規化にかける。辞書どおりの `iː` `ɪ` が、期待列の `i` `@` に当たる"""
        focus = []
        for item in task.focus:
            sym = normalise((item.phoneme,))
            focus.append(dataclasses.replace(item, phoneme=sym[0]) if len(sym) == 1 else item)
        return dataclasses.replace(task, focus=tuple(focus))

    @staticmethod
    def _check_focus(task: PronunciationTask, words: tuple[str, ...],
                     per_word: tuple[tuple[str, ...], ...]) -> None:
        keys = [word_key(w) for w in words]
        for item in task.focus:
            hits = [i for i, key in enumerate(keys) if key == word_key(item.word)]
            if item.index >= len(hits):
                raise ArmError(f"focus word {item.word!r} is not in the text")
            ipa = per_word[hits[item.index]]
            if ipa.count(item.phoneme) <= item.phoneme_index:
                # 正しい記号で再 POST させるために、その語の期待IPAを添える
                raise ArmError(
                    f"focus phoneme {item.phoneme!r} is not in the expected IPA of {item.word!r}",
                    [{"word": words[hits[item.index]], "ipa": list(ipa)}])

    def clear(self) -> None:
        with self._lock:
            self._arm_id, self._task, self._words, self._per_word = "", None, (), ()
            self._expires, self._attempts = 0.0, []

    # --- 状態 -----------------------------------------------------------

    def snapshot(self) -> dict:
        unavailable = self._unavailable()    # 設定と find_spec を読むので lock の外で1回だけ評価する
        configured = self._accent_loader()[0]
        with self._lock:
            expired = self._task is not None and self._clock() >= self._expires
            if expired:
                self._arm_id, self._task, self._words, self._per_word = "", None, (), ()
                self._expires, self._attempts = 0.0, []
            state = self._state_locked(unavailable)
            out = {"state": state.value, "pending": self._pending,
                   "expires_at": _format_time(self._expires) if self._task else "",
                   "task": None if self._task is None else dict(self._task.to_json(), id=self._arm_id),
                   "attempts": [a.to_json() for a in self._attempts]}
            # Advice の発音記号をこの英語で書くために載せる。アーム済みならその課題の英語、日本語の課題には載せない
            if self._task is None or self._task.language is not Language.JA:
                out["accent"] = (self._accent if self._task else configured).value
            if state is PronounceState.UNAVAILABLE:
                # not_installed なら導入コマンドを、disabled なら設定を案内できるようにする
                out["reason"] = unavailable or "load_failed"
            return out

    def _state_locked(self, unavailable: str | None) -> PronounceState:
        if unavailable is not None or self._load_error:
            return PronounceState.UNAVAILABLE
        if self._loading:
            return PronounceState.LOADING
        return PronounceState.ARMED if self._task is not None else PronounceState.IDLE

    def unavailable_reason(self) -> str | None:
        return self._unavailable()

    def has_pending(self) -> bool:
        with self._lock:
            return self._pending > 0

    def attempts_after(self, seq: int) -> tuple[int, list[Attempt]]:
        """seq より後に積まれた attempt（古い順）と、いまの通し番号。/api/watch が流す"""
        with self._lock:
            n = max(0, min(self._seq - seq, len(self._attempts)))
            return self._seq, list(reversed(self._attempts[:n]))

    # --- 解析 -----------------------------------------------------------

    def offer(self, pcm: Any, segment_at: str, asr_text: str, trimmed: bool = False) -> None:
        """armed ならワーカーに渡す。文字起こしのクリティカルパスに載るのはここだけ。
        trimmed は読み上げと重なる部分を切り落としたセグメント（attempt に載せて skill に知らせる）"""
        if len(pcm) > _MAX_SEGMENT_SEC * SAMPLE_RATE:
            # gate によるドロップと区別が付くよう info で出す。騒音で VAD が開きっぱなしだと
            # 全セグメントがここで落ち、スキルからは「attempt が来ない」としか見えない
            logger.info("pronounce: 長すぎるセグメント (%.1f秒) は試行ではないので捨てました",
                        len(pcm) / SAMPLE_RATE)
            return
        with self._lock:
            if self._task is None or self._clock() >= self._expires:
                return
            if self._task.free:     # 会話は続く限り解かない。最後の発話から TTL で切れる
                self._expires = self._clock() + _ARM_TTL_SEC
            arm_id = self._arm_id
            self._pending += 1
        try:
            self._queue.put_nowait((arm_id, pcm, segment_at, asr_text, trimmed))
        except queue.Full:
            # 詰まったら捨てる。文字起こしを止めてはいけない
            with self._lock:
                self._pending -= 1
            logger.warning("pronounce: 解析が追いつかないのでセグメントを捨てました")

    def _run(self) -> None:
        """解析ワーカー。ここで例外を外に出すとスレッドが死に、pending が二度と減らなくなる。
        キュー待ちもアイドル解放も try の内側に置く"""
        while True:
            try:
                try:
                    item = self._queue.get(timeout=self._idle_unload_sec())
                except queue.Empty:
                    self._unload_if_idle()   # 一定時間使われなければモデルを解放する（設計書 §9）
                    continue
                if item is None:
                    return
                arm_id, pcm, segment_at, asr_text, trimmed = item
                try:
                    self._analyse(arm_id, pcm, segment_at, asr_text, trimmed)
                except Exception as e:   # どの失敗も文字起こしに波及させない（設計書 §10）
                    logger.warning("pronounce: 解析に失敗しました: %s", e)
                finally:
                    with self._lock:
                        self._pending -= 1
            except Exception as e:       # 設定の読み取りやモデル解放での失敗。スレッドは生かす
                logger.warning("pronounce: ワーカーが例外から復帰します: %s", e)
                time.sleep(_WORKER_ERROR_PAUSE_SEC)

    @staticmethod
    def _configured_idle_unload_sec() -> float:
        """設定値そのもの。0 以下なら「解放しない」の意味"""
        try:
            return float(load_config().get("pronounce_idle_unload_sec") or 0)
        except (TypeError, ValueError):
            return 0.0

    def _idle_unload_sec(self) -> float:
        """キュー待ちのタイムアウト。解放しない設定でも、定期的に目を覚ます"""
        value = self._configured_idle_unload_sec()
        return value if value > 0 else _IDLE_POLL_SEC

    def _unload_if_idle(self) -> None:
        """アイドルでモデルを解放する。import torch 自体のメモリは残る（設計書 §9）"""
        if self._configured_idle_unload_sec() <= 0:
            return
        with self._lock:
            if self._pending or self._loading:
                return
        if self._recogniser is not None and self._recogniser.loaded:
            self._recogniser.unload()

    def _analyse(self, arm_id: str, pcm: Any, segment_at: str, asr_text: str, trimmed: bool = False) -> None:
        with self._lock:
            if arm_id != self._arm_id:
                return                    # 差し替えられた古い解析
            words, per_word = self._words, self._per_word
            focus = self._task.focus if self._task else ()
            language = self._task.language if self._task else Language.EN
            free = bool(self._task and self._task.free)
            accent = self._accent
        if free:
            if (expected := self._free_expected(asr_text, language, accent)) is None:
                return
            words, per_word = expected
        started = time.monotonic()
        recogniser = self._get_recogniser(language)
        try:
            recogniser.load()             # 読み込み済みなら即 return する
        except Exception as e:
            # アイドル解放のあとの読み直しはここを通る。ローダースレッドと同じく unavailable に
            # しないと、state は armed のまま attempt だけが出ず、skill が「もう一度言って」を
            # 繰り返す（設計書 §10）
            self._fail(e)
            raise
        try:
            actual = self._actual_of(recogniser, pcm, language)
        except Exception as e:
            with self._lock:
                self._fail_streak += 1
                streak = self._fail_streak
            if streak >= _MAX_ANALYSE_FAILURES:
                self._fail(e)
            raise
        with self._lock:
            # 解析が通ったのだから使える。_load_error を残すと、モデルが載ったままなので
            # _start_loading() は早期 return し、state は unavailable に貼り付いたままになる
            self._fail_streak, self._load_error = 0, ""
        compared = (compare(words, per_word, actual, focus, kana.sub_cost, kana.linked_morae(per_word))
                    if language is Language.JA else compare(words, per_word, actual, focus))
        attempt = Attempt(_format_time(self._clock()), segment_at, asr_text, compared, trimmed)
        logger.info("pronounce: 解析 %.2f秒 (音声 %.1f秒)", time.monotonic() - started, len(pcm) / SAMPLE_RATE)
        with self._lock:
            if arm_id != self._arm_id:
                return
            # 積んでから pending を減らす。逆だと pending==0 で attempt が見えない瞬間ができる
            self._attempts.insert(0, attempt)
            del self._attempts[_MAX_ATTEMPTS:]
            self._seq += 1


    def _free_expected(self, asr_text: str, language: Language, accent: EnglishAccent
                       ) -> tuple[tuple[str, ...], tuple[tuple[str, ...], ...]] | None:
        """自由発話の期待列。文字起こしをそのまま期待文にする。
        数字（読みが決まらない）を含む・G2P が通らない発話は解析しない"""
        if any(ch.isdigit() for ch in asr_text):
            return None
        try:
            words, per_word = self._expected_words(asr_text, language, accent)
        except G2PError as e:
            logger.debug("pronounce: 自由発話を音素化できないので飛ばします: %s", e)
            return None
        return (words, per_word) if words else None


def _format_time(epoch: float) -> str:
    return datetime.datetime.fromtimestamp(epoch).strftime(_TIME_FORMAT)
