"""Shadow-clerk daemon: Claude の声を会議アプリの入力に届ける経路

PipeWire では物理マイクに書き込めないが、ひとつの入力ポートに複数のリンクがつながると足し合わされる。
TTS の再生ストリームを会議アプリの録音ストリームにもつなげば、マイクの音と一緒に相手へ届く。

macOS ではアプリの録音ストリームを外からつなげない。代わりに仮想の出力デバイス（BlackHole 16ch など）に鳴らし、
会議アプリのマイクをそのデバイスにする。Core Audio は同じデバイスへの複数アプリの出力を足し合わせるので、
マイクの音を別のアプリ（LadioCast など）で同じデバイスに流せば、相手には両方が届く。

Windows も同じ考え方。VB-CABLE の「CABLE Input」に鳴らし、会議アプリのマイクを「CABLE Output」にする。
共有モードの WASAPI も同じデバイスへの出力を足し合わせるので、マイクはサウンド設定の「このデバイスを聴く」で流せばよい。
"""
from __future__ import annotations

import json
import logging
import os
import shutil
import subprocess
import sys
import threading
from typing import Any, Callable, Protocol

import numpy as np

from shadow_clerk.domain import RouteTarget

logger = logging.getLogger("shadow-clerk")

Runner = Callable[[list[str]], str]
_TOOLS = ("pw-dump", "pw-link", "pw-cat")


def run_command(argv: list[str]) -> str:
    return subprocess.run(argv, check=True, capture_output=True, text=True, encoding="utf-8", timeout=5).stdout


class TalkRoute(Protocol):
    def available(self) -> bool: ...
    def targets(self) -> list[RouteTarget]: ...
    def connect(self, app: str, source_port: str) -> None: ...
    def disconnect(self) -> None: ...
    def status(self) -> dict: ...
    def make_sink(self, app: str) -> Any: ...


class NullRoute:
    """届ける先なし、または PipeWire が使えない環境"""

    def available(self) -> bool:
        return False

    def targets(self) -> list[RouteTarget]:
        return []

    def connect(self, app: str, source_port: str) -> None:
        pass

    def disconnect(self) -> None:
        pass

    def status(self) -> dict:
        return {"app": "", "connected": False}

    def make_sink(self, app: str) -> Any:
        raise RuntimeError("NullRoute has no sink")


def _props(obj: dict) -> dict:
    return (obj.get("info") or {}).get("props") or {}


# つながっている間の監視間隔の倍率（poll_sec に掛ける）
CONNECTED_POLL_FACTOR = 2


