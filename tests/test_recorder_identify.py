"""録音中の声紋照合（会議内クラスタ → 表示ラベル）のテスト"""
from __future__ import annotations

import json
import logging
import os
import tempfile
import threading
from collections.abc import Iterator

import numpy as np
import pytest

# ユーザーの config.yaml に左右されないよう空のデータディレクトリを使う
os.environ["SHADOW_CLERK_DATA_DIR"] = tempfile.mkdtemp(prefix="shadow-clerk-identify-")

import shadow_clerk._daemon_recorder_transcribe as rec_mod  # noqa: E402
import shadow_clerk._daemon_voiceprint_clusters as cluster_mod  # noqa: E402
import shadow_clerk._daemon_voiceprint_match as match_mod  # noqa: E402
import shadow_clerk._daemon_voiceprint_store as store_mod  # noqa: E402
from shadow_clerk._daemon_recorder_transcribe import _RecorderTranscribeMixin  # noqa: E402
from shadow_clerk._daemon_speaker_diarization import Identification  # noqa: E402
from shadow_clerk._daemon_voice_sidecar import read_voices  # noqa: E402
from shadow_clerk._daemon_voiceprint_store import VoiceprintStore  # noqa: E402
from shadow_clerk.domain import TranscriptLine  # noqa: E402
from shadow_clerk.domain.voiceprint import PersonName, VoiceEntry, VoiceSample  # noqa: E402

D = 256
MTG = "transcript-202610231000.txt"


def _basis(i: int) -> np.ndarray:
    v = np.zeros(D, dtype=np.float32)
    v[i] = 1.0
    return v


def _near_alice() -> np.ndarray:
    return (0.8 * _basis(0) + 0.6 * _basis(100)).astype(np.float32)


class _Diarizer:
    """決まった埋め込みを返す。verdict を差し替えなければ毎回 相手A"""

    def __init__(self) -> None:
        self.clusters: dict[str, list[np.ndarray]] = {}
        self.verdict = Identification("相手A", _near_alice())

    def bind_output(self, path: str) -> None:
        pass

    def identify_speaker(self, segment: np.ndarray) -> Identification:
        if self.verdict.sample:
            self.clusters.setdefault(self.verdict.label, []).append(self.verdict.embedding)
        return self.verdict

    def cluster_embeddings(self, label: str) -> list[np.ndarray]:
        return list(self.clusters.get(label, []))


class _Talk:
    active = False
    uses_glossary = True

    def is_suppressed(self, source: str) -> bool:
        return False

    def is_echo(self, *a: object) -> bool:
        return False

    def on_self_line(self, line: TranscriptLine) -> None:
        pass

    def on_other_line(self, line: TranscriptLine) -> None:
        pass


class _Rec(_RecorderTranscribeMixin):
    def __init__(self, out_dir: str) -> None:
        self.mute_mic = self.mute_monitor = False
        self._explicit_output = True
        self.output_path = os.path.join(out_dir, MTG)
        self.transcript_lock = threading.Lock()
        self.transcriber = type("_T", (), {"language": "ja", "transcribe": staticmethod(lambda seg: "これはテストです")})()
        self.word_replacer = type("_W", (), {"apply": staticmethod(lambda text, lang: text)})()
        self.talk = _Talk()
        self.pronounce = type("_P", (), {"offer": staticmethod(lambda *a: None)})()
        self.kana_hint = type("_K", (), {"annotate": staticmethod(lambda text, *a: text)})()
        self.diarizer = _Diarizer()
        self.voiceprints = VoiceprintStore(os.path.join(out_dir, "voiceprints.json"))
        self._voiceprint_warned_path = None

    def say(self, n: int = 1) -> None:
        for i in range(n):
            self._process_transcribe_item(np.zeros(32000, dtype=np.float32), f"2026-10-23 10:00:0{i}", 0.0,
                                          "monitor", False, {"mic": "自分", "monitor": "相手"}, None)

    def labels(self) -> list[str | None]:
        with open(self.output_path, encoding="utf-8") as f:
            return [TranscriptLine.parse(ln).speaker_label for ln in f if ln.strip()]


def _config(**over: object) -> dict:
    return {"speaker_diarization": True, "speaker_enrollment": True, **over}


@pytest.fixture
def cfg(monkeypatch) -> Iterator[dict]:
    c = _config()
    for mod in (rec_mod, match_mod, store_mod, cluster_mod):
        monkeypatch.setattr(mod, "load_config", lambda: c)
    yield c


@pytest.fixture
def rec(tmp_path, cfg) -> _Rec:
    r = _Rec(str(tmp_path))
    r.voiceprints.add({PersonName("alice"): [VoiceSample(_basis(0), f"2026-10-01 10:00:0{i}", "t.txt")
                                             for i in range(3)],
                       PersonName("bob"): [VoiceSample(_basis(1), "2026-10-01 10:00:09", "t.txt")]})
    with open(os.path.join(str(tmp_path), "transcript-202610231000.attendees.json"), "w", encoding="utf-8") as f:
        json.dump({"attendees": ["alice"]}, f)
    return r


