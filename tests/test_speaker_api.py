"""名前付け・声紋 API のテスト（daemon・音声デバイス不要）"""
from __future__ import annotations

import io
import json
import os
import sys
import shutil
import tempfile
import threading

# **import より前に差し替えること。** DATA_DIR / CONFIG_FILE / VOICEPRINTS_FILE は import 時に決まる
DATA = tempfile.mkdtemp(prefix="shadow-clerk-speakers-")
os.environ["SHADOW_CLERK_DATA_DIR"] = DATA
with open(os.path.join(DATA, "config.yaml"), "w", encoding="utf-8") as _f:
    _f.write("speaker_enrollment: true\n")

import numpy as np  # noqa: E402

from shadow_clerk.domain import TranscriptRewriteJournal  # noqa: E402
import pytest  # noqa: E402

from shadow_clerk.i18n import t  # noqa: E402
from shadow_clerk._daemon_dashboard_ops import _DashboardHandlerOps  # noqa: E402
from shadow_clerk._daemon_dashboard_ops_meeting import _DashboardHandlerMeetingOps  # noqa: E402
from shadow_clerk._daemon_dashboard_ops_config import _DashboardHandlerConfigOps  # noqa: E402
from shadow_clerk._daemon_dashboard_ops_speakers import _DashboardHandlerSpeakerOps  # noqa: E402
from shadow_clerk._daemon_voice_sidecar import append_voice, read_voices  # noqa: E402
from shadow_clerk._daemon_speaker_names import SpeakerNameBook  # noqa: E402
from shadow_clerk._daemon_voiceprint_store import VoiceprintStore  # noqa: E402

MTG = "transcript-202610091000@週次定例.txt"
TR = "transcript-202610091000@週次定例-en.txt"
LINES = [
    "--- 会議開始 2026-10-09 10:00 ---\n",
    "[2026-10-09 10:00:01] [相手A] 来週のリリースの件ですが\n",
    "[2026-10-09 10:00:02] [相手B] 資料は共有済みです\n",
    "[2026-10-09 10:00:03] [相手C] それでお願いします\n",
    "[2026-10-09 10:00:04] [自分] 了解です\n",
]


class _Rec:
    def __init__(self, active: str = "") -> None:
        self._output_dir = DATA
        self.output_path = _p(active) if active else ""
        self.transcript_lock = threading.Lock()
        self.rewrite_journal = TranscriptRewriteJournal()
        self.translating: set[str] = set()

    def is_translating(self, path: str) -> bool:
        return os.path.abspath(path) in self.translating


class _H(_DashboardHandlerSpeakerOps, _DashboardHandlerMeetingOps, _DashboardHandlerConfigOps, _DashboardHandlerOps):
    def __init__(self, body: object = None, path: str = "/", rec: _Rec | None = None) -> None:
        raw = json.dumps(body if body is not None else {}).encode("utf-8")
        self.client_address = ("127.0.0.1", 1)
        self.headers = {"Content-Length": str(len(raw))}
        self.rfile = io.BytesIO(raw)
        self.path = path
        self.recorder = rec or _Rec()
        self.file_watcher = None
        self.sent: dict = {}

    def _send_json(self, d: dict) -> None:
        self.sent = d

    def send_error(self, code: int) -> None:
        self.sent = {"http_error": code}

    def _trigger_auto_jobs_for_meetings(self, meeting_paths: list[str], *, is_new: bool) -> None:
        pass


def _vec(seed: int) -> np.ndarray:
    v = np.random.default_rng(seed).normal(size=256).astype(np.float32)
    return v / np.linalg.norm(v)


def _p(name: str) -> str:
    """記録のファイルはその回のフォルダ（区分 / 会議名）、それ以外はデータフォルダ直下"""
    from shadow_clerk._transcript_layout import TranscriptLayout
    return TranscriptLayout(DATA).path(name) or os.path.join(DATA, name)


@pytest.fixture(autouse=True)
def isolated(monkeypatch: pytest.MonkeyPatch) -> None:
    """他のテストが先に shadow_clerk を import 済みでも、実 DATA_DIR / config に触れない"""
    import shadow_clerk._daemon_dashboard_ops_speakers as speakers_mod
    import shadow_clerk._daemon_voiceprint_store as store_mod
    import shadow_clerk._daemon_speaker_names as names_mod
    monkeypatch.setattr(store_mod, "VOICEPRINTS_FILE", _p("voiceprints.json"))
    monkeypatch.setattr(names_mod, "SPEAKER_NAMES_FILE", _p("speaker_names.json"))
    for mod in (speakers_mod, store_mod, sys.modules["shadow_clerk._daemon_dashboard_ops_meeting"]):
        monkeypatch.setattr(mod, "load_config", lambda: {"speaker_enrollment": True})
    assert os.path.dirname(VoiceprintStore().path) == DATA, "store path leaked outside the test data dir"
    assert os.path.dirname(SpeakerNameBook().path) == DATA, "name book path leaked outside the test data dir"


