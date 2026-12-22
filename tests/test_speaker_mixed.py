"""「A or B?」と見本にしない行（sample: false）の名前付けのテスト（fixture は test_speaker_api と共有）"""
from __future__ import annotations

from test_speaker_api import MTG, TR, _H, _p, _read, _vec, isolated, meeting  # noqa: F401
from test_speaker_undo import A1, B1, _assign, _keys, _rec_id, _undo
from shadow_clerk._daemon_naming_history import read_history, split_history
from shadow_clerk._daemon_speaker_naming import rename_label, summarize_labels
from shadow_clerk._daemon_speaker_roster import build_roster
from shadow_clerk._daemon_voice_sidecar import append_voice, read_voices
from shadow_clerk._daemon_voiceprint_store import VoiceprintStore
from shadow_clerk.domain.naming_history import NamingRecord

M1, W1 = "2026-10-09 10:03:00", "2026-10-09 10:04:00"


def _add(ts: str, label: str, seed: int, *, sample: bool = False, auto: bool = False,
         mixed: tuple[str, str] | None = None) -> None:
    for f, text in ((MTG, "追加の行"), (TR, "added")):
        with open(_p(f), "a", encoding="utf-8") as fp:
            fp.write(f"[{ts}] [{label}] {text}\n")
    append_voice(_p(MTG), ts, label, _vec(seed), 5.0, cluster="相手A", auto=auto, sample=sample, mixed=mixed)


def _add_mixed() -> None:
    _add(M1, "相手A or 相手B?", 40, mixed=("相手A", "相手B"))


def _label(ts: str, name: str = MTG) -> str:
    return next(ln for ln in _read(name).splitlines() if ln.startswith(f"[{ts}]")).split("] [")[1].split("]")[0]


def _assign_line(ts: str, label: str, name: str) -> dict:
    h = _H({"file": MTG, "lines": [{"ts": ts, "label": label}], "name": name})
    h._assign_lines()
    assert h.sent["status"] == "ok", h.sent
    return h.sent


def test_summary_and_roster_skip_mixed_labels() -> None:
    lines = ["[2026-10-09 10:00:01] [相手A] あ\n", "[2026-10-09 10:00:02] [alice or 相手B?] い\n"]
    assert [s.label for s in summarize_labels(lines)] == ["相手A"]
    assert [e.label for e in build_roster(lines, {}, "")] == ["相手A"]


def test_rename_label_replaces_both_candidates_at_once() -> None:
    names = {"相手A": "bob", "bob": "carol"}
    assert rename_label("相手A", names) == "bob"
    assert rename_label("相手A or bob?", names) == "bob or carol?"
    assert rename_label("alice or 相手B?", {"alice?": "bob"}) == "bob or 相手B?"
    assert rename_label("相手C", names) is None and rename_label("相手C or 相手D?", names) is None


def test_unsampled_rows_are_not_enrolled_by_naming() -> None:
    _add(W1, "相手A", 41)
    r = _assign({"相手A": "alice"})
    assert _label(W1) == "alice" and r["enrolled"] == {"alice": 1}
    assert _keys("alice") == {(MTG, A1)}


def test_unsampled_rows_are_not_enrolled_by_confirm() -> None:
    _add(W1, "alice", 41, auto=True)
    _assign({"alice": {"name": "alice", "confirm": True}})
    assert VoiceprintStore().people() == {}


def test_unsampled_rows_are_not_enrolled_by_line() -> None:
    _add_mixed()
    _assign_line(M1, "相手A or 相手B?", "alice")
    assert _label(M1) == "alice" and VoiceprintStore().people() == {}


def test_speakers_api_does_not_count_unsampled_rows() -> None:
    _add(W1, "alice", 41, auto=True)
    _add("2026-10-09 10:04:01", "alice", 42, sample=True, auto=True)
    h = _H(path=f"/api/speakers?file={MTG}")
    h._serve_speakers()
    row = next(x for x in h.sent["labels"] if x["label"] == "alice")
    assert (row["count"], row["samples"], row["auto"]) == (2, 1, 1)


def test_naming_updates_mixed_candidates() -> None:
    _add_mixed()
    r = _assign({"相手A": "alice"})
    assert r["renamed"] == 2 and r["enrolled"] == {"alice": 1}
    assert _label(M1) == _label(M1, TR) == "alice or 相手B?"
    assert next(v.label for v in read_voices(_p(MTG)) if v.timestamp == M1) == "alice or 相手B?"


