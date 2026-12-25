"""TalkDriver（共通部分）の検証。TTS と engine は偽物

実行: uv run python tests/test_talk_driver.py
"""
from __future__ import annotations
import sys
import threading
import time
from typing import Callable

import numpy as np

from shadow_clerk._daemon_talk import (
    MIC_VOICE_INTERVAL_SEC, TalkDriver, TalkStartError, mic_voice_due, one_line, stop_pattern)
from shadow_clerk._daemon_tts import TtsError, TtsPlayer
from shadow_clerk.domain import Language, Speaker, SpokenSpan, TalkVoice, TranscriptLine

results: list[bool] = []


def check(label: str, ok: bool, detail: str = "") -> None:
    print(f"[{'PASS' if ok else 'FAIL'}] {label} {detail}")
    results.append(ok)


class _Backend:
    LANGUAGES = (Language.JA,)
    DEFAULT_LANGUAGE = Language.JA

    def __init__(self, reachable: bool = True, voice: TalkVoice | None = None) -> None:
        self.reachable, self.voice = reachable, voice

    def check(self) -> None:
        if not self.reachable:
            raise TtsError("down")

    def credit(self) -> str:
        return "VOICEVOX:test"

    def voices(self) -> list[dict]:
        return [{"id": 3, "name": "テスト（ノーマル）"}]

    def synthesize(self, text: str) -> tuple[np.ndarray, int]:
        return np.zeros(1, dtype=np.float32), 24000


class _Player:
    def __init__(self, on_error: Callable[[str], None]) -> None:
        self.spoken: list[str] = []
        self.langs: list[Language | None] = []
        self.closed = False
        self.on_error = on_error
        self.speaking = ""
        self.interrupts = 0
        self.on_played = None
        self.on_span = None

    def set_on_played(self, fn) -> None:
        self.on_played = fn

    def set_on_span(self, fn) -> None:
        self.on_span = fn

    def set_remote(self, remote, usable=None) -> None:
        self.remote = remote

    def set_foreign(self, backend) -> None:
        self.foreign = backend

    def speak(self, text: str, lang: Language | None = None) -> None:
        self.spoken.append(text)
        self.langs.append(lang)

    def is_busy(self) -> bool:
        return bool(self.speaking)

    def interrupt(self) -> str:
        self.interrupts += 1
        speaking, self.speaking = self.speaking, ""
        return speaking

    def close(self, discard_pending: bool = True) -> None:
        self.closed = True


class _Engine:
    def __init__(self, name: str, fail: bool = False) -> None:
        self.name, self.fail = name, fail
        self.wants_idle_interrupt = name == "headless"
        self.ctx = None
        self.lines: list[str] = []
        self.cuts: list[str] = []
        self.held: list[tuple[str, list[str]]] = []
        self.pending_cut: str | None = None
        self.stopped = False

    def start(self, ctx) -> None:
        if self.fail:
            raise TalkStartError("engine down")
        self.ctx = ctx

    def stop(self) -> None:
        self.stopped = True

    def on_self_line(self, text: str) -> None:
        self.lines.append(text)

    def on_interrupt(self, cut: str) -> None:
        self.cuts.append(cut)
        self.pending_cut = cut

    def on_held(self, text: str, heard: list[str]) -> None:
        self.held.append((text, heard))

    def consume_interrupt(self) -> str | None:
        cut, self.pending_cut = self.pending_cut, None
        return cut


_CONFIG = {"translate_language": "en", "talk_language": "", "talk_engine": "console",
           "talk_personas": {"devil": "反対の立場から話す"}, "talk_default_persona": "devil",
           "talk_filler_sec": 0, "talk_stop_words": ["待って", "stop", "wait"]}


def _driver(reachable: bool = True, engine_fail: bool = False, factory_error: Exception | None = None,
            route_factory=None, sink_factory=None, heard: list[str] | None = None, **config: object):
    written: list[TranscriptLine] = []
    made: dict = {}

    def backend_factory(cfg, voice=None):
        made["backend"] = _Backend(reachable, voice)
        return made["backend"]

    def player_factory(backend, cfg, on_error):
        made["player"] = _Player(on_error)
        return made["player"]

    def engine_factory(name):
        if factory_error is not None:
            raise factory_error
        made["engine"] = _Engine(name, engine_fail)
        return made["engine"]

    d = TalkDriver(written.append, config_loader=lambda: {**_CONFIG, **config},
                   backend_factory=backend_factory, player_factory=player_factory, foreign_factory=lambda _c: made.get("foreign"),
                   engine_factory=engine_factory, clock=lambda: "2026-10-03 10:00:00",
                   route_factory=route_factory or (lambda: _Route(ok=False)),
                   sink_factory=sink_factory or (lambda: _Sink()),
                   heard_language=lambda: (heard or [""])[0])
    return d, written, made


class _Route:
    def __init__(self, ok: bool = True) -> None:
        self.ok = ok
        self.connected_to: tuple[str, str] | None = None
        self.disconnected = False
        self.order: list[str] | None = None
        self.connect_error = False

    def available(self) -> bool:
        return self.ok

    def targets(self) -> list:
        from shadow_clerk.domain import RouteTarget
        return [RouteTarget("Chromium", 10, "Chromium — WebRTC"), RouteTarget("Chromium", 11, "Chromium — tab"),
                RouteTarget("Zoom", 12, "Zoom")]

    def connect(self, app: str, source_port: str) -> None:
        if self.connect_error:
            raise RuntimeError("link failed")
        self.connected_to = (app, source_port)

    def disconnect(self) -> None:
        self.disconnected = True
        if self.order is not None:
            self.order.append("route")

    def status(self) -> dict:
        return {"app": self.connected_to[0] if self.connected_to else "", "connected": self.connected_to is not None}

    def make_sink(self, app: str) -> "_Sink":
        self.sink_for = app
        return _Sink()