@pytest.fixture(autouse=True)
def meeting(isolated: None) -> None:
    for f in os.listdir(DATA):
        if f != "config.yaml":
            (shutil.rmtree if os.path.isdir(os.path.join(DATA, f)) else os.remove)(os.path.join(DATA, f))
    with open(_p(MTG), "w", encoding="utf-8") as f:
        f.writelines(LINES)
    with open(_p(TR), "w", encoding="utf-8") as f:
        f.write("[2026-10-09 10:00:01] [相手A] About next week's release\n")
    with open(_p("transcript-202610091000@週次定例.attendees.json"), "w", encoding="utf-8") as f:
        json.dump({"attendees": ["次郎", "太郎"]}, f, ensure_ascii=False)
    for i, (ts, lbl) in enumerate([("10:00:01", "相手A"), ("10:00:02", "相手B"), ("10:00:03", "相手C")]):
        append_voice(_p(MTG), f"2026-10-09 {ts}", lbl, _vec(i))


def _read(name: str) -> str:
    with open(_p(name), encoding="utf-8") as f:
        return f.read()


def test_default_store_path_is_resolved_at_call_time() -> None:
    assert VoiceprintStore().path == _p("voiceprints.json")


def test_serve_speakers() -> None:
    from shadow_clerk.domain.voiceprint import PersonName, VoiceSample
    VoiceprintStore().add({PersonName("三郎"): [VoiceSample(_vec(9), "x", "y")]})
    h = _H(path=f"/api/speakers?file={MTG}")
    h._serve_speakers()
    assert h.sent["status"] == "ok"
    assert [(x["label"], x["count"], x["samples"]) for x in h.sent["labels"]] == \
        [("相手A", 1, 1), ("相手B", 1, 1), ("相手C", 1, 1)]
    assert h.sent["suggestions"] == ["次郎", "太郎", "三郎"]
    assert h.sent["active"] is False and h.sent["enrollment"] is True


def test_serve_speakers_lists_named_and_suggests_them() -> None:
    from shadow_clerk.domain.voiceprint import PersonName, VoiceSample
    with open(_p(MTG), "a", encoding="utf-8") as f:
        f.write("[2026-10-09 10:00:05] [四郎] 追加です\n")
    VoiceprintStore().add({PersonName("三郎"): [VoiceSample(_vec(9), "x", "y")],
                           PersonName("次郎"): [VoiceSample(_vec(8), "x", "z")]})
    h = _H(path=f"/api/speakers?file={MTG}")
    h._serve_speakers()
    assert [(x["label"], x["named"]) for x in h.sent["labels"]] == \
        [("相手A", False), ("相手B", False), ("相手C", False), ("四郎", True)]
    assert h.sent["suggestions"] == ["次郎", "太郎", "四郎", "三郎"]


def test_rename_named_speaker_moves_voiceprints() -> None:
    _H({"file": MTG, "mapping": {"相手A": "太郎"}})._assign_speakers()
    assert VoiceprintStore().people() == {"太郎": 1}
    h = _H({"file": MTG, "mapping": {"太郎": "次郎"}})
    h._assign_speakers()
    assert h.sent["status"] == "ok" and h.sent["renamed"] == 1 and h.sent["enrolled"] == {"次郎": 1}
    assert "[次郎] 来週のリリースの件ですが" in _read(MTG) and "[太郎]" not in _read(MTG)
    assert "[次郎] About next week's release" in _read(TR)
    assert [e.label for e in read_voices(_p(MTG))] == ["次郎", "相手B", "相手C"]
    assert VoiceprintStore().people() == {"次郎": 1}


def test_assign_same_name_is_nothing_to_assign() -> None:
    _H({"file": MTG, "mapping": {"相手A": "太郎"}})._assign_speakers()
    before = _read(MTG)
    h = _H({"file": MTG, "mapping": {"太郎": "太郎"}})
    h._assign_speakers()
    assert h.sent == {"status": "error", "message": t("dash.speakers_nothing")}
    assert _read(MTG) == before and VoiceprintStore().people() == {"太郎": 1}


def test_serve_speakers_rejects_unknown_file() -> None:
    for f in ["", "../config.yaml", "transcript-209901011000.txt", TR]:
        h = _H(path=f"/api/speakers?file={f}")
        h._serve_speakers()
        assert h.sent["status"] == "error", f