def test_recorder_writes_display_label_and_cluster(rec) -> None:
    rec.say(3)
    assert rec.labels() == ["相手A", "alice", "alice"]
    v = read_voices(rec.output_path)
    assert [(e.label, e.cluster, e.auto) for e in v] == [("相手A", "相手A", False), ("alice", "相手A", True),
                                                        ("alice", "相手A", True)]


def test_broken_store_falls_back_to_cluster_label(rec, caplog) -> None:
    with open(rec.voiceprints.path, "w", encoding="utf-8") as f:
        f.write("{broken")
    with caplog.at_level(logging.WARNING, logger="shadow-clerk"):
        rec.say(3)
    assert rec.labels() == ["相手A"] * 3
    assert [(e.label, e.cluster, e.auto) for e in read_voices(rec.output_path)] == [("相手A", "相手A", False)] * 3
    assert len([r for r in caplog.records if r.levelno == logging.WARNING]) == 1


def test_enrollment_off_no_identification(rec, cfg) -> None:
    cfg["speaker_enrollment"] = False
    rec.say(3)
    assert rec.labels() == ["相手A"] * 3
    assert read_voices(rec.output_path) == []


def test_diarization_off_no_identification(rec, cfg) -> None:
    cfg["speaker_diarization"] = False
    rec.say(2)
    assert rec.labels() == [None, None]


def test_truncated_sidecar_still_writes_remote_lines(rec, monkeypatch) -> None:
    """行末の多バイト文字が切れたサイドカーでも bind_output が通り、相手側の行が書ける"""
    from shadow_clerk._daemon_speaker_diarization import SpeakerDiarizer
    from shadow_clerk._daemon_voice_sidecar import voices_path
    with open(voices_path(rec.output_path), "wb") as f:
        f.write('{"ts": "2026-10-23 09:00:00", "label": "相'.encode("utf-8")[:-1])
    d = SpeakerDiarizer()
    monkeypatch.setattr(d, "extract_embedding", lambda a: _near_alice())
    monkeypatch.setattr(d, "_threshold", lambda: 0.7)
    monkeypatch.setattr(d, "_min_sec", lambda: 1.0)
    rec.diarizer = d
    rec.say(1)
    assert rec.labels() == ["相手A"]


def test_match_error_falls_back_to_cluster_label(rec, monkeypatch) -> None:
    def boom(label: str) -> list[np.ndarray]:
        raise RuntimeError("boom")
    monkeypatch.setattr(rec.diarizer, "cluster_embeddings", boom)
    rec.say(2)
    assert rec.labels() == ["相手A", "相手A"]
    assert [(e.label, e.cluster, e.auto) for e in read_voices(rec.output_path)] == [("相手A", "相手A", False)] * 2


def _say_mixed(rec: _Rec, a: np.ndarray, b: np.ndarray) -> VoiceEntry | None:
    """相手A の声が a、相手B の声が b のとき、2 人に似た発話を 1 つ書く"""
    rec.diarizer.clusters = {"相手A": [a] * 3, "相手B": [b] * 3}
    rec.diarizer.verdict = Identification("相手A", _near_alice(), sample=False, second="相手B")
    rec.say()
    return next(iter(read_voices(rec.output_path)), None)


def test_mixed_line_shows_both(rec) -> None:
    v = _say_mixed(rec, _basis(50), _basis(51))
    assert rec.labels() == ["相手A or 相手B?"]
    assert v is not None and (v.label, v.cluster, v.mixed, v.sample, v.auto) == (
        "相手A or 相手B?", "相手A", ("相手A", "相手B"), False, False)


def test_mixed_line_shows_known_name(rec) -> None:
    v = _say_mixed(rec, _near_alice(), _basis(51))
    assert rec.labels() == ["alice or 相手B?"]
    assert v is not None and (v.mixed, v.sample, v.auto) == (("相手A", "相手B"), False, True)


def test_mixed_clusters_of_one_person(rec) -> None:
    """1 人が 2 つのラベルに割れているだけなら、その人の行にする"""
    v = _say_mixed(rec, _near_alice(), _basis(0))
    assert rec.labels() == ["alice"]
    assert v is not None and (v.label, v.mixed, v.sample, v.auto) == ("alice", None, False, True)


def test_weak_line_keeps_plain_label(rec) -> None:
    rec.diarizer.verdict = Identification("相手A", _near_alice(), sample=False)
    rec.say()
    assert rec.labels() == ["相手A"]
    assert [(e.label, e.sample, e.mixed) for e in read_voices(rec.output_path)] == [("相手A", False, None)]


def test_mixed_label_without_enrollment(rec, cfg) -> None:
    cfg["speaker_enrollment"] = False
    assert _say_mixed(rec, _near_alice(), _basis(51)) is None
    assert rec.labels() == ["相手A or 相手B?"]