class _Sink:
    def __init__(self, fail: bool = False) -> None:
        self.fail, self.started, self.stopped = fail, False, False
        self.order: list[str] | None = None
        self.stop_event = threading.Event()

    def start(self) -> str:
        if self.fail:
            raise TtsError("no node")
        self.started = True
        return "shadow-clerk-talk:output_MONO"

    def play(self, pcm, sr, should_stop) -> None:
        pass

    def stop(self) -> None:
        self.stopped = True
        self.stop_event.set()
        if self.order is not None:
            self.order.append("sink")


def test_route_makes_its_sink() -> None:
    route = _Route()
    d, _w, _m = _driver(route_factory=lambda: route)
    d._sink_factory = None  # 既定: 届ける先が声の出口を作る（macOS はデバイスに鳴らす）
    d.start("x", None, None, "BlackHole 16ch")
    check("sink_factory が無ければ届ける先が出口を作る", getattr(route, "sink_for", "") == "BlackHole 16ch"
          and d.routed, repr(getattr(route, "sink_for", "")))
    d.stop()


def test_route() -> None:
    route, sink = _Route(), _Sink()
    d, _w, made = _driver(route_factory=lambda: route, sink_factory=lambda: sink)
    order: list[str] = []
    _patch_route_player(order)
    d.start("x", None, None, "Chromium")
    check("届ける先を指定すると pw-cat を起動してつなぐ", sink.started
          and route.connected_to == ("Chromium", "shadow-clerk-talk:output_MONO"), repr(route.connected_to))
    check("snapshot に経路", d.snapshot()["route"] == {"app": "Chromium", "connected": True}, repr(d.snapshot()))
    route.order = sink.order = order
    d.stop()
    check("stop は経路を外し、pw-cat を止めてから player を閉じる", order == ["route", "sink", "player"], repr(order))
    _restore_player()


class _RoutePlayer:
    """経路ありで driver が作る TtsPlayer の代役。close は order に残し、wait_for があればそれを待つ"""
    order: list[str] | None = None
    wait_for: threading.Event | None = None

    def __init__(self, *_a: object, **_k: object) -> None:
        pass

    def set_on_played(self, fn: Callable[[str, float, float], None]) -> None:
        pass

    def set_on_span(self, fn: Callable[[float, float | None], None]) -> None:
        pass

    def set_remote(self, remote, usable=None) -> None:
        pass

    def set_foreign(self, backend) -> None:
        self.foreign = backend

    def close(self, discard_pending: bool = True) -> None:
        if self.wait_for is not None:
            self.wait_for.wait(5)
        if self.order is not None:
            self.order.append("player")


_REAL_PLAYER = TtsPlayer


def _restore_player() -> None:
    import shadow_clerk._daemon_talk as m
    m.TtsPlayer = _REAL_PLAYER


def _patch_route_player(order: list[str] | None, wait_for: threading.Event | None = None) -> None:
    import shadow_clerk._daemon_talk as m
    _RoutePlayer.order, _RoutePlayer.wait_for = order, wait_for
    m.TtsPlayer = _RoutePlayer


def test_route_stop_unblocks_player() -> None:
    try:
        route, sink = _Route(), _Sink()
        d, _w, _m = _driver(route_factory=lambda: route, sink_factory=lambda: sink)
        _patch_route_player(None, sink.stop_event)  # player.close は sink.stop が先に呼ばれないと返らない
        d.start("x", None, None, "Chromium")
        t0 = time.monotonic()
        d.stop()
        check("player.close が pw-cat の書き込み待ちでも stop は速やかに返る", time.monotonic() - t0 < 1.0)
        route, sink = _Route(), _Sink()
        route.connect_error = True
        d, _w, _m = _driver(route_factory=lambda: route, sink_factory=lambda: sink)
        _patch_route_player(None, sink.stop_event)
        t0 = time.monotonic()
        try:
            d.start("x", None, None, "Chromium")
        except RuntimeError:
            pass
        check("start の失敗掃除でも sink を先に止める", time.monotonic() - t0 < 1.0 and sink.stopped)
    finally:
        _restore_player()


def test_route_none_keeps_old_behaviour() -> None:
    route = _Route()
    d, _w, made = _driver(route_factory=lambda: route, sink_factory=lambda: _Sink())
    d.start("x", None)
    check("届ける先なしなら経路を使わない", route.connected_to is None and "player" in made)
    check("snapshot の経路は空", d.snapshot()["route"] == {"app": "", "connected": False})


def test_glossary() -> None:
    d, _w, _m = _driver()
    check("talk mode 外は用語集を使う", d.uses_glossary)
    d.start("x", None)
    check("既定では用語集を使う", d.uses_glossary and d.snapshot()["glossary"] is True)
    d.stop()
    d.start("x", None, glossary=False)
    check("外せば使わない", not d.uses_glossary and d.snapshot()["glossary"] is False)
    d.stop()
    check("終えれば使う", d.uses_glossary)


def test_early_reply() -> None:
    d, _w, _m = _driver()
    d.start("x", None)
    check("既定では早めに返す", d.snapshot()["early_reply"] is True)
    d.stop()
    d.start("x", None, early_reply=False)
    check("外せば snapshot で false", d.snapshot()["early_reply"] is False)
    d.stop()


def test_route_failures() -> None:
    d, _w, made = _driver(route_factory=lambda: _Route(ok=False), sink_factory=lambda: _Sink())
    try:
        d.start("x", None, None, "Chromium")
        check("PipeWire が使えなければ TalkStartError", False)
    except TalkStartError:
        check("PipeWire が使えなければ TalkStartError", not d.active)
    sink = _Sink(fail=True)
    d, _w, made = _driver(route_factory=lambda: _Route(), sink_factory=lambda: sink)
    try:
        d.start("x", None, None, "Chromium")
        check("pw-cat が起動できなければ TalkStartError", False)
    except TalkStartError:
        check("pw-cat が起動できなければ TalkStartError", not d.active)
    route, sink = _Route(), _Sink()
    d, _w, made = _driver(engine_fail=True, route_factory=lambda: route, sink_factory=lambda: sink)
    try:
        d.start("x", None, None, "Chromium")
        check("engine の失敗で経路と pw-cat を片付ける", False)
    except TalkStartError:
        check("engine の失敗で経路と pw-cat を片付ける", route.disconnected and sink.stopped and not d.active)