def test_assign_many_to_one() -> None:
    h = _H({"file": MTG, "mapping": {"相手A": "太郎", "相手C": " 太郎 ", "相手B": ""}})
    h._assign_speakers()
    assert h.sent["status"] == "ok" and h.sent["renamed"] == 2 and h.sent["enrolled"] == {"太郎": 2}
    body = _read(MTG)
    assert "[太郎] 来週のリリースの件ですが" in body and "[太郎] それでお願いします" in body
    assert "[相手B] 資料は共有済みです" in body and "[自分] 了解です" in body
    assert "[太郎] About next week's release" in _read(TR)
    assert [e.label for e in read_voices(_p(MTG))] == ["太郎", "相手B", "太郎"]
    assert VoiceprintStore().people() == {"太郎": 2}
    # /api/watch の読み手が、名前の長さで動いたバイト位置を写せる
    end = len("".join(LINES).encode("utf-8"))
    assert h.recorder.rewrite_journal.remap_since(_p(MTG), 0, end) == (len(body.encode("utf-8")), 1)


def test_assign_enrolls_only_entries_still_in_transcript() -> None:
    append_voice(_p(MTG), "2026-10-09 09:00:00", "相手A", _vec(7))
    h = _H({"file": MTG, "mapping": {"相手A": "太郎"}})
    h._assign_speakers()
    assert h.sent["status"] == "ok" and h.sent["enrolled"] == {"太郎": 1}
    assert VoiceprintStore().people() == {"太郎": 1}


def test_assign_write_error_is_reported_and_retry_does_not_double_enroll(monkeypatch) -> None:
    h = _H({"file": MTG, "mapping": {"相手A": "太郎"}})

    def boom(path: str, lines: list[str]) -> None:
        raise OSError("disk full")
    with monkeypatch.context() as m:
        m.setattr(h, "_atomic_write_lines", boom)
        h._assign_speakers()
    assert h.sent["status"] == "error" and h.sent["message"] == t("dash.speakers_write_error")
    _H({"file": MTG, "mapping": {"相手A": "太郎"}})._assign_speakers()
    assert VoiceprintStore().people() == {"太郎": 1}


def test_assign_remaps_translate_offset() -> None:
    size = os.path.getsize(_p(MTG))
    with open(_p(MTG) + ".translate_offset", "w", encoding="utf-8") as f:
        f.write(str(size))
    _H({"file": MTG, "mapping": {"相手A": "太郎"}})._assign_speakers()
    with open(_p(MTG) + ".translate_offset", encoding="utf-8") as f:
        assert int(f.read()) == os.path.getsize(_p(MTG))


def test_assign_remaps_translate_offset_mid_file() -> None:
    first_two = len("".join(LINES[:2]).encode("utf-8"))
    with open(_p(MTG) + ".translate_offset", "w", encoding="utf-8") as f:
        f.write(str(first_two))
    _H({"file": MTG, "mapping": {"相手B": "次郎"}})._assign_speakers()
    with open(_p(MTG) + ".translate_offset", encoding="utf-8") as f:
        new_offset = int(f.read())
    assert new_offset == len("".join(_read(MTG).splitlines(keepends=True)[:2]).encode("utf-8"))
    assert new_offset == first_two  # 相手A の行は変わらない


def test_assign_mid_file_offset_after_renamed_line() -> None:
    first_three = len("".join(LINES[:3]).encode("utf-8"))
    with open(_p(MTG) + ".translate_offset", "w", encoding="utf-8") as f:
        f.write(str(first_three))
    _H({"file": MTG, "mapping": {"相手A": "太郎"}})._assign_speakers()
    with open(_p(MTG) + ".translate_offset", encoding="utf-8") as f:
        new_offset = int(f.read())
    assert new_offset == len("".join(_read(MTG).splitlines(keepends=True)[:3]).encode("utf-8"))
    assert new_offset != first_three


def test_assign_refused_while_translating() -> None:
    rec = _Rec()
    rec.translating.add(_p(MTG))
    h = _H({"file": MTG, "mapping": {"相手A": "太郎"}}, rec=rec)
    h._assign_speakers()
    assert h.sent == {"status": "error", "message": t("dash.speakers_translating")}
    assert _read(MTG) == "".join(LINES) and VoiceprintStore().people() == {}
    assert "[相手A]" in _read(TR)
    assert [e.label for e in read_voices(_p(MTG))] == ["相手A", "相手B", "相手C"]


def test_assign_active_daily_file_refused() -> None:
    """録音中の会議は仮登録になる（test_provisional_naming）。日次ファイルは今までどおり断る"""
    daily = "transcript-20261009.txt"
    with open(_p(daily), "w", encoding="utf-8") as f:
        f.writelines(LINES[1:])
    h = _H({"file": daily, "mapping": {"相手A": "太郎"}}, rec=_Rec(active=daily))
    h._assign_speakers()
    assert h.sent == {"status": "error", "message": t("dash.speakers_active")}
    assert _read(daily) == "".join(LINES[1:]) and VoiceprintStore().people() == {}


