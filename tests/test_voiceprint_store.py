"""声紋ストアのテスト"""
from __future__ import annotations

import json
import logging
import os
import stat

from dataclasses import replace

import numpy as np
import pytest

import shadow_clerk._daemon_voiceprint_clusters as cluster_mod
import shadow_clerk._daemon_voiceprint_store as store_mod
from shadow_clerk._daemon_voiceprint_store import VoiceprintStore, VoiceprintStoreError
from shadow_clerk.domain.voiceprint import PersonName, SampleOrigin, SampleStatus, VoiceSample


ALICE = PersonName("alice")


def _sample(seed: int, ts: str = "2026-10-09 10:00:00") -> VoiceSample:
    v = np.random.default_rng(seed).normal(size=256).astype(np.float32)
    return VoiceSample(v / np.linalg.norm(v), ts, "transcript-202610091000.txt")


@pytest.fixture
def store(tmp_path, monkeypatch) -> VoiceprintStore:
    monkeypatch.setattr(store_mod, "load_config", lambda: {})
    monkeypatch.setattr(cluster_mod, "load_config", lambda: {})
    return VoiceprintStore(str(tmp_path / "voiceprints.json"))


def test_empty(store) -> None:
    assert store.people() == {}
    assert store.samples(PersonName("太郎")) == []


def test_add_and_read(store) -> None:
    s = _sample(1)
    store.add({PersonName("太郎"): [s], PersonName("次郎"): [_sample(2), _sample(3, "2026-10-09 10:00:01")]})
    assert store.people() == {"太郎": 1, "次郎": 2}
    got = store.samples(PersonName("太郎"))
    assert len(got) == 1 and float(got[0].embedding @ s.embedding) > 0.999


def test_add_appends(store) -> None:
    store.add({PersonName("太郎"): [_sample(1)]})
    store.add({PersonName("太郎"): [_sample(2, "2026-10-09 10:00:01")]})
    assert store.people() == {"太郎": 2}


def test_add_is_idempotent_per_source_and_time(store) -> None:
    store.add({PersonName("太郎"): [_sample(1)]})
    store.add({PersonName("太郎"): [_sample(1), _sample(2, "2026-10-09 10:00:01")]})
    assert store.people() == {"太郎": 2}


def test_cap_keeps_newest(store, monkeypatch) -> None:
    monkeypatch.setattr(store_mod, "load_config", lambda: {"voiceprint_max_samples": 3})
    store.add({PersonName("太郎"): [_sample(i, f"2026-10-09 10:00:0{i}") for i in range(5)]})
    assert [s.recorded_at for s in store.samples(PersonName("太郎"))] == \
        ["2026-10-09 10:00:02", "2026-10-09 10:00:03", "2026-10-09 10:00:04"]


def test_cap_drops_imported_first_and_chosen_last(store, monkeypatch) -> None:
    monkeypatch.setattr(store_mod, "load_config", lambda: {"voiceprint_max_samples": 3})
    enrolled = replace(_sample(0, "t0"), origin=SampleOrigin.ENROLLED)
    store.add({ALICE: [enrolled, _sample(1, "t1"), _sample(2, "t2")]})
    change = store.update({ALICE: [replace(_sample(3, "t3"), origin=SampleOrigin.IMPORTED)]}, {})
    assert [s.recorded_at for s in store.samples(ALICE)] == ["t0", "t1", "t2"] and not change.added
    store.add({ALICE: [_sample(4, "t4")]})
    assert [s.recorded_at for s in store.samples(ALICE)] == ["t0", "t2", "t4"]


def test_moved_samples_survive_the_cap(store, monkeypatch) -> None:
    monkeypatch.setattr(store_mod, "load_config", lambda: {"voiceprint_max_samples": 2})
    bob = PersonName("bob")
    imported = replace(_sample(9, "t9"), origin=SampleOrigin.IMPORTED)
    store.add({ALICE: [replace(_sample(0, "t0"), origin=SampleOrigin.ENROLLED), _sample(1, "t1")]})
    store.add({bob: [imported]})
    assert store.move_samples("bob", ALICE, {imported.key}) == 1
    assert [s.recorded_at for s in store.samples(ALICE)] == ["t0", "t9"] and not store.samples(bob)