def test_route_connect_failure() -> None:
    route, sink = _Route(), _Sink()
    route.connect_error = True
    d, _w, _m = _driver(route_factory=lambda: route, sink_factory=lambda: sink)
    try:
        d.start("x", None, None, "Chromium")
        check("connect の失敗で例外が出る", False)
    except RuntimeError:
        check("connect の失敗で経路と pw-cat を片付ける", route.disconnected and sink.stopped and not d.active)


def test_echo_with_route() -> None:
    route, sink = _Route(), _Sink()
    d, _w, made = _driver(route_factory=lambda: route, sink_factory=lambda: sink,
                          talk_echo_tail_sec=3.0)
    d.start("x", None, None, "Chromium")
    try:
        check("届け先ありなら monitor を文字起こし前に捨てない", not d.is_suppressed("monitor"))
        now = time.time()
        d._player._on_played("それはいい考えですね。", now - 2, now - 1)  # 経路ありは本物の TtsPlayer
        check("読み上げと重なれば Claude の声", d.is_echo("monitor", now - 2, now, "それはいい考えですね"))
        check("重なれば文が違っても捨てる", d.is_echo("monitor", now - 2, now, "来週の金曜でどうでしょう"))
        check("短い行も重なれば捨てる", d.is_echo("monitor", now - 2, now, "了解です"))
        check("読み上げと重ならなければ残す", not d.is_echo("monitor", now + 10, now + 12, "それはいい考えですね"))
        check("mic の行は判定しない", not d.is_echo("mic", now - 2, now, "それはいい考えですね"))
        check("読み上げ中は monitor の中間文字起こしを出さない", d.hides_interim("monitor", now - 2, now))
        check("読み上げと重ならなければ中間文字起こしを出す", not d.hides_interim("monitor", now + 5, now + 6))
        check("mic の中間文字起こしは止めない", not d.hides_interim("mic", now - 2, now))
    finally:
        d.stop()
    check("終了直後の猶予中は、読み上げと重なる区間だけ止める（キュー残りの Claude の声）",
          d.hides_interim("monitor", now - 2, now) and not d.hides_interim("monitor", now + 5, now + 6))
    check("届け先ありを終えた直後も相手の発言は捨てない", not d.is_suppressed("monitor"))
    d._stopped_at = float("-inf")
    check("猶予を過ぎたら中間文字起こしを止めない", not d.hides_interim("monitor", now - 2, now))


def test_stop_grace_without_route() -> None:
    d, _w, _m = _driver()
    d.start("x", None)
    check("届け先なしでは monitor を捨てる", d.is_suppressed("monitor"))
    d.stop()
    check("終了直後の猶予中も捨てる（キュー残り）", d.is_suppressed("monitor"))
    d._stopped_at = float("-inf")
    check("猶予を過ぎたら捨てない", not d.is_suppressed("monitor"))


def test_start_with_broken_config_leaves_nothing_running() -> None:
    d, _w, made = _driver(talk_filler_sec="8s")
    d.start("x", None)
    check("壊れた talk_filler_sec でも開始できる（既定にフォールバック）", d.active and d._filler_sec == 0.0,
          repr(d._filler_sec))
    d.stop()
    check("talk mode を終えたら判定しない", not d.is_echo("monitor", time.time() - 2, time.time(), "それはいい考えですね"))


def test_wait_for_floor_with_route() -> None:
    route, sink = _Route(), _Sink()
    d, written, _m = _driver(route_factory=lambda: route, sink_factory=lambda: sink, talk_floor_wait_sec=5)
    d.start("x", None, None, "Chromium")
    try:
        check("届け先ありなら routed", d.routed)
        check("中間文字起こしが無ければ誰も話していない", d.speaking() == [])
        d.on_interim("monitor")
        check("中間文字起こしに文字が出たら話している", d.speaking() == ["monitor"])
        t = threading.Thread(target=d.say, args=("いいと思います。",))
        t.start()
        time.sleep(0.3)
        check("相手が話している間は話さない", written == [] and t.is_alive(), repr(written))
        d.clear_interim("monitor")
        t.join(2)
        check("相手が話し終えたら話す", [tl.text for tl in written] == ["いいと思います。"], repr(written))
        d._heard["monitor"] = time.monotonic() - 10
        check("中間文字起こしが古ければ話し終えたとみなす", d.speaking() == [])
    finally:
        d.stop()
    check("talk mode を終えたら routed でない", not d.routed)


def test_held_when_others_spoke() -> None:
    route, sink = _Route(), _Sink()
    d, written, made = _driver(route_factory=lambda: route, sink_factory=lambda: sink, talk_floor_wait_sec=5)
    d.start("x", None, None, "Chromium")
    try:
        other = TranscriptLine("2026-10-03 10:00:01", Speaker.OTHER, "その件はもう決まりました")
        d.on_interim("monitor")
        result: dict = {}
        t = threading.Thread(target=lambda: result.update(d.api_say("来週にしましょう。")))
        t.start()
        time.sleep(0.2)
        d.on_other_line(other)
        d.clear_interim("monitor")
        t.join(2)
        check("待つ間に発言が届いたら話さずに返す", result == {"status": "held", "heard": [
            "[2026-10-03 10:00:01] [相手] その件はもう決まりました"]} and written == [], repr((result, written)))
        check("もう一度呼べば話す", d.api_say("了解です。") == {"status": "ok"}
              and [tl.text for tl in written] == ["了解です。"], repr(written))
        d.on_interim("monitor")
        threading.Timer(0.2, lambda: (d.on_other_line(other), d.clear_interim("monitor"))).start()
        made["engine"].ctx.say("古い話題です。")
        check("engine の発話が待たされたら engine に伝える", made["engine"].held == [
            ("古い話題です。", ["[2026-10-03 10:00:01] [相手] その件はもう決まりました"])], repr(made["engine"].held))
        d.on_interim("monitor")
        threading.Timer(0.2, lambda: d.clear_interim("monitor")).start()
        check("待っても発言が届かなければ話す", d.api_say("どうぞ。") == {"status": "ok"}
              and written[-1].text == "どうぞ。")
    finally:
        d.stop()