class PipeWireRoute:
    def __init__(self, runner: Runner = run_command, pid: int | None = None, poll_sec: float = 1.0,
                 which: Callable[[str], str | None] = shutil.which) -> None:
        self._runner = runner
        self._pid = os.getpid() if pid is None else pid
        self._poll_sec = poll_sec
        self._which = which
        self._lock = threading.Lock()
        self._app = ""
        self._source = ""
        self._linked: set[tuple[int, int]] = set()
        self._connected = False
        self._last_error = ""
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def available(self) -> bool:
        return all(self._which(c) for c in _TOOLS)

    def _dump(self) -> list[dict]:
        return json.loads(self._runner(["pw-dump"]))

    def _is_own(self, node: dict, clients: dict[int, dict]) -> bool:
        """daemon 自身のストリームか。ALSA 経由のストリームは PID がノードではなく client に付く"""
        props = _props(node)
        pid = props.get("application.process.id")
        if pid is None:
            pid = _props(clients.get(props.get("client.id"), {})).get("application.process.id")
        return pid is not None and str(pid) == str(self._pid)

    def _streams(self, objs: list[dict]) -> list[tuple[RouteTarget, list[int]]]:
        clients = {o["id"]: o for o in objs if o.get("type") == "PipeWire:Interface:Client"}
        ports = [o for o in objs if o.get("type") == "PipeWire:Interface:Port"]
        found = []
        for o in objs:
            props = _props(o)
            if (o.get("type") != "PipeWire:Interface:Node" or props.get("media.class") != "Stream/Input/Audio"
                    or self._is_own(o, clients)):
                continue
            app = str(props.get("application.name") or props.get("node.name") or "")
            if not app:
                continue
            label = f"{app} — {props['media.name']}" if props.get("media.name") else app
            inputs = [p["id"] for p in ports
                      if _props(p).get("node.id") == o["id"] and _props(p).get("port.direction") == "in"]
            found.append((RouteTarget(app, o["id"], label), inputs))
        return found

    def _source_port_id(self, objs: list[dict]) -> int | None:
        node_name, _, port_name = self._source.partition(":")
        nodes = {o["id"] for o in objs if o.get("type") == "PipeWire:Interface:Node"
                 and _props(o).get("node.name") == node_name}
        for o in objs:
            p = _props(o)
            if (o.get("type") == "PipeWire:Interface:Port" and p.get("node.id") in nodes
                    and p.get("port.direction") == "out" and p.get("port.name") == port_name):
                return o["id"]
        return None

    def targets(self) -> list[RouteTarget]:
        try:
            return [t for t, _ in self._streams(self._dump())]
        except (OSError, subprocess.SubprocessError, ValueError) as e:
            logger.warning("talk: PipeWire のグラフを読めません: %s", e)
            return []

    def connect(self, app: str, source_port: str) -> None:
        self.disconnect()
        with self._lock:
            self._app, self._source, self._last_error = app, source_port, ""
            self._stop.clear()
        self._sync()
        self._thread = threading.Thread(target=self._watch, name="talk-route", daemon=True)
        self._thread.start()

    def _watch(self) -> None:
        # つながっている間は間隔を伸ばす。pw-dump はグラフ全体の JSON で、1 時間の会議なら毎秒 3600 回になる
        while not self._stop.wait(self._poll_sec * (CONNECTED_POLL_FACTOR if self._connected else 1)):
            try:
                self._sync()
            except Exception as e:  # 想定外のグラフでも監視は止めない
                logger.warning("talk: 経路の同期に失敗しました: %s", e)
                self._connected = False

    def _warn_once(self, msg: str) -> None:
        """毎秒の再試行で同じ失敗を繰り返しログに出さない（メッセージが変わったときだけ出す）"""
        if msg != self._last_error:
            self._last_error = msg
            logger.warning("%s", msg)

    def _sync(self) -> None:
        """選んだアプリの録音ストリームのうち、まだつないでいない入力ポートにつなぐ"""
        with self._lock:
            app = self._app
        if not app:
            return
        # pw-dump はロックの外で走らせる。握ったままだと status() と disconnect() が最長 5 秒待たされる
        try:
            objs = self._dump()
        except (OSError, subprocess.SubprocessError, ValueError) as e:
            with self._lock:
                self._warn_once(f"talk: PipeWire のグラフを読めません: {e}")
                self._connected = False
            return
        with self._lock:
            if self._app != app:
                return  # dump の間に disconnect された
            src = self._source_port_id(objs)
            links = {((o.get("info") or {}).get("output-port-id"), (o.get("info") or {}).get("input-port-id"))
                     for o in objs if o.get("type") == "PipeWire:Interface:Link"}
            inputs = [i for t, ports in self._streams(objs) if t.app == self._app for i in ports]
            connected = failed = False
            for inp in inputs if src is not None else []:
                if (src, inp) in links:
                    connected = True
                    continue
                try:
                    self._runner(["pw-link", str(src), str(inp)])
                except (OSError, subprocess.SubprocessError) as e:
                    self._warn_once(f"talk: {self._app} につなげません: {e}")
                    failed = True
                    continue
                self._linked.add((src, inp))
                connected = True
            self._connected = connected
            if not failed:
                self._last_error = ""

    def disconnect(self) -> None:
        self._stop.set()
        thread, self._thread = self._thread, None
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=5)
        with self._lock:
            for out, inp in self._linked:
                try:
                    self._runner(["pw-link", "-d", str(out), str(inp)])
                except (OSError, subprocess.SubprocessError) as e:
                    logger.debug("talk: リンクを外せません (%s -> %s): %s", out, inp, e)
            self._linked.clear()
            self._app, self._source, self._connected = "", "", False

    def status(self) -> dict:
        return {"app": self._app, "connected": self._connected}

    def make_sink(self, app: str) -> Any:
        from shadow_clerk._daemon_tts_pipewire import PwCatSink
        return PwCatSink()


