"""日本語 ASR に parakeet-ja を選んだときの Transcriber の振る舞い

実行: uv run python tests/test_transcriber_parakeet.py
モデルは読まない（sherpa-onnx の認識器と faster-whisper を偽物に差し替える）。
"""
from __future__ import annotations
import os
import shutil
import sys
import tempfile
import types

# **import より前に差し替えること。** CONFIG_FILE は import 時に DATA_DIR から決まる
DATA = tempfile.mkdtemp(prefix="shadow-clerk-parakeet-")
os.environ["SHADOW_CLERK_DATA_DIR"] = DATA

import numpy as np  # noqa: E402
import yaml  # noqa: E402
from shadow_clerk import CONFIG_FILE  # noqa: E402
from shadow_clerk import _daemon_transcriber as tr  # noqa: E402

results: list[bool] = []


def check(label: str, ok: bool, detail: str = "") -> None:
    print(f"[{'PASS' if ok else 'FAIL'}] {label} {detail}")
    results.append(ok)


class _FakeStream:
    def __init__(self, rec: _FakeRecognizer) -> None:
        self.rec = rec
        self.result = types.SimpleNamespace(text="")

    def accept_waveform(self, sr: int, a: np.ndarray) -> None:
        self.rec.got = (sr, a)


class _FakeRecognizer:
    got: tuple[int, np.ndarray] | None = None

    def create_stream(self) -> _FakeStream:
        return _FakeStream(self)

    def decode_stream(self, s: _FakeStream) -> None:
        s.result.text = " 今週の予定を共有します。 "


def test_resolve() -> None:
    check("ja は parakeet-ja", tr.Transcriber(language="ja")._resolve_model_id() == ("parakeet-ja", "parakeet-ja"))
    interim = tr.Transcriber(language="ja", ja_asr_config_key="interim_japanese_asr_model")
    check("中間は自分のキーを見る", interim._resolve_model_id()[0] == "reazonspeech-k2")
    check("en は Whisper のまま", tr.Transcriber(language="en")._resolve_model_id() == ("whisper", "small"))


def test_load_and_transcribe() -> None:
    rec = _FakeRecognizer()
    tr._prepare_sherpa_onnx = lambda: None
    tr._load_parakeet_ja = lambda device: rec
    t = tr.Transcriber(language="ja")
    text = t.transcribe(np.array([0, 16384, -32768], dtype=np.int16))
    check("parakeet-ja で読み込む", t._backend == "parakeet-ja", t._backend)
    check("前後の空白を落とす", text == "今週の予定を共有します。", repr(text))
    sr, a = rec.got
    check("16kHz の float32 [-1, 1] で渡す", sr == 16000 and a.dtype == np.float32
          and np.allclose(a, [0, 0.5, -1]), repr((sr, a)))


def test_fallback() -> None:
    def missing() -> None:
        raise ImportError("No module named 'sherpa_onnx'")
    tr._prepare_sherpa_onnx = missing
    sys.modules["faster_whisper"] = types.SimpleNamespace(WhisperModel=lambda *a, **k: object())
    t = tr.Transcriber(language="ja")
    t.load_model()
    check("sherpa-onnx が無ければ Whisper に戻る", (t._backend, t._loaded_model_id) == ("whisper", "small"),
          repr((t._backend, t._loaded_model_id)))

    def unreachable(_device: str) -> None:
        raise RuntimeError("could not download the model")
    tr._prepare_sherpa_onnx, tr._load_parakeet_ja = lambda: None, unreachable
    t = tr.Transcriber(language="ja")
    t.load_model()
    check("モデルを取得できなくても Whisper に戻る", t._backend == "whisper", t._backend)


if __name__ == "__main__":
    with open(CONFIG_FILE, "w", encoding="utf-8") as f:
        yaml.dump({"japanese_asr_model": "parakeet-ja", "interim_japanese_asr_model": "reazonspeech-k2"}, f)
    test_resolve()
    test_load_and_transcribe()
    test_fallback()
    shutil.rmtree(DATA, ignore_errors=True)
    sys.exit(0 if all(results) else 1)