def test_interim_texts() -> None:
    d, _w, _m = _driver()
    d.start("x", None)
    try:
        check("中間文字起こしが無ければ文字も無い", d.interim_texts() == {})
        d.on_interim("mic", "来週の")
        d.on_interim("mic", "来週のリリースですが")
        d.on_voice("monitor")
        check("source ごとに最新の文字だけを持つ（文字の無い source は含めない）",
              d.interim_texts() == {"mic": "来週のリリースですが"}, repr(d.interim_texts()))
        d.on_interim("mic")
        check("文字なしの on_interim は直前の文字を消さない", d.interim_texts() == {"mic": "来週のリリースですが"})
        d.clear_interim("mic")
        check("確定行を処理したら文字も消す", d.interim_texts() == {})
        d.on_interim("monitor", "それは")
        d._heard["monitor"] = time.monotonic() - 10
        check("話し終えたとみなした source の文字は返さない", d.interim_texts() == {})
    finally:
        d.stop()


def test_say_after_unread_lines() -> None:
    d, written, _m = _driver()
    d.start("x", None)
    try:
        d.on_self_line(TranscriptLine("2026-10-30 15:32:51", Speaker.SELF, "先週末どこか行った"))
        d.on_self_line(TranscriptLine("2026-10-30 15:32:55", Speaker.SELF, "紅葉を見に行ったよ"))
        check("読んだ行より後の発言があれば話さずに返す", d.api_say("先週末ですか。", after="2026-10-30 15:32:51") == {
            "status": "held", "heard": ["[2026-10-30 15:32:55] [自分] 紅葉を見に行ったよ"]} and written == [], repr(written))
        check("最新の行まで読んでいれば話す", d.api_say("紅葉ですか。", after="2026-10-30 15:32:55") == {"status": "ok"}
              and [tl.text for tl in written] == ["紅葉ですか。"], repr(written))
    finally:
        d.stop()


def test_yield_when_starts_collide() -> None:
    route, sink = _Route(), _Sink()
    d, written, _m = _driver(route_factory=lambda: route, sink_factory=lambda: sink, talk_floor_wait_sec=1)
    d.start("x", None, None, "Chromium")
    try:
        now = time.time()
        d._echo.record(SpokenSpan(now - 1, now, "あの、"))
        d.on_monitor_voice(now - 0.5)
        d.on_monitor_voice(now + 5)
        check("Claude の読み上げ中の monitor の声は数えない", d._monitor_voice_after(now - 2) == 1)

        check("monitor が静かなら一声のあとに話す", d.api_say("いいですね。") == {"status": "ok"}
              and [tl.text for tl in written] == ["いいですね。"], repr(written))

        stop = threading.Event()

        def talk_over() -> None:  # 一声のあとも相手が話し続ける
            while not stop.is_set():
                d.on_monitor_voice(time.time())
                time.sleep(0.03)

        other = TranscriptLine("2026-10-03 10:00:02", Speaker.OTHER, "あ、先にいいですか")
        voice = threading.Thread(target=talk_over)
        voice.start()
        threading.Timer(1.5, stop.set).start()
        threading.Timer(2.0, lambda: d.on_other_line(other)).start()
        result = d.api_say("ところで写真は？")
        check("話し出しが重なったら譲り、相手の発言を返す", result == {"status": "held", "heard": [
            "[2026-10-03 10:00:02] [相手] あ、先にいいですか"]}, repr(result))
        check("譲る言葉だけを書き、本文は書かない", [tl.text for tl in written][1:] == ["すみません、お先にどうぞ。"],
              repr(written))
        voice.join()
    finally:
        d.stop()


def test_floor_wait_limit_and_stop() -> None:
    route, sink = _Route(), _Sink()
    d, written, _m = _driver(route_factory=lambda: route, sink_factory=lambda: sink, talk_floor_wait_sec=0.3)
    d.start("x", None, None, "Chromium")
    try:
        d._heard["monitor"] = time.monotonic() + 60  # 話し続けている
        started = time.monotonic()
        d.say("話します。")
        check("待つのは talk_floor_wait_sec まで", 0.25 < time.monotonic() - started < 2
              and len(written) == 1, repr(written))
        d._floor_wait_sec = 5
        t = threading.Thread(target=d.say, args=("待っている間に終わる。",))
        t.start()
        time.sleep(0.2)
        d.stop()
        t.join(2)
        check("待つ間に talk mode が終われば話さない", len(written) == 1 and not t.is_alive(), repr(written))
    finally:
        d.stop()
    d2, written2, _m2 = _driver()
    d2.start("x", None)
    d2.on_interim("monitor")
    d2.say("届け先なし。")
    check("届け先なしなら待たない", [tl.text for tl in written2] == ["届け先なし。"], repr(written2))
    d2.stop()