def test_delete(store) -> None:
    store.add({PersonName("太郎"): [_sample(1)]})
    assert store.delete("太郎") is True
    assert store.delete("太郎") is False
    assert store.people() == {}


def test_update_moves_samples_between_people(store) -> None:
    a, b = _sample(1), _sample(2, "2026-10-09 10:00:01")
    store.add({PersonName("太郎"): [a, b]})
    store.update({PersonName("次郎"): [a]}, {"太郎": {(a.source, a.recorded_at)}})
    assert store.people() == {"太郎": 1, "次郎": 1}
    assert store.samples(PersonName("太郎"))[0].recorded_at == b.recorded_at


def test_update_drops_emptied_person_with_a_single_save(store, monkeypatch) -> None:
    a = _sample(1)
    store.add({PersonName("太郎"): [a]})
    saves: list[dict] = []
    orig = store._save
    monkeypatch.setattr(store, "_save", lambda people: (saves.append(people), orig(people))[1])
    store.update({PersonName("次郎"): [a]}, {"太郎": {(a.source, a.recorded_at)}})
    assert store.people() == {"次郎": 1} and len(saves) == 1


def test_update_remove_only_and_unknown_person(store) -> None:
    a = _sample(1)
    store.add({PersonName("太郎"): [a]})
    store.update({}, {"太郎": {(a.source, a.recorded_at)}, "三郎": {("x", "y")}})
    assert store.people() == {}


def test_update_returns_keys_actually_changed(store, monkeypatch) -> None:
    monkeypatch.setattr(store_mod, "load_config", lambda: {"voiceprint_max_samples": 2})
    a, b, c = _sample(1), _sample(2, "2026-10-09 10:00:01"), _sample(3, "2026-10-09 10:00:02")
    store.add({PersonName("太郎"): [a]})
    change = store.update({PersonName("太郎"): [a, b, c]}, {"次郎": {a.key}, "三郎": {("x", "y")}})
    assert change.removed == {}
    assert change.added == {"太郎": {b.key, c.key}}  # a は既にあり、上限 2 で a が押し出される
    change = store.update({PersonName("次郎"): [_sample(4, "2026-10-09 10:00:03")]}, {"太郎": {b.key, a.key}})
    assert change.removed == {"太郎": {b.key}} and set(change.added) == {"次郎"}


def test_update_refuses_broken_file(store) -> None:
    with open(store.path, "w", encoding="utf-8") as f:
        f.write("{broken")
    with pytest.raises(VoiceprintStoreError):
        store.update({PersonName("次郎"): [_sample(1)]}, {"太郎": {("a", "b")}})
    with open(store.path, encoding="utf-8") as f:
        assert f.read() == "{broken"


def test_file_is_private(store) -> None:
    store.add({PersonName("太郎"): [_sample(1)]})
    assert stat.S_IMODE(os.stat(store.path).st_mode) == 0o600


@pytest.mark.parametrize("content", ["{broken", "[]", '{"version": 1}',
                                       '{"version": 1, "people": {"太郎": "x"}}',
                                       '{"version": 1, "people": {"太郎": {"samples": "abc"}}}'])
def test_broken_file_is_never_overwritten(store, content) -> None:
    with open(store.path, "w", encoding="utf-8") as f:
        f.write(content)
    with pytest.raises(VoiceprintStoreError):
        store.add({PersonName("太郎"): [_sample(1)]})
    with pytest.raises(VoiceprintStoreError):
        store.delete("太郎")
    with pytest.raises(VoiceprintStoreError):
        store.people()
    with open(store.path, encoding="utf-8") as f:
        assert f.read() == content