def test_assign_refused_while_continuously_translated() -> None:
    rec = _Rec()
    rec.translating.add(_p(MTG))  # 実機では継続ループがそのチャンクを翻訳している間、そのファイルが is_translating のレジストリに載る
    h = _H({"file": MTG, "mapping": {"相手A": "太郎"}}, rec=rec)
    h._assign_speakers()
    assert h.sent == {"status": "error", "message": t("dash.speakers_translating")}
    assert _read(MTG) == "".join(LINES) and VoiceprintStore().people() == {}
    assert [e.label for e in read_voices(_p(MTG))] == ["相手A", "相手B", "相手C"]
    g = _H(path=f"/api/speakers?file={MTG}", rec=rec)
    g._serve_speakers()
    assert g.sent["active"] is False and g.sent["translating"] is True


def test_serve_speakers_reports_translating() -> None:
    rec = _Rec()
    h = _H(path=f"/api/speakers?file={MTG}", rec=rec)
    h._serve_speakers()
    assert h.sent["translating"] is False
    rec.translating.add(_p(MTG))
    h = _H(path=f"/api/speakers?file={MTG}", rec=rec)
    h._serve_speakers()
    assert h.sent["translating"] is True


def test_assign_rejects_and_writes_nothing() -> None:
    cases = [
        ({"file": MTG, "mapping": {"相手A": "自分"}}, None),
        ({"file": MTG, "mapping": {"相手A": "[x]"}}, None),
        ({"file": MTG, "mapping": {"相手Z": "太郎"}}, None),
        ({"file": MTG, "mapping": {"相手A": 3}}, None),
        ({"file": MTG, "mapping": "相手A=太郎"}, None),
        ({"file": MTG, "mapping": {"相手A": "  "}}, None),
    ]
    for body, rec in cases:
        h = _H(body, rec=rec)
        h._assign_speakers()
        assert h.sent["status"] == "error", body
        assert _read(MTG) == "".join(LINES), body
        assert VoiceprintStore().people() == {}, body


def test_assign_with_broken_store_writes_nothing() -> None:
    with open(_p("voiceprints.json"), "w", encoding="utf-8") as f:
        f.write("{broken")
    h = _H({"file": MTG, "mapping": {"相手A": "太郎"}})
    h._assign_speakers()
    assert h.sent["status"] == "error"
    assert _read(MTG) == "".join(LINES)
    assert _read("voiceprints.json") == "{broken"


def test_assign_without_enrollment_only_renames(monkeypatch) -> None:
    import shadow_clerk._daemon_dashboard_ops_speakers as ops
    monkeypatch.setattr(ops, "load_config", lambda: {"speaker_enrollment": False})
    h = _H({"file": MTG, "mapping": {"相手A": "太郎"}})
    h._assign_speakers()
    assert h.sent["status"] == "ok" and h.sent["enrolled"] == {}
    assert "[太郎]" in _read(MTG) and VoiceprintStore().people() == {}


def test_voiceprints_list_and_delete() -> None:
    _H({"file": MTG, "mapping": {"相手A": "太郎"}})._assign_speakers()
    h = _H()
    h._serve_voiceprints()
    assert h.sent == {"status": "ok", "people": [{"name": "太郎", "count": 1}]}
    h = _H({"name": "太郎"})
    h._delete_voiceprint()
    assert h.sent == {"status": "ok", "deleted": True, "name_removed": True, "sidecar_entries_removed": 1}
    assert VoiceprintStore().people() == {}


def test_delete_voiceprint_also_removes_named_sidecar_entries() -> None:
    _H({"file": MTG, "mapping": {"相手A": "太郎"}})._assign_speakers()
    assert [e.label for e in read_voices(_p(MTG))] == ["太郎", "相手B", "相手C"]
    h = _H({"name": "太郎"})
    h._delete_voiceprint()
    assert h.sent == {"status": "ok", "deleted": True, "name_removed": True, "sidecar_entries_removed": 1}
    assert VoiceprintStore().people() == {}
    assert [e.label for e in read_voices(_p(MTG))] == ["相手B", "相手C"]


def test_delete_voiceprint_cleans_sidecars_even_if_store_has_no_person() -> None:
    _H({"file": MTG, "mapping": {"相手A": "太郎"}})._assign_speakers()
    VoiceprintStore().delete("太郎")
    h = _H({"name": "太郎"})
    h._delete_voiceprint()
    assert h.sent == {"status": "ok", "deleted": False, "name_removed": True, "sidecar_entries_removed": 1}
    assert [e.label for e in read_voices(_p(MTG))] == ["相手B", "相手C"]


MTG2 = "transcript-202610101000@別件.txt"


def _second_meeting() -> None:
    with open(_p(MTG2), "w", encoding="utf-8") as f:
        f.write("--- 会議開始 2026-10-10 10:00 ---\n[2026-10-10 10:00:01] [相手A] こんにちは\n")


def _suggestions(name: str) -> list[str]:
    h = _H(path=f"/api/speakers?file={name}")
    h._serve_speakers()
    assert h.sent["status"] == "ok"
    return h.sent["suggestions"]