def test_no_route_keeps_suppressing_monitor() -> None:
    d, _w, made = _driver()
    d.start("x", None)
    check("届け先なしなら従来どおり monitor を捨てる", d.is_suppressed("monitor"))
    check("届け先なしでは is_echo は偽", not d.is_echo("monitor", 0, 1, "なにか"))
    check("届け先なしなら monitor の中間文字起こしも出さない", d.hides_interim("monitor", 0, 1))
    check("再生の通知を受け取る口を渡している", made["player"].on_played is not None)
    d.stop()


def test_mic_voice_floor() -> None:
    d, written, _m = _driver(talk_floor_wait_sec=5)  # 届け先なし
    d.start("x", None)
    try:
        check("on_voice は on_interim の別名で mic を話していることにする", (d.on_voice("mic"), d.speaking())[1] == ["mic"])
        t = threading.Thread(target=d.say, args=("いいと思います。",))
        t.start()
        time.sleep(0.3)
        check("届け先なしでも mic が話している間は話さない", written == [] and t.is_alive(), repr(written))
        d.clear_interim("mic")
        t.join(2)
        check("mic の確定行を処理したら話す", [tl.text for tl in written] == ["いいと思います。"], repr(written))
        d.on_voice("mic")
        d._heard["mic"] = time.monotonic() - 10
        check("古い mic の声は待たせない", d.api_say("古い。") == {"status": "ok"})
        d.on_voice("monitor")
        check("届け先なしで monitor は待たせない", d.api_say("相手。") == {"status": "ok"})
        d._floor_wait_sec = 0.3
        d.on_voice("mic")
        started = time.monotonic()
        d.say("長い。")
        check("届け先なしの待ちも talk_floor_wait_sec まで", 0.25 < time.monotonic() - started < 2, repr(written))
        d._floor_wait_sec = 5
        d.clear_interim("mic")
        d.on_voice("mic")
        other = TranscriptLine("2026-10-03 10:00:01", Speaker.SELF, "ちょっと待って、やっぱり")
        result: dict = {}
        t = threading.Thread(target=lambda: result.update(d.api_say("先に言います。")))
        t.start()
        time.sleep(0.2)
        d.on_self_line(other)
        d.clear_interim("mic")
        t.join(2)
        check("待つ間に mic の行が届けば届け先なしでも話さずに返す", result.get("status") == "held"
              and result["heard"] == ["[2026-10-03 10:00:01] [自分] ちょっと待って、やっぱり"], repr(result))
    finally:
        d.stop()
    d2, written2, _m2 = _driver(talk_floor_wait_sec=5)
    d2.on_voice("mic")
    d2.say("talk mode の外。")
    check("talk mode の外では待たない", [tl.text for tl in written2] == ["talk mode の外。"], repr(written2))


def test_mic_voice_keeps_routed_behaviour() -> None:
    route, sink = _Route(), _Sink()
    d, written, _m = _driver(route_factory=lambda: route, sink_factory=lambda: sink, talk_floor_wait_sec=5)
    d.start("x", None, None, "Chromium")
    try:
        d.on_voice("monitor")
        t = threading.Thread(target=d.say, args=("はい。",))
        t.start()
        time.sleep(0.3)
        check("届け先ありは monitor でも待つ", written == [] and t.is_alive())
        d.on_voice("mic")
        d.clear_interim("monitor")
        time.sleep(0.3)
        check("届け先ありは mic が話している間も待つ", written == [] and t.is_alive())
        d.clear_interim("mic")
        t.join(2)
        check("両方終われば話す", [tl.text for tl in written] == ["はい。"], repr(written))
    finally:
        d.stop()


def test_filler_suppressed_while_mic_speaks() -> None:
    d, _w, made = _driver(talk_filler_sec=0.05)
    d.start("x", None)
    d.on_voice("mic")
    d.on_self_line(_self("質問です"))
    time.sleep(0.25)
    check("mic が話している間はつなぎを挟まない", made["player"].spoken == [], repr(made["player"].spoken))
    d.stop()


def test_filler_waits_after_speech_ends() -> None:
    d, _w, made = _driver(talk_filler_sec=0.3)
    d.start("x", None)
    d.on_self_line(_self("ええと、"))
    time.sleep(0.2)
    d.on_self_line(_self("つまりこういうことです"))  # 一続きの発言の2行目
    time.sleep(0.2)
    check("最初の行から数えて挟まない（話し終えてから数える）", made["player"].spoken == [], repr(made["player"].spoken))
    time.sleep(0.25)
    check("最後の行から talk_filler_sec 待てば挟む", len(made["player"].spoken) == 1, repr(made["player"].spoken))
    d.stop()
    d, _w, made = _driver(talk_filler_sec=0.3)
    d.start("x", None)
    d.on_self_line(_self("質問です"))
    for _ in range(4):
        time.sleep(0.1)
        d.on_voice("mic")
        d.clear_interim("mic")  # 声は続いているが中間文字起こしの確定で speaking() から消えた
    time.sleep(0.1)
    check("mic に声がある間は数え直す", made["player"].spoken == [], repr(made["player"].spoken))
    d.stop()
    d, _w, made = _driver(talk_filler_sec=0.2)
    d.start("x", None)
    d.on_self_line(_self("質問です"))
    made["player"].speaking = "前の返事の続き。"  # Claude の読み上げが鳴っている
    time.sleep(0.35)
    check("Claude の読み上げ中は挟まない", made["player"].spoken == [], repr(made["player"].spoken))
    made["player"].speaking = ""
    d._playback_span(time.time(), time.time())  # 鳴り終えた
    time.sleep(0.1)
    check("鳴り終えてからも無音が続くまで挟まない", made["player"].spoken == [], repr(made["player"].spoken))
    time.sleep(0.3)
    check("無音が talk_filler_sec 続けば挟む", len(made["player"].spoken) == 1, repr(made["player"].spoken))
    d.stop()


