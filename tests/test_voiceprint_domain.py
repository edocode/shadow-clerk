"""声紋まわりの値オブジェクトのテスト"""
from __future__ import annotations

import numpy as np
import pytest

from shadow_clerk.domain.voiceprint import (
    PersonName, SampleStatus, VoiceEntry, VoiceSample, decode_embedding, encode_embedding, mixed_label, mixed_parts,
    replace_mixed_part, tentative_name,
)


def _vec(seed: int) -> np.ndarray:
    v = np.random.default_rng(seed).normal(size=256).astype(np.float32)
    return v / np.linalg.norm(v)


def test_embedding_roundtrip_keeps_direction() -> None:
    v = _vec(1)
    back = decode_embedding(encode_embedding(v))
    assert back.dtype == np.float32
    assert float(back @ v) > 0.999


@pytest.mark.parametrize("bad", ["", "@@@", "AAA=", encode_embedding(np.zeros(256))])
def test_decode_rejects_broken(bad: str) -> None:
    with pytest.raises(ValueError):
        decode_embedding(bad)


def test_person_name_strips() -> None:
    assert PersonName("  太郎 ").value == "太郎"


def test_person_name_is_hashable_and_equal_by_value() -> None:
    assert {PersonName("太郎"): 1}[PersonName("太郎")] == 1


@pytest.mark.parametrize("bad", ["", "   ", "[太郎]", "太]郎", "自分", "相手", "相手A", "相手方",
                                 "Claude", "a\nb", "x" * 51, "bob?", " bob? ", "alice or bob"])
def test_person_name_rejects(bad: str) -> None:
    with pytest.raises(ValueError):
        PersonName(bad)


def test_voice_sample_dict_roundtrip() -> None:
    s = VoiceSample(_vec(2), "2026-10-09 10:00:00", "transcript-202610091000.txt")
    back = VoiceSample.from_dict(s.to_dict())
    assert back.recorded_at == s.recorded_at and back.source == s.source
    assert float(back.embedding @ s.embedding) > 0.999


def test_voice_entry_line_roundtrip() -> None:
    e = VoiceEntry("2026-10-09 10:00:00", "相手A", _vec(3))
    line = e.to_json_line()
    assert line.endswith("\n")
    back = VoiceEntry.parse(line)
    assert back is not None
    assert (back.timestamp, back.label) == (e.timestamp, e.label)
    assert float(back.embedding @ e.embedding) > 0.999


@pytest.mark.parametrize("bad", ["", "{", "[]", '{"ts": "x", "label": "相手A"}',
                                 '{"ts": "x", "label": "相手A", "emb": "@@"}'])
def test_voice_entry_parse_broken_is_none(bad: str) -> None:
    assert VoiceEntry.parse(bad) is None


def test_voice_entry_roundtrip_with_duration() -> None:
    e = VoiceEntry("2026-10-09 10:00:01", "相手A", _vec(1), duration=3.5, no_enroll=True)
    back = VoiceEntry.parse(e.to_json_line())
    assert back is not None and back.duration == 3.5 and back.no_enroll is True


def test_voice_entry_legacy_line() -> None:
    line = VoiceEntry("2026-10-09 10:00:01", "相手A", _vec(1)).to_json_line()
    assert '"dur"' not in line and '"noenroll"' not in line
    back = VoiceEntry.parse(line)
    assert back is not None and back.duration is None and back.no_enroll is False


def test_voice_sample_status_roundtrip() -> None:
    s = VoiceSample(_vec(1), "t", "src", SampleStatus.OUTLIER)
    assert VoiceSample.from_dict(s.to_dict()).status is SampleStatus.OUTLIER
    n = VoiceSample(_vec(1), "t", "src")
    assert "status" not in n.to_dict()
    assert VoiceSample.from_dict(n.to_dict()).status is SampleStatus.NORMAL
    assert n.key == ("src", "t")


def test_voice_sample_unknown_status_falls_back_to_normal() -> None:
    d = {**VoiceSample(_vec(1), "t", "src").to_dict(), "status": "bogus"}
    assert VoiceSample.from_dict(d).status is SampleStatus.NORMAL


def test_mixed_label_roundtrip() -> None:
    assert mixed_label("alice?", "相手B") == "alice or 相手B?"
    assert mixed_parts("alice or 相手B?") == ("alice", "相手B")


@pytest.mark.parametrize("label", ["alice?", "alice or bob", "相手?", " or bob?", "alice or ?", "a or b or c?"])
def test_not_a_mixed_label(label: str) -> None:
    assert mixed_parts(label) is None


def test_mixed_label_is_not_a_tentative_name() -> None:
    assert tentative_name("alice or bob?") is None
    assert tentative_name("alice?") == "alice"


def test_replace_mixed_part() -> None:
    assert replace_mixed_part("相手A or 相手B?", "相手B", "bob") == "相手A or bob?"
    assert replace_mixed_part("alice or 相手B?", "alice?", "bob") == "bob or 相手B?"
    assert replace_mixed_part("alice or alice?", "alice", "相手A") == "相手A or alice?"
    assert replace_mixed_part("相手A or 相手B?", "相手C", "bob") is None
    assert replace_mixed_part("相手A", "相手A", "bob") is None


def test_voice_entry_sample_and_mixed() -> None:
    e = VoiceEntry("2026-10-09 10:00:00", "相手A or 相手B?", _vec(1), 5.0, cluster="相手A", sample=False,
                   mixed=("相手A", "相手B"))
    back = VoiceEntry.parse(e.to_json_line())
    assert back is not None and back.sample is False and back.mixed == ("相手A", "相手B")


def test_voice_entry_without_sample_is_a_sample() -> None:
    plain = VoiceEntry("2026-10-09 10:00:00", "相手A", _vec(1)).to_json_line()
    assert "sample" not in plain and "mixed" not in plain
    old = VoiceEntry.parse(plain)
    assert old is not None and old.sample is True and old.mixed is None


@pytest.mark.parametrize("bad", ['"相手A"', '["相手A"]', "[1, 2]", "null"])
def test_voice_entry_broken_mixed_is_ignored(bad: str) -> None:
    line = VoiceEntry("2026-10-09 10:00:00", "相手A", _vec(1)).to_json_line().rstrip()[:-1] + f', "mixed": {bad}}}'
    back = VoiceEntry.parse(line)
    assert back is not None and back.mixed is None