def test_assigned_name_is_suggested_in_other_meetings_without_enrollment(monkeypatch) -> None:
    import shadow_clerk._daemon_dashboard_ops_speakers as ops
    monkeypatch.setattr(ops, "load_config", lambda: {"speaker_enrollment": False})
    _second_meeting()
    assert _suggestions(MTG2) == []
    _H({"file": MTG, "mapping": {"相手A": "三郎"}})._assign_speakers()
    assert sorted(SpeakerNameBook().entries()) == ["三郎"]
    assert VoiceprintStore().people() == {}
    assert _suggestions(MTG2) == ["三郎"]


def test_suggestion_order_attendees_transcript_names_voiceprints() -> None:
    from shadow_clerk.domain.voiceprint import PersonName, VoiceSample
    with open(_p(MTG), "a", encoding="utf-8") as f:
        f.write("[2026-10-09 10:00:05] [四郎] 追加です\n")
    for n in ("五郎", "四郎", "太郎"):
        SpeakerNameBook().set_entry(PersonName(n), None, True)
    VoiceprintStore().add({PersonName("六郎"): [VoiceSample(_vec(9), "x", "y")]})
    assert _suggestions(MTG) == ["次郎", "太郎", "四郎", "五郎", "六郎"]


def test_delete_voiceprint_forgets_the_name() -> None:
    _second_meeting()
    _H({"file": MTG, "mapping": {"相手A": "太郎"}})._assign_speakers()
    assert "太郎" in _suggestions(MTG2)
    h = _H({"name": "太郎"})
    h._delete_voiceprint()
    assert h.sent["name_removed"] is True
    assert SpeakerNameBook().entries() == {} and "太郎" not in _suggestions(MTG2)


def test_broken_name_book_does_not_break_get_or_delete() -> None:
    _second_meeting()
    with open(_p("speaker_names.json"), "w", encoding="utf-8") as f:
        f.write("{broken")
    assert _suggestions(MTG2) == []
    h = _H({"name": "太郎"})
    h._delete_voiceprint()
    assert h.sent["status"] == "ok" and h.sent["name_removed"] is False


def test_extract_meeting_copies_voices() -> None:
    daily = "transcript-20261009.txt"
    with open(_p(daily), "w", encoding="utf-8") as f:
        f.write("[2026-10-09 09:00:00] [相手A] 朝\n[2026-10-09 11:00:00] [相手A] 昼\n")
    append_voice(_p(daily), "2026-10-09 09:00:00", "相手A", _vec(1))
    append_voice(_p(daily), "2026-10-09 11:00:00", "相手A", _vec(2))
    h = _H({"file": daily, "start_ts": "2026-10-09 10:30:00", "end_ts": "2026-10-09 11:30:00",
            "target": "new", "name": "昼会"})
    h._extract_meeting()
    assert h.sent["status"] == "ok", h.sent
    assert [e.timestamp for e in read_voices(_p("transcript-202610091030@昼会.txt"))] == \
        ["2026-10-09 11:00:00"]


def test_assign_object_with_group_and_non_person() -> None:
    h = _H({"file": MTG, "mapping": {"相手A": {"name": "acme", "group": "acme", "person": False}}})
    h._assign_speakers()
    assert h.sent["status"] == "ok" and h.sent["enrolled"] == {}, h.sent
    assert "[acme] 来週のリリースの件ですが" in _read(MTG)
    assert VoiceprintStore().people() == {}
    book = SpeakerNameBook()
    assert book.entries()["acme"].group == "acme" and book.entries()["acme"].person is False
    assert "acme" in book.groups()


def test_assign_to_non_person_removes_samples() -> None:
    _H({"file": MTG, "mapping": {"相手A": "太郎"}})._assign_speakers()
    assert VoiceprintStore().people() == {"太郎": 1}
    h = _H({"file": MTG, "mapping": {"太郎": {"name": "acme", "person": False}}})
    h._assign_speakers()
    assert h.sent["status"] == "ok", h.sent
    assert VoiceprintStore().people() == {}
    assert "[acme] 来週のリリースの件ですが" in _read(MTG)


def test_group_only_change_does_not_rewrite() -> None:
    _H({"file": MTG, "mapping": {"相手A": "太郎"}})._assign_speakers()
    before = _read(MTG)
    h = _H({"file": MTG, "mapping": {"太郎": {"name": "太郎", "group": "acme"}}})
    h._assign_speakers()
    assert h.sent["status"] == "ok" and h.sent["renamed"] == 0, h.sent
    assert _read(MTG) == before
    assert SpeakerNameBook().entries()["太郎"].group == "acme"
    assert VoiceprintStore().people() == {"太郎": 1}