def test_filler_follows_heard_language() -> None:
    from shadow_clerk._daemon_talk_prompt import _FILLERS
    d, _w, made = _driver(talk_filler_sec=0.05, heard=["en"])
    d.start("x", None)
    d.on_self_line(_self("I went to the station"))
    time.sleep(0.25)
    p = made["player"]
    check("英語を聞き取っている間のつなぎは英語で、ブラウザで読む",
          len(p.spoken) == 1 and p.spoken[0] in _FILLERS[Language.EN] and p.langs == [Language.EN],
          repr((p.spoken, p.langs)))
    d.stop()
    d, _w, made = _driver(talk_filler_sec=0.05, heard=["auto"])
    d.start("x", None)
    d.on_self_line(_self("質問です"))
    time.sleep(0.25)
    p = made["player"]
    check("auto なら会話の言語", p.spoken[0] in _FILLERS[Language.JA] and p.langs == [None], repr((p.spoken, p.langs)))
    d.stop()


def test_say_follows_heard_language() -> None:
    d, _w, made = _driver(heard=["en"])
    d.start("x", None)
    d.say("Nice. What did you eat?")
    d.say("いいですね。")
    d.say("Hello.", Language.EN)
    check("英語を聞き取っている間、lang の無い英文はブラウザ、日本語は VOICEVOX",
          made["player"].langs == [Language.EN, None, Language.EN], repr(made["player"].langs))
    d.stop()
    d, _w, made = _driver(heard=["ja"])
    d.start("x", None)
    d.say("OK.")
    check("日本語を聞き取っている間は lang の無い文を VOICEVOX", made["player"].langs == [None], repr(made["player"].langs))
    d.stop()


def test_mic_voice_gate() -> None:
    gap = MIC_VOICE_INTERVAL_SEC
    check("初回は知らせる", mic_voice_due(0.0, 100.0, False, False))
    check("間隔内は知らせない", not mic_voice_due(100.0, 100.0 + gap / 2, False, False))
    check("間隔が空けば知らせる", mic_voice_due(100.0, 100.0 + gap, False, False))
    check("mic をミュート中は知らせない", not mic_voice_due(0.0, 100.0, True, False))
    check("PTT / コマンドモード中は知らせない", not mic_voice_due(0.0, 100.0, False, True))
    check("間隔は 0.5 秒", gap == 0.5)