# Windows の PortAudio は同じデバイスをホスト API ごとに列挙し、MME では名前が 31 文字で切れる。
# 候補はサウンド設定と同じ名前で一度ずつ並ぶ WASAPI に絞る
WINDOWS_HOSTAPI = "Windows WASAPI"


def pick_output_devices(devices: list[dict], hostapis: list[dict], platform: str = sys.platform) -> list[dict]:
    outs = [d for d in devices if d["max_output_channels"] > 0]
    if platform != "win32":
        return outs
    wasapi = [d for d in outs if hostapis[d["hostapi"]]["name"] == WINDOWS_HOSTAPI]
    return wasapi or outs


def _output_devices() -> list[dict]:
    import sounddevice as sd
    return pick_output_devices(list(sd.query_devices()), list(sd.query_hostapis()))


class DeviceRoute:
    """macOS / Windows: 会議アプリがマイクとして使う出力デバイスに鳴らす。届ける先（app）はデバイス名"""

    def __init__(self, devices: Callable[[], list[dict]] = _output_devices) -> None:
        self._devices = devices
        self._app = ""
        self._connected = False

    def available(self) -> bool:
        return True

    def targets(self) -> list[RouteTarget]:
        try:
            devs = self._devices()
        except Exception as e:  # PortAudio が初期化できない環境でも候補なしで返す
            logger.warning("talk: 出力デバイスを読めません: %s", e)
            return []
        return [RouteTarget(str(d["name"]), i, str(d["name"])) for i, d in enumerate(devs)]

    def connect(self, app: str, source_port: str) -> None:
        self._app = app
        self._connected = any(t.app == app for t in self.targets())
        if not self._connected:
            logger.warning("talk: 届ける先のデバイス %r が見つかりません", app)

    def disconnect(self) -> None:
        self._app, self._connected = "", False

    def status(self) -> dict:
        return {"app": self._app, "connected": self._connected}

    def make_sink(self, app: str) -> Any:
        return DeviceSink(app)


class DeviceSink:
    """届ける先のデバイスと、自分が聞く出力（talk_output_devices、空ならデフォルト出力）の両方に鳴らす"""

    def __init__(self, device: str, play_factory: Callable[[list[str], bool], Callable[..., None]] | None = None,
                 config_loader: Callable[[], dict] | None = None) -> None:
        from shadow_clerk._daemon_config import load_config
        from shadow_clerk._daemon_tts import play_on_devices
        self._device = device
        self._play_factory = play_factory or play_on_devices
        self._config_loader = config_loader or load_config

    def start(self) -> str:
        return self._device

    def play(self, pcm: np.ndarray, sr: int, should_stop: Callable[[], bool]) -> None:
        own = [n for n in self._config_loader().get("talk_output_devices") or [] if n != self._device]
        self._play_factory([self._device, *own], not own)(pcm, sr, should_stop)

    def stop(self) -> None:
        pass  # 再生は文ごとに開いて閉じる。止めるのは player の should_stop


def make_route() -> TalkRoute:
    if sys.platform.startswith("linux"):
        route = PipeWireRoute()
        if route.available():
            return route
    if sys.platform in ("darwin", "win32"):
        return DeviceRoute()
    return NullRoute()