def test_undo_restores_mixed_candidates_in_any_order() -> None:
    _add_mixed()
    _assign({"相手A": "alice"})
    _assign({"相手B": "bob"})
    assert _label(M1) == "alice or bob?"
    assert _undo(_rec_id("相手A"))["status"] == "ok"
    assert _label(M1) == "相手A or bob?" and _label(A1) == "相手A" and _label(B1) == "bob"
    assert _undo(_rec_id("相手B"))["status"] == "ok"
    assert _label(M1) == _label(M1, TR) == "相手A or 相手B?"
    assert next(v.label for v in read_voices(_p(MTG)) if v.timestamp == M1) == "相手A or 相手B?"


def test_undo_when_both_candidates_got_the_same_name() -> None:
    _add_mixed()
    _assign({"相手A": "alice", "相手B": "alice"})
    assert _label(M1) == "alice or alice?"
    _undo(_rec_id("相手A"))
    _undo(_rec_id("相手B"))
    assert _label(M1) == "相手A or 相手B?"


def test_undo_keeps_mixed_row_reassigned_by_hand() -> None:
    _add_mixed()
    _assign({"相手A": "alice"})
    _assign_line(M1, "alice or 相手B?", "carol")
    _undo(_rec_id("相手A"))
    assert _label(M1) == "carol" and _label(A1) == "相手A"


def test_split_history_moves_mixed(tmp_path) -> None:
    src, dst = str(tmp_path / "transcript-20261009.txt"), str(tmp_path / "transcript-202610091003.txt")
    from shadow_clerk._daemon_naming_history import append_history
    append_history(src, [NamingRecord.new("相手A", "alice", True, [], [], [], mixed=[A1, M1])])
    assert split_history(src, dst, "2026-10-09 10:03:00", "2026-10-09 10:59:59") == 1
    assert [r.mixed for r in read_history(src)] == [(A1,)] and [r.mixed for r in read_history(dst)] == [(M1,)]


def test_old_history_without_mixed_parses() -> None:
    import json
    d = json.loads(NamingRecord.new("相手A", "alice", True, [A1], [], []).to_json_line())
    d.pop("mixed", None)
    r = NamingRecord.parse(json.dumps(d))
    assert r is not None and r.lines == (A1,) and r.mixed == ()


def test_deleting_a_person_removes_mixed_rows_of_that_person() -> None:
    """人を消したら、その人が候補の行の埋め込みも残さない"""
    _add_mixed()
    _add(W1, "相手B or 相手C?", 41, mixed=("相手B", "相手C"))
    _assign({"相手A": "alice"})
    h = _H({"name": "alice"})
    h._delete_voiceprint()
    assert h.sent["status"] == "ok", h.sent
    assert [v.label for v in read_voices(_p(MTG))] == ["相手B", "相手C", "相手B or 相手C?"]


def test_deleting_a_person_removes_their_tentative_rows() -> None:
    """人を消したら、確認していない「alice?」の行の埋め込みも残さない"""
    _add(W1, "alice?", 41, sample=True, auto=True)
    _add(M1, "bob?", 42, sample=True, auto=True)
    _assign({"相手A": "alice"})
    h = _H({"name": "alice"})
    h._delete_voiceprint()
    assert h.sent["status"] == "ok", h.sent
    assert [v.label for v in read_voices(_p(MTG))] == ["相手B", "相手C", "bob?"]


def test_history_counts_mixed_lines_like_the_save_message() -> None:
    _add_mixed()
    renamed = _assign({"相手A": "alice"})["renamed"]
    h = _H(path=f"/api/speakers?file={MTG}")
    h._serve_speakers()
    assert [r["lines"] for r in h.sent["history"]] == [renamed] == [2]


def test_lines_first_then_label_renames_both() -> None:
    """画面の「この話者の行を全部」の順: 混合行を行単位で先に替えてから、ラベルに名前を付ける"""
    _add_mixed()
    _assign_line(M1, "相手A or 相手B?", "alice")
    _assign({"相手A": "alice"})
    assert _label(M1) == _label(A1) == _label(M1, TR) == "alice"