def test_broken_file_invalid_utf8_is_never_overwritten(store) -> None:
    """Test that invalid UTF-8 bytes are handled safely"""
    content_bytes = b'\xff\xfe{"people": {}}'
    with open(store.path, "wb") as f:
        f.write(content_bytes)
    with pytest.raises(VoiceprintStoreError):
        store.add({PersonName("太郎"): [_sample(1)]})
    with pytest.raises(VoiceprintStoreError):
        store.delete("太郎")
    with pytest.raises(VoiceprintStoreError):
        store.people()
    with open(store.path, "rb") as f:
        assert f.read() == content_bytes


def test_relocate_source_all_and_range(store) -> None:
    old, new = "transcript-202610091000.txt", "transcript-202610091000@acme.txt"
    mk = lambda seed, ts, src: VoiceSample(_sample(seed).embedding, ts, src)  # noqa: E731
    store.add({PersonName("太郎"): [mk(1, "2026-10-09 10:00:01", old), mk(2, "2026-10-09 10:00:09", old),
                                    mk(3, "2026-10-09 10:00:01", "other.txt")]})
    assert store.relocate_source(old, new, ("2026-10-09 10:00:05", "2026-10-09 10:00:10")) == 1
    keys = {s.key for s in store.samples(PersonName("太郎"))}
    assert keys == {(old, "2026-10-09 10:00:01"), (new, "2026-10-09 10:00:09"), ("other.txt", "2026-10-09 10:00:01")}
    assert store.relocate_source(old, new) == 1
    assert {s.source for s in store.samples(PersonName("太郎"))} == {new, "other.txt"}
    assert store.relocate_source(old, new) == 0


def _cluster_samples(n_main: int = 40, n_far: int = 1) -> list[VoiceSample]:
    rng = np.random.default_rng(0)
    base = rng.normal(size=256)
    base /= np.linalg.norm(base)
    far = rng.normal(size=256)
    far /= np.linalg.norm(far)
    out = []
    for i, b in enumerate([base] * n_main + [far] * n_far):
        v = b + rng.normal(scale=0.06, size=256)
        out.append(VoiceSample((v / np.linalg.norm(v)).astype(np.float32), f"2026-10-09 10:00:{i:02d}", "t.txt"))
    return out


def test_update_marks_outliers_and_keeps_kept(store) -> None:
    samples = _cluster_samples()
    far = samples[-1]
    change = store.update({PersonName("太郎"): samples}, {})
    assert change.added["太郎"] == {s.key for s in samples}
    got = {s.key: s.status for s in store.samples(PersonName("太郎"))}
    assert got[far.key] is SampleStatus.OUTLIER
    assert {st for k, st in got.items() if k != far.key} == {SampleStatus.NORMAL}
    assert store.set_status("太郎", {far.key}, SampleStatus.KEPT) == 1
    store.update({PersonName("太郎"): [_sample(99, "2026-10-09 11:00:00")]}, {})
    assert {s.key: s.status for s in store.samples(PersonName("太郎"))}[far.key] is SampleStatus.KEPT


def test_set_status_unknown_person_or_keys(store) -> None:
    assert store.set_status("nobody", {("a", "b")}, SampleStatus.KEPT) == 0


def test_update_with_odd_size_embedding_still_saves(store) -> None:
    samples = _cluster_samples()
    odd = VoiceSample(np.ones(128, dtype=np.float32) / np.sqrt(128), "2026-10-09 12:00:00", "t.txt")
    store.update({PersonName("太郎"): [odd]}, {})
    change = store.update({PersonName("太郎"): samples}, {})
    assert change.added["太郎"] == {s.key for s in samples}
    got = {s.key: s.status for s in store.samples(PersonName("太郎"))}
    assert got[samples[-1].key] is SampleStatus.OUTLIER and got[odd.key] is SampleStatus.NORMAL


def test_set_status_persists(store) -> None:
    s = _sample(1)
    store.add({PersonName("太郎"): [s]})
    assert store.set_status("太郎", {s.key}, SampleStatus.OUTLIER) == 1
    assert store.samples(PersonName("太郎"))[0].status is SampleStatus.OUTLIER
    assert store.set_status("太郎", {s.key}, SampleStatus.NORMAL) == 1
    assert store.samples(PersonName("太郎"))[0].status is SampleStatus.NORMAL
    with open(store.path, encoding="utf-8") as f:
        assert "status" not in f.read()


