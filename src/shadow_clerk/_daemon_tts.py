"""Shadow-clerk daemon: TTS の共通インターフェースと再生パイプライン"""
from __future__ import annotations

import logging
import queue
import re
import threading
import time
from collections.abc import Iterator as _IterABC
from typing import Any, Callable, Protocol

import numpy as np

from shadow_clerk.domain import Language, TalkVoice, estimate_speech_sec
from shadow_clerk.i18n import t

logger = logging.getLogger("shadow-clerk")

# (pcm, sample_rate, should_stop)。should_stop が真になったら再生を途中でやめる
PlayFn = Callable[[np.ndarray, int, Callable[[], bool]], None]
# (chunk_iter, sample_rate, should_stop)。PCM チャンクを順次書き込む
StreamPlayFn = Callable[[_IterABC[np.ndarray], int, Callable[[], bool]], None]

# 句点・感嘆符・疑問符の直後と改行で切る。1文目の再生を早く始めるため
_SENTENCE_BREAK = re.compile(r"(?<=[。！？!?])|\n")
# 句点のない長い文は読点でも切る。文の切れ目が「ちょっと待って」で止められる単位になる
_MAX_CHUNK_CHARS = 60
_COMMA_BREAK = re.compile(r"(?<=[、，,])")
# 再生をこの長さずつ書き、合間に should_stop を見る
_PLAY_BLOCK_SEC = 0.1


class TtsError(Exception):
    """TTS エンジンに届かない・合成に失敗した"""


class TtsBackend(Protocol):
    LANGUAGES: tuple[Language, ...]
    DEFAULT_LANGUAGE: Language

    def check(self) -> None: ...
    def synthesize(self, text: str) -> tuple[np.ndarray, int]: ...
    def credit(self) -> str: ...
    def voices(self) -> list[dict[str, Any]]: ...


class RemoteSpeaker(Protocol):
    """このプロセスの外（ダッシュボードのブラウザ）で文を読む先。speak は読み終える・止める・諦めるまで返らない"""

    def can_speak(self, lang: Language) -> bool: ...
    def speak(self, text: str, lang: Language, should_stop: Callable[[], bool]) -> bool: ...


def _split_long(sentence: str) -> list[str]:
    if len(sentence) <= _MAX_CHUNK_CHARS:
        return [sentence]
    chunks = [""]
    for part in _COMMA_BREAK.split(sentence):
        if chunks[-1] and len(chunks[-1]) + len(part) > _MAX_CHUNK_CHARS:
            chunks.append("")
        chunks[-1] += part
    return [c for c in chunks if c]


def split_sentences(text: str) -> list[str]:
    return [c for raw in _SENTENCE_BREAK.split(text) if (s := raw.strip()) for c in _split_long(s)]


def resample(pcm: np.ndarray, src: int, dst: int) -> np.ndarray:
    """線形補間でリサンプルする。音声合成の出力を読み上げるだけなので品質はこれで足りる"""
    if src == dst:
        return pcm
    n = int(len(pcm) * dst / src)
    return np.interp(np.linspace(0, len(pcm) - 1, n), np.arange(len(pcm)), pcm).astype(np.float32)


def _resolve_output(name: str) -> int | None:
    import sounddevice as sd
    for i, dev in enumerate(sd.query_devices()):
        if dev["name"] == name and dev["max_output_channels"] > 0:
            return i
    logger.warning("talk: 出力デバイス %r が見つからないためデフォルト出力に出します", name)
    return None


def _play_one(pcm: np.ndarray, sr: int, device: int | None, should_stop: Callable[[], bool]) -> None:
    import sounddevice as sd
    try:
        sd.check_output_settings(device=device, samplerate=sr, channels=1, dtype="float32")
    except Exception:
        target = int(sd.query_devices(device, kind="output")["default_samplerate"])
        pcm, sr = resample(pcm, sr, target), target
    block = max(1, int(sr * _PLAY_BLOCK_SEC))
    with sd.OutputStream(samplerate=sr, channels=1, dtype="float32", device=device) as stream:
        for i in range(0, len(pcm), block):
            if should_stop():
                stream.abort()  # 書き込み済みのバッファも鳴らさない
                return
            stream.write(pcm[i:i + block].reshape(-1, 1))


def _output_targets(device_names: list[str], with_default: bool) -> list[int | None]:
    """名前を PortAudio の番号に引く。空か with_default ならデフォルト出力（None）も足す。ただし名前で指定済みなら二重に鳴らさない"""
    import sounddevice as sd
    targets: list[int | None] = [_resolve_output(n) for n in device_names]
    if not targets:
        return [None]
    if with_default and None not in targets and sd.query_devices(kind="output")["name"] not in device_names:
        targets.append(None)
    return targets