def test_default_person_false_for_group_name() -> None:
    from shadow_clerk.domain.speaker_group import GroupName
    SpeakerNameBook().ensure_group(GroupName("acme"))
    h = _H({"file": MTG, "mapping": {"相手A": "acme"}})
    h._assign_speakers()
    assert h.sent["status"] == "ok" and h.sent["enrolled"] == {}
    assert SpeakerNameBook().entries()["acme"].person is False


def test_has_summary_and_serve_group_fields() -> None:
    with open(_p("summary-202610091000@週次定例.md"), "w", encoding="utf-8") as f:
        f.write("# 議事録\n")
    h = _H({"file": MTG, "mapping": {"相手A": {"name": "太郎", "group": "acme"}}})
    h._assign_speakers()
    assert h.sent["has_summary"] is True
    h = _H(path=f"/api/speakers?file={MTG}")
    h._serve_speakers()
    taro = next(x for x in h.sent["labels"] if x["label"] == "太郎")
    assert taro["group"] == "acme" and taro["person"] is True
    assert h.sent["groups"] == ["acme"]


def test_assign_with_broken_name_book_writes_nothing() -> None:
    with open(_p("speaker_names.json"), "w", encoding="utf-8") as f:
        f.write("{broken")
    names = ("voiceprints.json", "speaker_names.json", MTG, TR, f"{MTG[:-4]}.voices.jsonl")
    before = {n: _read(n) if os.path.exists(_p(n)) else None for n in names}
    h = _H({"file": MTG, "mapping": {"相手A": "太郎"}})
    h._assign_speakers()
    assert h.sent == {"status": "error", "message": t("dash.speaker_book_error")}, h.sent
    assert {n: _read(n) if os.path.exists(_p(n)) else None for n in names} == before


EXTRA = "[2026-10-09 10:00:05] [相手A] 二行目です\n"


def _with_second_a() -> None:
    with open(_p(MTG), "a", encoding="utf-8") as f:
        f.write(EXTRA)
    append_voice(_p(MTG), "2026-10-09 10:00:05", "相手A", _vec(5))


def test_assign_lines_only_touches_targets() -> None:
    _with_second_a()
    h = _H({"file": MTG, "lines": [{"ts": "2026-10-09 10:00:05", "label": "相手A"}], "name": "次郎"})
    h._assign_lines()
    assert h.sent["status"] == "ok" and h.sent["renamed"] == 1 and h.sent["enrolled"] == {"次郎": 1}, h.sent
    body = _read(MTG)
    assert "[相手A] 来週のリリースの件ですが" in body and "[次郎] 二行目です" in body
    assert "[相手A] About next week's release" in _read(TR)
    assert [(e.timestamp, e.label) for e in read_voices(_p(MTG))][-1] == ("2026-10-09 10:00:05", "次郎")
    assert SpeakerNameBook().entries()["次郎"].person is True


def test_assign_lines_rejects_claude_and_writes_nothing() -> None:
    with open(_p(MTG), "a", encoding="utf-8") as f:
        f.write("[2026-10-09 10:00:06] [Claude] はい\n")
    before = _read(MTG)
    for lines in ([{"ts": "2026-10-09 10:00:06", "label": "Claude"}],
                  [{"ts": "2026-10-09 10:00:01", "label": "相手A"}, {"ts": "2026-10-09 10:00:06", "label": "Claude"}],
                  [{"ts": "2026-10-09 10:00:09", "label": "相手A"}],
                  [], "x", [{"ts": 1, "label": "相手A"}]):
        h = _H({"file": MTG, "lines": lines, "name": "次郎"})
        h._assign_lines()
        assert h.sent["status"] == "error", lines
        assert _read(MTG) == before
    h = _H({"file": MTG, "lines": [{"ts": "2026-10-09 10:00:01", "label": "相手A"}], "name": "次郎"}, rec=_Rec(active=MTG))
    h._assign_lines()
    assert h.sent["provisional"] and _read(MTG) == before  # 録音中は仮登録だけ


def test_assign_lines_self_line() -> None:
    """自分の PC を会議室のマイクにしたときなど、[自分] の行も付け替えられる（マイクの行に声紋は無いので登録しない）"""
    h = _H({"file": MTG, "lines": [{"ts": "2026-10-09 10:00:04", "label": "自分"}], "name": "次郎"})
    h._assign_lines()
    assert h.sent["status"] == "ok" and h.sent["renamed"] == 1 and h.sent["enrolled"] == {}, h.sent
    assert "[2026-10-09 10:00:04] [次郎] 了解です" in _read(MTG) and VoiceprintStore().people() == {}


def _range(ends: list[tuple[str, str]]) -> str:
    h = _H({"file": MTG, "lines": [{"ts": f"2026-10-09 10:00:0{s}", "label": lb} for s, lb in ends],
            "name": "次郎", "scope": "range"})
    h._assign_lines()
    assert h.sent["status"] == "ok", h.sent
    return _read(MTG)