def _wait(pred: Callable[[], bool], timeout: float = 3.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if pred():
            return True
        time.sleep(0.05)
    return False


def test_end_after_speech() -> None:
    d, _w, made = _driver()
    check("talk mode 外では終えない", d.end_after_speech() is False)
    d.start("x", None)
    player = made["player"]
    player.speaking = "それでは、また。"
    check("終了を受け付ける", d.end_after_speech(timeout=5.0) is True)
    time.sleep(0.4)
    check("読み上げ中は終えない", d.active and not player.closed)
    player.speaking = ""
    check("言い終えたら talk mode を終える", _wait(lambda: not d.active) and player.closed)

    d.start("x", None)
    made["player"].speaking = "終わらない文。"
    d.end_after_speech(timeout=0.3)
    check("言い終えなくても上限で終える", _wait(lambda: not d.active))

    d.start("x", None)
    old = made["player"]
    old.speaking = "前の会話の文。"
    d.end_after_speech(timeout=5.0)
    d.stop()
    d.start("x", None)
    old.speaking = ""
    time.sleep(0.5)
    check("待つ間に始めた次の talk mode は止めない", d.active)
    d.stop()


def test_route_targets() -> None:
    d, _w, _m = _driver(route_factory=lambda: _Route(), sink_factory=lambda: _Sink())
    got = d.route_targets()
    check("候補はアプリごとに1つ", got == {"available": True, "targets": [
        {"app": "Chromium", "label": "Chromium — WebRTC"}, {"app": "Zoom", "label": "Zoom"}]}, repr(got))
    d, _w, _m = _driver(route_factory=lambda: _Route(ok=False), sink_factory=lambda: _Sink())
    check("使えない環境では available=False", d.route_targets() == {"available": False, "targets": []})


def _self(text: str) -> TranscriptLine:
    return TranscriptLine("2026-10-03 10:00:00", Speaker.SELF, text)


def test_start_and_context() -> None:
    d, _w, made = _driver(talk_engine="headless")
    d.start("新機能の設計", None)
    ctx = made["engine"].ctx
    check("設定の engine を使う", made["engine"].name == "headless")
    check("engine に議題・persona・言語を渡す", ctx.topic == "新機能の設計" and ctx.persona.name == "devil"
          and ctx.language == Language.JA)
    snap = d.snapshot()
    check("snapshot に engine と persona 本文", snap["engine"] == "headless"
          and snap["persona_instructions"] == "反対の立場から話す" and snap["active"], repr(snap))
    check("monitor を抑制する", d.is_suppressed("monitor") and not d.is_suppressed("mic"))
    first = made["engine"]
    d.start("二度目", None)
    check("二重開始しない", made["engine"] is first)
    check("声を渡さなければ config の声（backend に None）", made["backend"].voice is None)
    d, _w, made = _driver()
    d.start("練習", None, voice=TalkVoice(speaker_id=8, speed=1.2))
    check("モードの声を backend に渡す", made["backend"].voice == TalkVoice(speaker_id=8, speed=1.2), repr(made["backend"].voice))


def test_start_failures() -> None:
    d, _w, made = _driver(reachable=False)
    try:
        d.start("x", None)
        check("VOICEVOX 不達で TalkStartError", False)
    except TalkStartError:
        check("VOICEVOX 不達で TalkStartError", "engine" not in made and not d.active)
    d, _w, made = _driver(engine_fail=True)
    try:
        d.start("x", None)
        check("engine の起動失敗で TalkStartError", False)
    except TalkStartError:
        check("engine の起動失敗で TalkStartError", made["player"].closed and not d.is_suppressed("monitor"))
    d, _w, made = _driver(factory_error=RuntimeError("boom"))
    try:
        d.start("x", None)
        check("想定外の例外も投げ直す", False)
    except RuntimeError:
        check("想定外の例外でも再生器を閉じる", made["player"].closed and not d.active)


def test_engine_say_and_end() -> None:
    d, written, made = _driver()
    d.start("x", None)
    made["engine"].ctx.say("こんにちは。\n- どうですか？")
    check("engine の say は1行で書いて話す", [w.text for w in written] == ["こんにちは。 - どうですか？"]
          and made["player"].spoken == ["こんにちは。 - どうですか？"], repr(written))
    made["engine"].ctx.ended("console exited")
    check("engine が終わったら talk mode を終える", not d.active and made["engine"].stopped
          and made["player"].closed and d.snapshot()["error"] == "console exited")
    made["engine"].ctx.say("遅れた発話")
    check("終了後の engine の say は無視", len(written) == 1)


def test_self_lines_and_stop_words() -> None:
    d, _w, made = _driver()
    d.start("x", None)
    eng, player = made["engine"], made["player"]
    d.on_self_line(_self("うん"))
    check("[自分] 行を engine に渡す", eng.lines == ["うん"] and player.interrupts == 0)
    player.speaking = "長い説明です。"
    d.on_self_line(_self("ちょっと待って"))
    check("制止で読み上げを止め engine に知らせる", player.interrupts == 1 and eng.cuts == ["長い説明です。"]
          and eng.lines[-1] == "ちょっと待って", repr(eng.cuts))
    d.on_self_line(_self("the waiter came"))
    check("英語は単語で照合", player.interrupts == 1)
    d.on_self_line(_self("待って"))
    check("話していないときの制止は console engine に伝えない（次の応答を止めない）",
          player.interrupts == 1 and eng.cuts == ["長い説明です。"] and eng.lines[-1] == "待って", repr(eng.cuts))
    d.stop()
    d.on_self_line(_self("終了後"))
    check("終了後の行は渡さない", eng.lines[-1] == "待って")
    d, _w, made = _driver(talk_engine="headless")
    d.start("x", None)
    d.on_self_line(_self("待って"))
    check("headless は話していなくても制止を伝える（生成中のターンを捨てる）", made["engine"].cuts == [""],
          repr(made["engine"].cuts))
    made["player"].speaking = "途中の文。"
    d.on_self_line(_self("待って"))
    check("headless にも止めた文を渡す", made["engine"].cuts == ["", "途中の文。"], repr(made["engine"].cuts))


def test_api_say() -> None:
    d, written, made = _driver()
    check("talk mode 外でも話せる", d.api_say("テスト") == {"status": "ok"} and written[-1].text == "テスト")
    d.start("x", None)
    made["engine"].pending_cut = "途中の文。"
    check("制止の直後は話さずに止めた文を返す", d.api_say("続き") == {"status": "interrupted", "cut": "途中の文。"} and written[-1].text == "テスト")
    check("2回目からは話す", d.api_say("どうぞ") == {"status": "ok"} and written[-1].text == "どうぞ")


def test_api_say_display() -> None:
    d, written, made = _driver()
    d.api_say("right", None, "ライト（右）")
    check("talk mode 外: transcript は display、読むのは text",
          written[-1].text == "ライト（右）" and made["player"].spoken[-1:] == ["right"], repr(made["player"].spoken))
    d.start("x", None)
    d.api_say("light", None, "ライト（光）")
    check("talk mode 中: transcript は display、読むのは text",
          written[-1].text == "ライト（光）" and made["player"].spoken[-1:] == ["light"], repr(made["player"].spoken))
    made["engine"].pending_cut = "途中の文。"
    check("制止の cut は読む文のまま", d.api_say("x", None, "表示") == {"status": "interrupted", "cut": "途中の文。"})
    n = len(written)
    d.api_say("次の文です。", None, "（問題1・光）")
    d.api_say("light", None, "（問題1・光）")
    check("紹介とお手本に同じ display を付けても行は1つ", [w.text for w in written[n:]] == ["（問題1・光）"],
          repr([w.text for w in written[n:]]))
    d.on_self_line(TranscriptLine("2026-01-01 00:00:00", Speaker.SELF, "light"))
    d.api_say("light", None, "（問題1・光）")
    check("間に発言があれば同じ display でも書く", [w.text for w in written[n:]] == ["（問題1・光）"] * 2,
          repr([w.text for w in written[n:]]))


def test_filler() -> None:
    from shadow_clerk._daemon_talk_prompt import _FILLERS
    d, written, made = _driver(talk_filler_sec=0.05)
    d.start("x", None)
    time.sleep(0.25)
    check("開始だけではつなぎを話さない", made["player"].spoken == [], repr(made["player"].spoken))
    d.on_self_line(_self("質問です"))
    time.sleep(0.25)
    spoken = made["player"].spoken
    check("[自分] 行のあと話さなければつなぎを話す", len(spoken) == 1 and spoken[0] in _FILLERS[Language.JA],
          repr(spoken))
    check("つなぎは transcript に書かない", written == [])
    d, written, made = _driver(talk_filler_sec=0.2)
    d.start("x", None)
    d.on_self_line(_self("質問です"))
    d.api_say("答えです。")
    time.sleep(0.35)
    check("話していればつなぎは入れない", made["player"].spoken == ["答えです。"], repr(made["player"].spoken))


def test_filler_once_per_wait_and_cooldown() -> None:
    import shadow_clerk._daemon_talk as talk_mod
    saved = talk_mod.FILLER_COOLDOWN_SEC
    talk_mod.FILLER_COOLDOWN_SEC = 0.6
    try:
        d, _w, made = _driver(talk_filler_sec=0.05)
        d.start("x", None)
        d.on_self_line(_self("ええと"))
        time.sleep(0.1)
        d.on_self_line(_self("つまりですね"))
        time.sleep(0.2)
        check("1回の返事待ちでつなぎは1回だけ", len(made["player"].spoken) == 1, repr(made["player"].spoken))
        d.api_say("はい。")
        d.on_self_line(_self("次の質問です"))
        time.sleep(0.2)
        check("前のつなぎから間が空いていなければ入れない", len(made["player"].spoken) == 2, repr(made["player"].spoken))
        time.sleep(0.5)
        d.api_say("どうぞ。")
        d.on_self_line(_self("もう一つ"))
        time.sleep(0.2)
        spoken = made["player"].spoken
        check("間が空けばまた入れる", len(spoken) == 4 and spoken[-1] != spoken[0], repr(spoken))
    finally:
        talk_mod.FILLER_COOLDOWN_SEC = saved


def test_workdir() -> None:
    import os
    import tempfile
    from shadow_clerk.domain.ai_assistant import default_workdir
    fallback = default_workdir()
    d, _w, made = _driver()
    d.start("x", None)
    check("指定が無ければ設定、それも無ければデータフォルダの workspace", made["engine"].ctx.workdir == fallback
          and d.snapshot()["workdir"] == fallback, made["engine"].ctx.workdir)
    with tempfile.TemporaryDirectory() as tmp:
        d, _w, made = _driver(talk_workdir=tmp)
        d.start("x", None)
        check("talk_workdir を使う", made["engine"].ctx.workdir == tmp)
        d, _w, made = _driver(talk_workdir=tmp)
        d.start("x", None, "~")
        check("開始時の指定を優先し ~ を展開する", made["engine"].ctx.workdir == os.path.expanduser("~"))
    d, _w, made = _driver()
    try:
        d.start("x", None, "/no/such/dir-for-talk-test")
        check("存在しない指定は TalkStartError", False)
    except TalkStartError:
        check("存在しない指定は TalkStartError", "engine" not in made and not d.active)


def test_engine_name_is_normalized() -> None:
    d, _w, made = _driver(talk_engine="nope")
    d.start("x", None)
    check("未知の engine 名は console に寄せる", made["engine"].name == "console"
          and d.snapshot()["engine"] == "console", made["engine"].name)
    d, _w, made = _driver(talk_engine="headless")
    d.start("x", None)
    check("headless はそのまま", made["engine"].name == "headless" and d.snapshot()["engine"] == "headless")


def test_preview_and_voices() -> None:
    d, written, made = _driver()
    d.preview(TalkVoice(speaker_id=5, speed=1.4), "試しに読みます")
    check("試聴は渡した声で、transcript に書かない", made["backend"].voice == TalkVoice(speaker_id=5, speed=1.4)
          and made["player"].spoken == ["試しに読みます"] and written == [])
    check("話者一覧を返す", d.voices() == [{"id": 3, "name": "テスト（ノーマル）"}])


def test_preview_registers_playback_span() -> None:
    # 試聴は課題のアーム中にも鳴らせる。gate に記録しないと、その音声が
    # 学習者の発話として発音フィードバックに渡る
    d, _written, made = _driver()
    d.preview(TalkVoice(speaker_id=5, speed=1.4), "試しに読みます")
    on_span = made["player"].on_span
    check("試聴のプレーヤーにも gate を渡す", on_span is not None)
    if on_span is not None:
        on_span(100.0, None)
        check("試聴中のセグメントは gate で捨てる", d.clear_part(100.5, 101.0) == (100.5, 100.5))
        on_span(100.0, 101.0)
        check("鳴り終われば素通し", d.clear_part(102.0, 103.0) == (102.0, 103.0))


def test_standard_voice() -> None:
    import types
    d, _w, made = _driver()
    made["foreign"] = types.SimpleNamespace(standard=False)
    check("talk mode の外では切り替えない", d.set_standard_voice(True) is False and not made["foreign"].standard)
    d.start("t", None)
    check("piper の声を標準の声に切り替える", d.set_standard_voice(True) is True and made["foreign"].standard)
    check("なまりのある声に戻す", d.set_standard_voice(False) is True and not made["foreign"].standard)
    d.stop()
    d2, _w2, _m2 = _driver()
    d2.start("t", None)
    check("piper が無ければ False", d2.set_standard_voice(True) is False)
    d2.stop()


def test_helpers() -> None:
    check("改行・連続空白を1つに", one_line(" a\n\n b\t c ") == "a b c")
    check("制止の言葉が無ければ None", stop_pattern([]) is None and stop_pattern("x") is None)


if __name__ == "__main__":
    test_route_makes_its_sink()
    test_start_and_context()
    test_start_failures()
    test_engine_say_and_end()
    test_self_lines_and_stop_words()
    test_api_say()
    test_api_say_display()
    test_filler()
    test_filler_once_per_wait_and_cooldown()
    test_workdir()
    test_engine_name_is_normalized()
    test_preview_and_voices()
    test_preview_registers_playback_span()
    test_standard_voice()
    test_helpers()
    test_route()
    test_route_stop_unblocks_player()
    test_route_none_keeps_old_behaviour()
    test_glossary()
    test_early_reply()
    test_route_failures()
    test_route_connect_failure()
    test_route_targets()
    test_echo_with_route()
    test_stop_grace_without_route()
    test_start_with_broken_config_leaves_nothing_running()
    test_no_route_keeps_suppressing_monitor()
    test_wait_for_floor_with_route()
    test_interim_texts()
    test_floor_wait_limit_and_stop()
    test_held_when_others_spoke()
    test_yield_when_starts_collide()
    test_say_after_unread_lines()
    test_mic_voice_floor()
    test_mic_voice_keeps_routed_behaviour()
    test_filler_suppressed_while_mic_speaks()
    test_filler_waits_after_speech_ends()
    test_filler_follows_heard_language()
    test_say_follows_heard_language()
    test_mic_voice_gate()
    test_end_after_speech()
    sys.exit(0 if all(results) else 1)