def test_remove_samples(store) -> None:
    store.add({PersonName("太郎"): [_sample(1), _sample(2, "2026-10-09 10:00:01")]})
    src = "transcript-202610091000.txt"
    assert store.remove_samples("太郎", {(src, "2026-10-09 10:00:00"), (src, "nope")}) == 1
    assert [s.recorded_at for s in store.samples(PersonName("太郎"))] == ["2026-10-09 10:00:01"]
    assert store.remove_samples("次郎", {(src, "2026-10-09 10:00:01")}) == 0


def test_move_samples_resets_status(store) -> None:
    src = "transcript-202610091000.txt"
    store.add({PersonName("太郎"): [_sample(1), _sample(2, "2026-10-09 10:00:01")]})
    store.set_status("太郎", {(src, "2026-10-09 10:00:00")}, SampleStatus.KEPT)
    assert store.move_samples("太郎", PersonName("次郎"), {(src, "2026-10-09 10:00:00"), (src, "nope")}) == 1
    assert store.people() == {"太郎": 1, "次郎": 1}
    [moved] = store.samples(PersonName("次郎"))
    assert moved.key == (src, "2026-10-09 10:00:00") and moved.status is SampleStatus.NORMAL
    assert store.move_samples("太郎", PersonName("太郎"), {(src, "2026-10-09 10:00:01")}) == 0
    assert store.people() == {"太郎": 1, "次郎": 1}


def _statuses(store: VoiceprintStore, name: str) -> dict[tuple[str, str], SampleStatus]:
    return {s.key: s.status for s in store.samples(PersonName(name))}


def test_remove_restatuses_the_person(store) -> None:
    samples = _cluster_samples(n_far=2)
    store.add({PersonName("太郎"): samples})
    assert set(_statuses(store, "太郎").values()) == {SampleStatus.NORMAL}  # 2/42 は割合を超えるので除外しない
    store.remove_samples("太郎", {samples[-1].key})
    assert _statuses(store, "太郎")[samples[-2].key] is SampleStatus.OUTLIER


def test_dropping_below_min_samples_clears_outlier(store) -> None:
    samples = _cluster_samples()
    store.add({PersonName("太郎"): samples})
    assert _statuses(store, "太郎")[samples[-1].key] is SampleStatus.OUTLIER
    store.remove_samples("太郎", {s.key for s in samples[:35]})
    assert set(_statuses(store, "太郎").values()) == {SampleStatus.NORMAL}


def test_move_restatuses_the_source_person(store) -> None:
    samples = _cluster_samples()
    store.add({PersonName("太郎"): samples})
    assert store.move_samples("太郎", PersonName("次郎"), {s.key for s in samples[:35]}) == 35
    assert set(_statuses(store, "太郎").values()) == {SampleStatus.NORMAL}


def test_remove_and_readd_same_person_keeps_status_and_order(store) -> None:
    samples = [_sample(i, f"2026-10-09 10:00:0{i}") for i in range(3)]
    store.add({PersonName("太郎"): samples})
    store.set_status("太郎", {samples[0].key}, SampleStatus.KEPT)
    change = store.update({PersonName("太郎"): [samples[0]]}, {"太郎": {samples[0].key}})
    assert change.added == {} and change.removed == {}
    got = store.samples(PersonName("太郎"))
    assert [s.key for s in got] == [s.key for s in samples] and got[0].status is SampleStatus.KEPT