def test_range_includes_self_lines_only_when_an_end_is_self() -> None:
    _with_second_a()
    body = _range([("1", "相手A"), ("5", "相手A")])
    assert "[自分] 了解です" in body and body.count("[次郎]") == 4


def test_range_from_a_self_line() -> None:
    _with_second_a()
    body = _range([("3", "相手C"), ("4", "自分")])
    assert "[次郎] 了解です" in body and "[次郎] それでお願いします" in body and "[相手A] 二行目です" in body


def test_assign_lines_non_person_moves_out() -> None:
    _with_second_a()
    _H({"file": MTG, "mapping": {"相手A": "太郎"}})._assign_speakers()
    assert VoiceprintStore().people() == {"太郎": 2}
    h = _H({"file": MTG, "lines": [{"ts": "2026-10-09 10:00:05", "label": "太郎"}],
            "name": "acme", "group": "acme", "person": False})
    h._assign_lines()
    assert h.sent["status"] == "ok" and h.sent["enrolled"] == {}, h.sent
    assert VoiceprintStore().people() == {"太郎": 1}
    assert "[acme] 二行目です" in _read(MTG) and "[太郎] 来週のリリースの件ですが" in _read(MTG)


def test_assign_lines_with_broken_name_book_writes_nothing() -> None:
    with open(_p("speaker_names.json"), "w", encoding="utf-8") as f:
        f.write("{broken")
    names = ("voiceprints.json", "speaker_names.json", MTG, TR, f"{MTG[:-4]}.voices.jsonl")
    before = {n: _read(n) if os.path.exists(_p(n)) else None for n in names}
    h = _H({"file": MTG, "lines": [{"ts": "2026-10-09 10:00:01", "label": "相手A"}], "name": "次郎"})
    h._assign_lines()
    assert h.sent == {"status": "error", "message": t("dash.speaker_book_error")}, h.sent
    assert {n: _read(n) if os.path.exists(_p(n)) else None for n in names} == before


def _add_d_lines(*entries: tuple[str, float | None, bool]) -> None:
    """相手D の行と声紋を足す（ts, dur, no_enroll）"""
    from dataclasses import replace
    for i, (ts, dur, skip) in enumerate(entries):
        with open(_p(MTG), "a", encoding="utf-8") as f:
            f.write(f"[2026-10-09 {ts}] [相手D] 発話{i}\n")
        append_voice(_p(MTG), f"2026-10-09 {ts}", "相手D", _vec(20 + i), dur)
        if skip:
            vp = _p(f"{MTG[:-4]}.voices.jsonl")
            last = read_voices(_p(MTG))[-1]
            with open(vp, "r", encoding="utf-8") as f:
                rows = f.readlines()
            with open(vp, "w", encoding="utf-8") as f:
                f.writelines(rows[:-1] + [replace(last, no_enroll=True).to_json_line()])


def test_short_utterance_named_but_not_enrolled() -> None:
    _add_d_lines(("10:01:00", 1.0, False), ("10:01:01", 4.0, False))
    h = _H({"file": MTG, "mapping": {"相手D": "alice"}})
    h._assign_speakers()
    assert h.sent["status"] == "ok" and h.sent["enrolled"] == {"alice": 1}, h.sent
    assert _read(MTG).count("[alice]") == 2
    assert VoiceprintStore().people() == {"alice": 1}


def test_no_enroll_entry_not_enrolled() -> None:
    _add_d_lines(("10:01:00", 5.0, True), ("10:01:01", 5.0, False))
    _H({"file": MTG, "mapping": {"相手D": "alice"}})._assign_speakers()
    assert _read(MTG).count("[alice]") == 2
    assert VoiceprintStore().people() == {"alice": 1}


def test_legacy_entry_without_duration_enrolled() -> None:
    _add_d_lines(("10:01:00", None, False))
    _H({"file": MTG, "mapping": {"相手D": "alice"}})._assign_speakers()
    assert VoiceprintStore().people() == {"alice": 1}


def test_unknown_label_line_can_be_reassigned() -> None:
    with open(_p(MTG), "a", encoding="utf-8") as f:
        f.write("[2026-10-09 10:02:00] [相手?] 短い\n")
    append_voice(_p(MTG), "2026-10-09 10:02:00", "相手?", _vec(30), 0.5)
    h = _H({"file": MTG, "lines": [{"ts": "2026-10-09 10:02:00", "label": "相手?"}], "name": "alice"})
    h._assign_lines()
    assert h.sent["status"] == "ok" and h.sent["renamed"] == 1, h.sent
    assert "[alice] 短い" in _read(MTG)
    assert VoiceprintStore().people() == {}


def _record(path: str, rec) -> None:
    from shadow_clerk._daemon_naming_history import append_history
    append_history(path, [rec])