def play_on_devices(device_names: list[str], with_default: bool = False) -> PlayFn:
    """名前で指定した出力デバイスすべてに同時に再生する関数を返す。空ならデフォルト出力。

    再生スレッドの例外は呼び出し側に投げ直す（スレッド内で消えると、無音なのにエラーが出ない）。
    """
    from shadow_clerk._daemon_audio import PORTAUDIO_LOCK

    def play(pcm: np.ndarray, sr: int, should_stop: Callable[[], bool]) -> None:
        errors: list[Exception] = []

        def run(device: int | None) -> None:
            try:
                _play_one(pcm, sr, device, should_stop)
            except Exception as e:
                errors.append(e)

        with PORTAUDIO_LOCK:
            targets = _output_targets(device_names, with_default)
            threads = [threading.Thread(target=run, args=(d,), daemon=True) for d in targets]
            for th in threads:
                th.start()
            for th in threads:
                th.join()
        if errors:
            raise errors[0]
    return play


def play_stream_on_devices(device_names: list[str]) -> StreamPlayFn:
    """streaming_synthesis の PCM チャンクを各デバイスに順次書き込む関数を返す"""
    from shadow_clerk._daemon_audio import PORTAUDIO_LOCK

    def play(chunks: _IterABC[np.ndarray], sr: int, should_stop: Callable[[], bool]) -> None:
        import sounddevice as sd

        with PORTAUDIO_LOCK:
            targets = _output_targets(device_names, False)
            target_srs: list[int] = []
            for d in targets:
                try:
                    sd.check_output_settings(device=d, samplerate=sr, channels=1, dtype="float32")
                    target_srs.append(sr)
                except Exception:
                    target_srs.append(int(sd.query_devices(d, kind="output")["default_samplerate"]))

            if any(t != sr for t in target_srs):
                # リサンプルが必要: 全チャンクを集めてデバイスごとにスレッド再生
                chunk_list = list(chunks)
                if not chunk_list:
                    return
                all_pcm = np.concatenate(chunk_list)
                errors: list[Exception] = []

                def run(device: int | None, target_sr: int) -> None:
                    try:
                        p = resample(all_pcm, sr, target_sr) if target_sr != sr else all_pcm
                        _play_one(p, target_sr, device, should_stop)
                    except Exception as e:
                        errors.append(e)

                threads = [threading.Thread(target=run, args=(d, t), daemon=True)
                           for d, t in zip(targets, target_srs)]
                for th in threads:
                    th.start()
                for th in threads:
                    th.join()
                if errors:
                    raise errors[0]
                return

            streams: list[Any] = []
            try:
                for d in targets:  # 途中で開けなければ、開いた分を finally で閉じる
                    streams.append(sd.OutputStream(samplerate=sr, channels=1, dtype="float32", device=d))
                for s in streams:
                    s.start()
                for chunk in chunks:
                    if should_stop():
                        for s in streams:
                            s.abort()
                        return
                    shaped = chunk.reshape(-1, 1)
                    for s in streams:
                        s.write(shaped)
            finally:
                for s in streams:
                    try:
                        s.stop()
                        s.close()
                    except Exception:
                        pass

    return play


def _drain(q: queue.Queue) -> int:
    """取り出した文の数を返す（終端の None は数えない）"""
    n = 0
    while True:
        try:
            n += q.get_nowait() is not None
        except queue.Empty:
            return n