def test_non_numeric_config_falls_back_to_defaults(store, monkeypatch) -> None:
    bad = {k: "abc" for k in ("voiceprint_max_samples", "voiceprint_cluster_min_samples", "voiceprint_cluster_distance",
                              "voiceprint_main_similarity", "voiceprint_outlier_max", "voiceprint_outlier_ratio")}
    monkeypatch.setattr(store_mod, "load_config", lambda: bad)
    monkeypatch.setattr(cluster_mod, "load_config", lambda: bad)
    samples = _cluster_samples()
    store.update({PersonName("太郎"): samples}, {})
    assert _statuses(store, "太郎")[samples[-1].key] is SampleStatus.OUTLIER


def test_candidate_pools_skip_outliers_and_cache(store) -> None:
    ok, bad = _sample(1), _sample(2, "2026-10-09 10:00:01")
    store.add({PersonName("太郎"): [ok, bad], PersonName("次郎"): [_sample(3)]})
    store.set_status("太郎", {bad.key}, SampleStatus.OUTLIER)
    store.set_status("次郎", {_sample(3).key}, SampleStatus.OUTLIER)
    pools = store.candidate_pools()
    assert set(pools) == {"太郎"} and pools["太郎"].shape == (1, 256)
    assert float(pools["太郎"][0] @ ok.embedding) > 0.999
    assert store.candidate_pools() is pools
    store.add({PersonName("花子"): [_sample(4)]})
    os.utime(store.path, ns=(1, os.stat(store.path).st_mtime_ns + 10**9))
    fresh = store.candidate_pools()
    assert fresh is not pools and set(fresh) == {"太郎", "花子"}


def test_candidate_pools_majority_dimension_and_unreadable(store) -> None:
    odd = VoiceSample(np.ones(8, dtype=np.float32) / np.sqrt(8), "2026-10-09 10:00:09", "t.txt")
    store.add({PersonName("太郎"): [_sample(1), _sample(2, "2026-10-09 10:00:02"), odd]})
    assert store.candidate_pools()["太郎"].shape == (2, 256)
    with open(store.path, "w") as f:
        f.write("{broken")
    os.utime(store.path, ns=(1, os.stat(store.path).st_mtime_ns + 10**9))
    with pytest.raises(VoiceprintStoreError):
        store.candidate_pools()


def test_candidate_pools_cache_sees_replaced_file(store) -> None:
    """mtime・サイズが同じでも別ファイルに置き換わったら読み直す（inode も見る）"""
    store.add({PersonName("alice"): [_sample(1)]})
    assert set(store.candidate_pools()) == {"alice"}
    st = os.stat(store.path)
    with open(store.path, encoding="utf-8") as f:
        text = f.read().replace('"alice"', '"carol"')
    tmp = store.path + ".new"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(text)
    os.utime(tmp, ns=(st.st_atime_ns, st.st_mtime_ns))
    os.replace(tmp, store.path)
    assert os.stat(store.path).st_size == st.st_size
    assert set(store.candidate_pools()) == {"carol"}


def test_candidate_pools_log_dropped_once_and_read_only(store, caplog: pytest.LogCaptureFixture) -> None:
    store.add({PersonName("太郎"): [_sample(1)]})
    with open(store.path, encoding="utf-8") as f:
        data = json.load(f)
    data["people"]["太郎"]["samples"].append({"embedding": "!!"})
    with open(store.path, "w", encoding="utf-8") as f:
        json.dump(data, f)
    os.utime(store.path, ns=(1, os.stat(store.path).st_mtime_ns + 10**9))
    with caplog.at_level(logging.WARNING, logger="shadow-clerk"):
        pools = store.candidate_pools()
        store.candidate_pools()
    assert pools["太郎"].shape == (1, 256)
    assert len([r for r in caplog.records if "太郎" in r.getMessage()]) == 1, caplog.records
    assert not pools["太郎"].flags.writeable


def test_store_with_or_name_still_loads(store) -> None:
    """「 or 」を含む名前を付けられた頃に保存したストアも読める"""
    with open(store.path, "w", encoding="utf-8") as f:
        json.dump({"version": 1, "people": {"alice or bob": {"samples": [_sample(1).to_dict()]}}}, f)
    assert store.people() == {"alice or bob": 1}
    assert list(store.candidate_pools()) == ["alice or bob"]