def test_rename_keeps_history_and_sources() -> None:
    from shadow_clerk._daemon_naming_history import read_history
    from shadow_clerk.domain.naming_history import NamingRecord
    from shadow_clerk.domain.voiceprint import PersonName, VoiceSample
    ts = "2026-10-09 10:00:01"
    _record(_p(MTG), NamingRecord("r1", "2026-10-09 12:00:00", "相手A", "alice", True, (ts,), (ts,), ()))
    VoiceprintStore().add({PersonName("alice"): [VoiceSample(_vec(1), ts, MTG)]})
    h = _H({"file": MTG, "name": "acme"})
    h._rename_meeting()
    new = "transcript-202610091000@acme.txt"
    assert h.sent["status"] == "ok" and h.sent["new_file"] == new, h.sent
    assert [r.id for r in read_history(_p(new))] == ["r1"]
    assert not os.path.exists(_p("transcript-202610091000@週次定例.naming.jsonl"))
    assert [s.source for s in VoiceprintStore().samples(PersonName("alice"))] == [new]


def test_rename_succeeds_with_broken_store() -> None:
    with open(_p("voiceprints.json"), "w", encoding="utf-8") as f:
        f.write("{broken")
    h = _H({"file": MTG, "name": "acme"})
    h._rename_meeting()
    assert h.sent["status"] == "ok", h.sent


def test_delete_transcript_removes_history() -> None:
    from shadow_clerk.domain.naming_history import NamingRecord
    _record(_p(MTG), NamingRecord("r1", "2026-10-09 12:00:00", "相手A", "alice", True, (), (), ()))
    hist = _p("transcript-202610091000@週次定例.naming.jsonl")
    assert os.path.exists(hist)
    h = _H({"file": MTG})
    h._delete_transcript_file()
    assert h.sent["status"] == "ok", h.sent
    assert not os.path.exists(hist) and not os.path.exists(_p(MTG))


def test_extract_meeting_splits_history() -> None:
    from shadow_clerk._daemon_naming_history import read_history
    from shadow_clerk.domain.naming_history import NamingRecord
    from shadow_clerk.domain.voiceprint import PersonName, VoiceSample
    daily = "transcript-20261009.txt"
    with open(_p(daily), "w", encoding="utf-8") as f:
        f.write("[2026-10-09 09:00:00] [alice] 朝\n[2026-10-09 11:00:00] [alice] 昼\n")
    am, pm = "2026-10-09 09:00:00", "2026-10-09 11:00:00"
    _record(_p(daily), NamingRecord("r1", "2026-10-09 12:00:00", "相手A", "alice", True, (am, pm), (am, pm), ()))
    VoiceprintStore().add({PersonName("alice"): [VoiceSample(_vec(1), am, daily), VoiceSample(_vec(2), pm, daily)]})
    h = _H({"file": daily, "start_ts": "2026-10-09 10:30:00", "end_ts": "2026-10-09 11:30:00",
            "target": "new", "name": "昼会"})
    h._extract_meeting()
    assert h.sent["status"] == "ok", h.sent
    new = "transcript-202610091030@昼会.txt"
    assert [r.lines for r in read_history(_p(new))] == [(pm,)]
    assert [r.lines for r in read_history(_p(daily))] == [(am,)]
    assert {s.key for s in VoiceprintStore().samples(PersonName("alice"))} == {(daily, am), (new, pm)}


def test_extract_relocates_sources_even_if_history_is_broken() -> None:
    from shadow_clerk.domain.voiceprint import PersonName, VoiceSample
    daily = "transcript-20261009.txt"
    with open(_p(daily), "w", encoding="utf-8") as f:
        f.write("[2026-10-09 09:00:00] [alice] 朝\n[2026-10-09 11:00:00] [alice] 昼\n")
    am, pm = "2026-10-09 09:00:00", "2026-10-09 11:00:00"
    with open(_p("transcript-20261009.naming.jsonl"), "w", encoding="utf-8") as f:
        f.write("{broken\n")
    VoiceprintStore().add({PersonName("alice"): [VoiceSample(_vec(1), am, daily), VoiceSample(_vec(2), pm, daily)]})
    h = _H({"file": daily, "start_ts": "2026-10-09 10:30:00", "end_ts": "2026-10-09 11:30:00",
            "target": "new", "name": "昼会"})
    h._extract_meeting()
    assert h.sent["status"] == "ok", h.sent
    assert {s.key for s in VoiceprintStore().samples(PersonName("alice"))} == \
        {(daily, am), ("transcript-202610091030@昼会.txt", pm)}


def test_read_attendees_strips_names() -> None:
    from shadow_clerk._transcript_attendees import read_attendees
    with open(_p("transcript-202610091000@週次定例.attendees.json"), "w", encoding="utf-8") as f:
        json.dump({"attendees": [" alice ", "  ", "bob", 3]}, f)
    assert read_attendees(_p(MTG)) == ["alice", "bob"]