class TtsPlayer:
    """文を受け取り、合成スレッドと再生スレッドで回す。1文目の再生中に2文目を合成する。

    文には世代番号を付ける。interrupt() で世代を進めると、古い世代の文は合成も再生もされず、
    再生中の文も should_stop で途中で止まる。

    lang 付きの文は、backend の言語でなく set_foreign で渡した backend（piper）の言語ならそれで合成して鳴らす。
    それ以外は set_remote で渡した先（ブラウザ）が読めればそちらで読む。読めなければ、backend の言語なら
    合成して鳴らし、そうでなければ鳴らさない。
    どちらの文も同じ再生キューを通るので、送った順に鳴る。
    """

    def __init__(self, backend: TtsBackend, play: PlayFn, on_error: Callable[[str], None],
                 stream_play: StreamPlayFn | None = None) -> None:
        self._backend = backend
        self._play = play
        self._stream_play = stream_play
        self._on_error = on_error
        self._on_played: Callable[[str, float, float], None] | None = None
        self._on_span: Callable[[float, float | None], None] | None = None
        self._remote: RemoteSpeaker | None = None
        self._remote_usable: Callable[[], bool] = lambda: True
        self._foreign: TtsBackend | None = None
        self._texts: queue.Queue[tuple[int, str, Language | None] | None] = queue.Queue()
        # pcm が None の文は合成していない（ブラウザで読む候補）。Iterator はストリーミング合成のチャンク列
        self._audio: queue.Queue[tuple[int, str, np.ndarray | _IterABC[np.ndarray] | None, int, Language | None] | None] = queue.Queue(maxsize=2)
        self._abort = threading.Event()
        self._gen = 0
        self._speaking = ""
        self._pending = 0  # 合成待ち・再生待ち・再生中の文の数
        self._pending_lock = threading.Lock()
        self._threads = [threading.Thread(target=self._synth_loop, name="tts-synth", daemon=True),
                         threading.Thread(target=self._play_loop, name="tts-play", daemon=True)]
        for th in self._threads:
            th.start()

    def set_on_played(self, fn: Callable[[str, float, float], None] | None) -> None:
        """鳴らし始める1文ごとに fn(text, start, end) を呼ぶ（talk mode で Claude 自身の声を見分けるため）。

        end は start + 音声の長さの予測。再生中の文の途中が文字起こしされても見分けられるよう、再生の前に知らせる
        （再生に失敗した文も記録される）
        """
        self._on_played = fn

    def set_on_span(self, fn: Callable[[float, float | None], None] | None) -> None:
        """鳴らし始めに fn(start, None)、鳴らし終わりに fn(start, 実終了) を呼ぶ。

        set_on_played は再生の前に「見積もりの終了」を知らせる（monitor のエコー用）。
        こちらは実際に鳴り終わった時刻を知らせる。マイクの gate は実終了でないと、
        お手本の直後に答えた試行を捨ててしまう（設計書 §8.1）
        """
        self._on_span = fn

    def set_remote(self, remote: RemoteSpeaker | None, usable: Callable[[], bool] = lambda: True) -> None:
        """lang 付きの文を読む先。渡さないか usable() が偽（ほかの参加者がいて、ブラウザの声では届かない）なら、
        foreign で読めない文も backend で合成して鳴らす"""
        self._remote, self._remote_usable = remote, usable

    def set_foreign(self, backend: TtsBackend | None) -> None:
        """backend の言語でない文を合成する先。合成した音は backend の音と同じ経路（届け先も）で鳴る"""
        self._foreign = backend

    def _synth_foreign(self, text: str, lang: Language | None) -> tuple[np.ndarray, int] | None:
        foreign = self._foreign
        if lang is None or foreign is None or lang in self._backend.LANGUAGES or lang not in foreign.LANGUAGES:
            return None
        try:
            return foreign.synthesize(text)
        except Exception as e:  # 読めなければブラウザか backend に回す
            logger.warning("talk: %s で合成できないのでほかの声に回します: %s", foreign.credit(), e)
            return None

    def speak(self, text: str, lang: Language | None = None) -> None:
        gen = self._gen
        for sentence in split_sentences(text):
            self._add_pending(1)
            self._texts.put((gen, sentence, lang))

    def is_busy(self) -> bool:
        """話している文か、合成・再生を待っている文があるか"""
        with self._pending_lock:
            return self._pending > 0

    def _add_pending(self, n: int) -> None:
        with self._pending_lock:
            self._pending = max(0, self._pending + n)

    def interrupt(self) -> str:
        """まだ話していない文を捨て、話している文も止める。止めた時点で話していた文を返す（無ければ ""）"""
        self._gen += 1
        self._add_pending(-(_drain(self._texts) + _drain(self._audio)))
        speaking, self._speaking = self._speaking, ""
        return speaking

    def close(self, discard_pending: bool = True) -> None:
        """discard_pending なら、まだ話していない文を捨て、話している文も止める"""
        if discard_pending:
            self._abort.set()
            _drain(self._texts)
            _drain(self._audio)
        self._texts.put(None)
        deadline = time.monotonic() + 30
        for th in self._threads:
            th.join(timeout=max(0.0, deadline - time.monotonic()))

    def _stale(self, gen: int) -> bool:
        return self._abort.is_set() or gen != self._gen

    def _synth_loop(self) -> None:
        use_stream = self._stream_play is not None and hasattr(self._backend, "synthesize_stream")
        while (item := self._texts.get()) is not None:
            gen, text, lang = item
            if self._stale(gen):
                self._add_pending(-1)
                continue
            if (foreign := self._synth_foreign(text, lang)) is not None:
                if self._stale(gen):
                    self._add_pending(-1)
                else:
                    self._audio.put((gen, text, *foreign, lang))
                continue
            if lang is not None and self._remote is not None and self._remote_usable():
                self._audio.put((gen, text, None, 0, lang))  # 読む先は鳴らす直前に決める（タブの状態はそのときのもの）
                continue
            if use_stream:
                try:
                    chunks, sr = self._backend.synthesize_stream(text)  # type: ignore[attr-defined]
                    if self._stale(gen):
                        try:
                            chunks.close()
                        except Exception:
                            pass
                        self._add_pending(-1)
                    else:
                        self._audio.put((gen, text, chunks, sr, lang))
                    continue
                except Exception as e:
                    logger.warning("talk: ストリーミング合成に失敗。通常合成に切り替えます: %s", e)
                    use_stream = False
            try:
                pcm, sr = self._backend.synthesize(text)
            except Exception as e:
                logger.warning("talk: 合成に失敗: %s", e)
                self._on_error(str(e))
                self._add_pending(-1)
                continue
            if self._stale(gen):
                self._add_pending(-1)
            else:
                self._audio.put((gen, text, pcm, sr, lang))
        self._audio.put(None)

    def _play_loop(self) -> None:
        while (item := self._audio.get()) is not None:
            gen, text, pcm, sr, lang = item
            if self._stale(gen):
                if isinstance(pcm, _IterABC):
                    try:
                        pcm.close()  # type: ignore[union-attr]
                    except Exception:
                        pass
                self._add_pending(-1)
                continue
            self._speaking = text
            should_stop = lambda: self._stale(gen)
            started = time.time()
            self._span(started, None)
            try:
                if pcm is None:
                    if lang is not None and self._speak_remote(text, lang, should_stop):
                        continue
                    if lang not in self._backend.LANGUAGES:
                        # 読めるタブが無い。VOICEVOX は自分の言語でない文を母語なまりで読み、お手本にならないので鳴らさない
                        logger.info("talk: ブラウザで読めないので鳴らしません (%s): %r", lang, text)
                        self._on_error(t("talk.browser_speech_unavailable"))
                        continue
                    pcm, sr = self._backend.synthesize(text)
                if isinstance(pcm, _IterABC):
                    self._notify(text, estimate_speech_sec(text))
                    if self._stream_play is not None:
                        self._stream_play(pcm, sr, should_stop)
                    else:
                        chunk_list = list(pcm)
                        if chunk_list:
                            self._play(np.concatenate(chunk_list), sr, should_stop)
                else:
                    self._notify(text, len(pcm) / sr)
                    self._play(pcm, sr, should_stop)
            except Exception as e:
                logger.warning("talk: 再生に失敗: %s", e)
                self._on_error(str(e))
            finally:
                self._span(started, time.time())
                if self._speaking == text:
                    self._speaking = ""
                self._add_pending(-1)

    def _speak_remote(self, text: str, lang: Language, should_stop: Callable[[], bool]) -> bool:
        remote = self._remote
        if remote is None or not remote.can_speak(lang):
            return False
        self._notify(text, estimate_speech_sec(text))  # 区間はタブの開始・終了から取らず、見積もりで足りる
        return remote.speak(text, lang, should_stop)

    def _notify(self, text: str, duration: float) -> None:
        if (notify := self._on_played) is None:
            return
        start = time.time()
        try:
            notify(text, start, start + duration)
        except Exception as e:  # 通知の失敗で再生を止めない
            logger.warning("talk: 再生の通知に失敗: %s", e)

    def _span(self, start: float, end: float | None) -> None:
        if (fn := self._on_span) is None:
            return
        try:
            fn(start, end)
        except Exception as e:  # 通知の失敗で再生を止めない
            logger.warning("talk: 読み上げ区間の通知に失敗: %s", e)


def make_backend(config: dict, voice: TalkVoice | None = None) -> TtsBackend:
    """voice を渡せばその声に固定する（試聴用）。省略すると文ごとに config から読み直す"""
    from shadow_clerk._daemon_config import load_config
    from shadow_clerk._daemon_tts_voicevox import VoicevoxBackend
    return VoicevoxBackend(str(config.get("talk_voicevox_url") or ""),
                           (lambda: voice) if voice is not None else (lambda: TalkVoice.from_config(load_config())))


def make_player(backend: TtsBackend, config: dict, on_error: Callable[[str], None]) -> TtsPlayer:
    devices = list(config.get("talk_output_devices") or [])
    return TtsPlayer(backend, play_on_devices(devices), on_error,
                     stream_play=play_stream_on_devices(devices))
