"""Shadow-clerk daemon: ダッシュボード — 話者の名前付けと声紋"""
from __future__ import annotations

import logging
import os
from collections import defaultdict
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from urllib.parse import parse_qs, urlparse

from shadow_clerk.i18n import t
from shadow_clerk._daemon_config import load_config
from shadow_clerk._daemon_dashboard_base import read_local_json_body, transcript_file
from shadow_clerk._transcript_attendees import read_attendees
from shadow_clerk._daemon_provisional_naming import ProvisionalNamingError, read_provisional, write_provisional
from shadow_clerk._daemon_naming_history import NamingHistoryError, append_history, mark_undone, read_history
from shadow_clerk._daemon_speaker_naming import (
    Decision, decide_assignment, line_target_picker, parse_assignment, range_targets, relabel_lines_where,
    relabelable_keys,
    remap_offset, rename_label, summarize_labels,
)
from shadow_clerk._daemon_speaker_names import SpeakerNameBook, SpeakerNameBookError
from shadow_clerk._daemon_voice_sidecar import (
    clear_auto, read_voices, relabeled_voice_lines_where, set_auto, voice_lines_without_label, voices_path,
)
from shadow_clerk._daemon_voiceprint_clusters import voiceprint_number
from shadow_clerk._daemon_voiceprint_store import StoreChange, VoiceprintStore, VoiceprintStoreError
from shadow_clerk._transcript_layout import TranscriptLayout
from shadow_clerk._transcript_name import TranscriptName
from shadow_clerk.domain.naming_history import NamingRecord
from shadow_clerk.domain.provisional_naming import ProvisionalNaming
from shadow_clerk.domain.transcript_line import TranscriptLine
from shadow_clerk.domain.transcript_rewrite import TranscriptRewrite
from shadow_clerk.domain.speaker import Speaker
from shadow_clerk.domain.speaker_group import GroupName, SpeakerEntry
from shadow_clerk.domain.voiceprint import (
    TENTATIVE_MARK, PersonName, VoiceEntry, VoiceSample, mixed_parts, replace_mixed_part, tentative_name,
)

logger = logging.getLogger("shadow-clerk")


@dataclass(frozen=True)
class EnrollOutcome:
    """_enroll の結果。added: 元のラベル → 足したサンプルの recorded_at、
    removed: 名前付け済みラベル（人）→ 外した recorded_at、counts: 人 → 足した件数"""

    added: dict[str, list[str]] = field(default_factory=dict)
    removed: dict[str, list[str]] = field(default_factory=dict)
    counts: dict[str, int] = field(default_factory=dict)


class _DashboardHandlerSpeakerOps:
    """GET /api/speakers, POST /api/speakers/assign, POST /api/speakers/undo,
    GET /api/voiceprints, POST /api/voiceprints/delete"""

    def _speaker_error(self, key: str) -> None:
        self._send_json({"status": "error", "message": t(key)})

    def _speaker_transcript_path(self, file_param: object) -> str | None:
        """transcript 本体（翻訳ファイル等ではない）で、実在するものだけ受け付ける"""
        if not isinstance(file_param, str) or not file_param:
            return None
        base = os.path.basename(file_param)
        if TranscriptName.parse(base) is None:
            return None
        path = transcript_file(self.recorder, base)
        return path if os.path.isfile(path) else None

    def _is_active_transcript(self, path: str) -> bool:
        return os.path.basename(self.recorder.output_path or "") == os.path.basename(path)

    @staticmethod
    def _read_lines(path: str) -> list[str]:
        with open(path, "r", encoding="utf-8") as f:
            return f.readlines()

    @staticmethod
    def _translation_paths(t_path: str) -> list[str]:
        base = os.path.basename(t_path)
        d = os.path.dirname(t_path)
        return [os.path.join(d, f) for f in sorted(os.listdir(d))
                if (parsed := TranscriptName.parse_translation(f)) and parsed[0].filename == base]

    @staticmethod
    def _speaker_book(strict: bool = False) -> tuple[dict[str, SpeakerEntry], dict[str, str]]:
        """名前帳の (entries, groups)。読めないとき strict なら SpeakerNameBookError、でなければ空（読み取り専用の用途）"""
        try:
            book = SpeakerNameBook()
            return book.entries(), book.groups()
        except SpeakerNameBookError as e:
            if strict:
                raise
            logger.warning("名前帳を読めない: %s", e)
            return {}, {}

    @staticmethod
    def _has_summary(t_path: str) -> bool:
        tn = TranscriptName.parse(os.path.basename(t_path))
        return bool(tn) and os.path.isfile(os.path.join(os.path.dirname(t_path), tn.summary_filename))

    @staticmethod
    def _remember(decisions: Iterable[Decision]) -> None:
        """名前・グループ・個人区分を台帳に残す。生体情報ではないので enrollment に関係なく。失敗しても付け替えは済んでいる"""
        try:
            book = SpeakerNameBook()
            for d in decisions:
                book.set_entry(d.name, GroupName(d.group) if d.group else None, d.person)
        except (SpeakerNameBookError, OSError) as e:
            logger.warning("名前帳に残せない: %s", e)

    def _decide_one(self, raw: object) -> Decision | None:
        """1件の割り当てを名簿と照らして決める。不正・名簿が読めなければ応答済みにして None"""
        try:
            a = parse_assignment(raw)
        except ValueError:
            self._speaker_error("dash.speakers_invalid_name")
            return None
        try:
            entries, groups = self._speaker_book(strict=True)
        except SpeakerNameBookError:
            self._speaker_error("dash.speaker_book_error")
            return None
        return decide_assignment(a, entries, groups)

    def _save_provisional(self, t_path: str,
                          update: Callable[[ProvisionalNaming], ProvisionalNaming | None]) -> bool:
        """録音中の会議なら仮登録を update で更新して応答し True。録音中でなければ False（呼び出し側が本登録する）。
        update が None を返したら不正なリクエスト"""
        with self.recorder.transcript_lock:  # end_meeting は同じロックの中で録音先を切り替える
            if not self._is_active_transcript(t_path):
                return False
            tn = TranscriptName.parse(os.path.basename(t_path))
            if not (tn and tn.is_meeting_file):
                self._speaker_error("dash.speakers_active")
                return True
            try:
                if (new := update(read_provisional(t_path))) is None:
                    self._speaker_error("dash.speakers_invalid")
                    return True
                write_provisional(t_path, new)
            except (ProvisionalNamingError, OSError) as e:
                logger.error("仮登録を保存できない: %s", e)
                self._speaker_error("dash.speakers_provisional_error")
                return True
        self._send_json({"status": "ok", "provisional": True, "message": t("dash.speakers_provisional_saved")})
        return True

    @staticmethod
    def _provisional_display(t_path: str | None) -> dict:
        try:
            return (read_provisional(t_path) if t_path else ProvisionalNaming()).display()
        except ProvisionalNamingError as e:
            logger.warning("仮登録を読めない: %s", e)
            return ProvisionalNaming().display()

    def _serve_provisional(self) -> None:
        """GET /api/speakers/provisional?file= — 録音中の会議の仮登録（表示の差し替え用）"""
        t_path = self._speaker_transcript_path(parse_qs(urlparse(self.path).query).get("file", [None])[0])
        self._send_json({"status": "ok", **self._provisional_display(t_path)})

    def _serve_speakers(self) -> None:
        """GET /api/speakers?file= — 名前付けの対象ラベルと名前の候補"""
        params = parse_qs(urlparse(self.path).query)
        t_path = self._speaker_transcript_path(params.get("file", [None])[0])
        if t_path is None:
            self._speaker_error("dash.transcript_not_found")
            return
        samples: dict[str, int] = defaultdict(int)
        autos: dict[str, int] = defaultdict(int)  # 会議中の識別で付いた、まだ確認されていない行
        for v in read_voices(t_path):
            samples[v.label] += v.sample  # 見本にしない行は、名前を付けても声紋に足さない
            autos[v.label] += v.auto and v.sample
        try:
            registered = list(VoiceprintStore().people())
        except VoiceprintStoreError:
            registered = []
        entries, groups = self._speaker_book()
        history_error = False
        try:
            history = read_history(t_path)
        except NamingHistoryError as e:
            logger.warning("名前付けの履歴を読めない: %s", e)
            history, history_error = [], True
        summaries = summarize_labels(self._read_lines(t_path))
        in_transcript = [s.label for s in summaries if s.named and not s.tentative]
        # 「alice?」の行は、確定したときに付く alice の台帳の値を見せる
        book = {s.label: entries.get(s.suggested or s.label) for s in summaries}
        self._send_json({
            "status": "ok",
            "labels": [{"label": s.label, "count": s.count, "example": s.example, "named": s.named,
                        "samples": samples[s.label], "tentative": s.tentative, "suggested": s.suggested or "",
                        "auto": autos[s.label],
                        "group": e.group if (e := book[s.label]) else "",
                        "person": e.person if e else True}
                       for s in summaries],
            "suggestions": list(dict.fromkeys(read_attendees(t_path) + in_transcript + sorted(entries) + registered)),
            "groups": sorted(groups),
            "active": (active := self._is_active_transcript(t_path)),
            "translating": self.recorder.is_translating(t_path),
            # 録音中の会議は仮登録できる（日次ファイルは不可）
            "provisional": self._provisional_display(t_path)
            if active and (tn := TranscriptName.parse(os.path.basename(t_path))) and tn.is_meeting_file else None,
            "enrollment": bool(load_config().get("speaker_enrollment", False)),
            "history": [{"id": r.id, "at": r.at, "label": r.label, "name": r.name, "person": r.person,
                         "lines": len(r.lines) + len(r.mixed), "added": len(r.added), "undone": r.undone}
                        for r in reversed(history)],
            **({"history_error": True} if history_error else {}),
        })

    def _assign_speakers(self) -> None:
        """POST /api/speakers/assign — ラベルに名前（またはグループ・個人区分）を付け、声紋を付け替える"""
        if (data := read_local_json_body(self, "speakers")) is not None:
            self._assign_speakers_with(data)

    def _assign_speakers_with(self, data: dict) -> None:
        """録音中の会議なら仮登録だけする（会議終了時に、この同じ処理で本登録する）"""
        t_path = self._speaker_transcript_path(data.get("file"))
        if t_path is None:
            self._speaker_error("dash.transcript_not_found")
            return
        raw = data.get("mapping")
        if not isinstance(raw, dict):
            self._speaker_error("dash.speakers_invalid")
            return
        try:
            parsed = {label: parse_assignment(v) for label, v in raw.items()
                      if not (isinstance(v, str) and not v.strip())}
        except ValueError:
            self._speaker_error("dash.speakers_invalid_name")
            return
        if self._save_provisional(t_path, lambda p: p.with_labels({k: raw[k] if k in parsed else "" for k in raw})):
            return
        try:  # 読めない名簿の既定値で個人区分を決めると、記録済みの選択に反して声紋を登録しかねない
            entries, groups = self._speaker_book(strict=True)
        except SpeakerNameBookError:
            self._speaker_error("dash.speaker_book_error")
            return
        # 確認: 名前は変えずに、識別で付いた行（auto）を声紋に足す。「alice?」は確認ではなく alice への名前付けで扱う
        auto_rows: dict[str, list[str]] = defaultdict(list)  # ラベル → 識別で付いた行のタイムスタンプ
        for v in read_voices(t_path):
            if v.auto:
                auto_rows[v.label].append(v.timestamp)
        auto_labels = set(auto_rows)
        confirmed = {label for label, a in parsed.items() if a.confirm and a.name.value == label
                     and label in auto_labels and tentative_name(label) is None}
        decided = {label: d for label, a in parsed.items()
                   if (d := decide_assignment(a, entries, groups)).changes(label, entries) or label in confirmed}
        if not decided:
            self._speaker_error("dash.speakers_nothing")
            return
        with self.recorder.transcript_lock:
            lines = self._read_lines(t_path)
            if self._is_active_transcript(t_path):
                self._speaker_error("dash.speakers_active")
                return
            if self.recorder.is_translating(t_path):
                self._speaker_error("dash.speakers_translating")
                return
            try:  # 読めない履歴に追記すると空とみなして上書きしてしまう
                read_history(t_path)
            except NamingHistoryError:
                self._speaker_error("dash.naming_history_error")
                return
            summaries = summarize_labels(lines)
            if not set(decided) <= {s.label for s in summaries}:
                self._speaker_error("dash.speakers_invalid")
                return
            named = {s.label for s in summaries if s.named}
            mapping = {label: d.name for label, d in decided.items() if d.name.value != label}
            changed = {label for label, d in decided.items() if d.changes(label, entries)}

            def pick(v: VoiceEntry) -> Decision | None:
                # 識別で付いた行は、人が名前を付け直したか確認したときだけ声紋に足す
                take = (v.label in mapping or v.label in confirmed) if v.auto else v.label in changed
                return decided.get(v.label) if take else None
            # 声紋を先に保存する。ストアが壊れていたら transcript には手を付けずに止める
            outcome = self._enroll(t_path, lines, pick, named)
            if outcome is None:
                self._speaker_error("dash.voiceprint_store_error")
                return
            names = {label: name.value for label, name in mapping.items()}
            try:
                renamed = self._apply_relabel(
                    t_path, lines, lambda tl: rename_label(tl.speaker_label, names) if tl.speaker_label else None,
                    lambda e: rename_label(e.label, names)) if mapping else 0
            except OSError as e:
                logger.error("名前を書き込めない: %s", e)
                self._speaker_error("dash.speakers_write_error")
                return
            try:  # 足せなかった行も確認済みにする。声紋と名前は保存済みなので、外せなくても履歴は残す（取り消せるように）
                cleared, clear_failed = (clear_auto(t_path, confirmed) if confirmed else 0), False
            except OSError as e:
                logger.error("識別の印を外せない: %s", e)
                cleared, clear_failed = 0, True
            parsed_lines = [p for ln in lines if (p := TranscriptLine.parse(ln))]
            message = " ".join(([t("dash.speakers_saved", count=renamed)]
                                if renamed or not (cleared or clear_failed) else [])
                               + ([t("dash.speakers_auto_confirmed", count=cleared)] if cleared else [])
                               + ([t("dash.speakers_auto_not_cleared")] if clear_failed else []))
            # 確認は行を書き換えないので lines は空。取り消すと足した声紋が外れ、識別で付いた印が戻る
            relabeled = {label: [p.timestamp for p in parsed_lines if p.speaker_label == label] for label in mapping}
            mixed = {label: [p.timestamp for p in parsed_lines if p.speaker_label
                             and label.removesuffix(TENTATIVE_MARK) in (mixed_parts(p.speaker_label) or ())]
                     for label in mapping}
            records = [NamingRecord.new(label, decided[label].name.value, decided[label].person, relabeled.get(label, []),
                                        outcome.added.get(label, []), outcome.removed.get(label, []),
                                        auto_rows.get(label, []), mixed.get(label, []))
                       for label in [*mapping, *sorted(confirmed)]]
            try:  # 名前付け自体は済んでいる。履歴だけ残せなくても成功として返す
                if not append_history(t_path, records):
                    records = []
            except (NamingHistoryError, OSError) as e:
                logger.error("名前付けの履歴を残せない: %s", e)
                message += " " + t("dash.naming_history_not_saved")
                records = []
        self._remember(decided.values())
        # history_ids は /next の「元に戻す」が /api/speakers/undo に渡す（残せなかったときは空）
        self._send_json({"status": "ok", "renamed": renamed, "enrolled": outcome.counts,
                         "has_summary": self._has_summary(t_path), "message": message,
                         "history_ids": [r.id for r in records]})

    def _assign_lines(self) -> None:
        """POST /api/speakers/assign-lines — 選んだ行だけ別の話者（人・会社名・役割名）に付け替える"""
        if (data := read_local_json_body(self, "speakers")) is not None:
            self._assign_lines_with(data)

    def _assign_lines_with(self, data: dict) -> None:
        """録音中の会議なら仮登録だけする。そのとき空の name は、選んだ行の仮登録の取り消し"""
        t_path = self._speaker_transcript_path(data.get("file"))
        if t_path is None:
            self._speaker_error("dash.transcript_not_found")
            return
        raw_lines = data.get("lines")
        if (not isinstance(raw_lines, list) or not raw_lines
                or not all(isinstance(x, dict) and isinstance(x.get("ts"), str) and isinstance(x.get("label"), str)
                           for x in raw_lines)):
            self._speaker_error("dash.speakers_invalid")
            return
        targets = {(x["ts"], x["label"]) for x in raw_lines}
        scope = data.get("scope", "lines")
        if (scope not in ("lines", "range")
                or any(label == Speaker.CLAUDE.value for _, label in targets)):
            self._speaker_error("dash.speakers_invalid")
            return
        assign = {k: data[k] for k in ("name", "group", "person") if k in data}
        cancel = data.get("name") == ""

        def provisional(p: ProvisionalNaming) -> ProvisionalNaming | None:
            lines = self._read_lines(t_path)
            picked = (range_targets(lines, targets) if scope == "range" else targets) or set()
            picked &= relabelable_keys(lines)
            return p.with_lines(picked, None if cancel else assign) if picked else None
        if not cancel:
            try:
                parse_assignment(assign)
            except ValueError:
                self._speaker_error("dash.speakers_invalid_name")
                return
        if self._save_provisional(t_path, provisional):
            return
        d = self._decide_one(assign)
        if d is None:
            return
        with self.recorder.transcript_lock:
            lines = self._read_lines(t_path)
            if self._is_active_transcript(t_path):
                self._speaker_error("dash.speakers_active")
                return
            if self.recorder.is_translating(t_path):
                self._speaker_error("dash.speakers_translating")
                return
            if scope == "range":  # 2 行の間にある相手側の行すべて（話者は問わない）
                if (ranged := range_targets(lines, targets)) is None:
                    self._speaker_error("dash.speakers_invalid")
                    return
                targets = ranged
            pick_line = line_target_picker(targets, d.name.value)
            if relabel_lines_where(lines, pick_line)[1] == 0:
                self._speaker_error("dash.speakers_invalid")
                return
            named = {s.label for s in summarize_labels(lines) if s.named}
            outcome = self._enroll(t_path, lines, lambda v: d if (v.timestamp, v.label) in targets else None, named)
            if outcome is None:
                self._speaker_error("dash.voiceprint_store_error")
                return
            try:
                renamed = self._apply_relabel(t_path, lines, pick_line,
                                              lambda e: d.name.value if (e.timestamp, e.label) in targets else None)
            except OSError as e:
                logger.error("話者を書き込めない: %s", e)
                self._speaker_error("dash.speakers_write_error")
                return
        self._remember([d])
        self._send_json({"status": "ok", "renamed": renamed, "enrolled": outcome.counts,
                         "has_summary": self._has_summary(t_path),
                         "message": t("dash.speakers_relabel_saved", count=renamed)})

    def _enroll(self, t_path: str, lines: list[str], decide: Callable[[VoiceEntry], Decision | None],
                named: set[str]) -> EnrollOutcome | None:
        """付け替える行の埋め込みを、元の人から外し、新しいラベルが個人なら足す。ストアを読み書きできなければ None"""
        cfg = load_config()
        if not cfg.get("speaker_enrollment", False):
            return EnrollOutcome()
        min_sec = voiceprint_number(cfg, "voiceprint_min_sec")
        source = os.path.basename(t_path)
        # transcript に今もある行の埋め込みだけ（切り出しで移った行や書き換え済みの古い項目を除く）
        present = {(p.timestamp, p.speaker_label) for ln in lines if (p := TranscriptLine.parse(ln))}
        add: dict[PersonName, list[VoiceSample]] = defaultdict(list)
        remove: dict[str, set[tuple[str, str]]] = defaultdict(set)
        label_of: dict[tuple[str, tuple[str, str]], str] = {}  # (人, キー) → 元のラベル
        for v in read_voices(t_path):
            d = decide(v)
            if d is None or (v.timestamp, v.label) not in present:
                continue
            if v.label in named:
                remove[v.label].add((source, v.timestamp))
            if d.person and v.sample and not v.no_enroll and (v.duration is None or v.duration >= min_sec):
                add[d.name].append(VoiceSample(v.embedding, v.timestamp, source))
                label_of[(d.name.value, (source, v.timestamp))] = v.label
        if not add and not remove:
            return EnrollOutcome()
        try:
            change = VoiceprintStore().update(dict(add), dict(remove))
        except (VoiceprintStoreError, OSError) as e:
            logger.error("声紋を保存できない: %s", e)
            return None
        # 履歴には実際に足した・外したものだけ残す。取り消しが、元々なかった声紋を作ったり、前からあった声紋を消したりしないように
        added: dict[str, list[str]] = defaultdict(list)
        for person, keys in change.added.items():
            for key in sorted(keys):
                added[label_of[(person, key)]].append(key[1])
        return EnrollOutcome(dict(added), {label: sorted(ts for _, ts in keys) for label, keys in change.removed.items()},
                             {p.value: len(s) for p, s in add.items()})

    def _apply_relabel(self, t_path: str, lines: list[str], pick_line: Callable[[TranscriptLine], str | None],
                       pick_voice: Callable[[VoiceEntry], str | None]) -> int:
        """transcript・翻訳・サイドカーのラベルを書き換え、書き換えた transcript の行数を返す"""
        new_lines, renamed = relabel_lines_where(lines, pick_line)
        old_offset = self._read_translate_offset(t_path)
        self._atomic_write_lines(t_path, new_lines)
        self.recorder.rewrite_journal.record_rewrite(
            t_path, TranscriptRewrite(tuple(lines), tuple(range(len(lines))), tuple(new_lines)))
        if old_offset is not None:
            self._write_translate_offset(t_path, remap_offset(lines, new_lines, old_offset))
        translations = self._translation_paths(t_path)
        for tr in translations:
            tr_lines, n = relabel_lines_where(self._read_lines(tr), pick_line)
            if n:
                self._atomic_write_lines(tr, tr_lines)
        # サイドカーも書き換える。残すと後で同じ 相手X が振られたとき古い人の声が混ざる
        voice_lines = relabeled_voice_lines_where(t_path, pick_voice)
        vp = voices_path(t_path)
        if voice_lines is not None and vp:
            self._atomic_write_lines(vp, voice_lines)
        self._reset_watch_offsets([("transcript", t_path)] + [("translation", p) for p in translations], [])
        return renamed

    def _undo_naming(self) -> None:
        """POST /api/speakers/undo — 名前付け 1 件を取り消す。今も付けた名前のままの行だけ元のラベルに戻し、
        足した声紋を外し、元の人から外した声紋を戻す（削除ボタンで消された人には戻さない）"""
        data = read_local_json_body(self, "speakers")
        if data is None:
            return
        t_path = self._speaker_transcript_path(data.get("file"))
        if t_path is None:
            self._speaker_error("dash.transcript_not_found")
            return
        record_id = data.get("id")
        if not isinstance(record_id, str) or not record_id:
            self._speaker_error("dash.speakers_invalid")
            return
        try:
            entries, _ = self._speaker_book(strict=True)
        except SpeakerNameBookError:
            self._speaker_error("dash.speaker_book_error")
            return
        with self.recorder.transcript_lock:
            if self._is_active_transcript(t_path):
                self._speaker_error("dash.speakers_active")
                return
            if self.recorder.is_translating(t_path):
                self._speaker_error("dash.speakers_translating")
                return
            try:
                rec = next((r for r in read_history(t_path) if r.id == record_id and not r.undone), None)
            except NamingHistoryError:
                self._speaker_error("dash.naming_history_error")
                return
            if rec is None:
                self._speaker_error("dash.speakers_invalid")
                return
            store = VoiceprintStore()
            try:
                people = store.people()
            except VoiceprintStoreError:
                self._speaker_error("dash.voiceprint_store_error")
                return
            lines = self._read_lines(t_path)
            targets, mixed = set(rec.lines), set(rec.mixed)

            def old_label(ts: str, label: str) -> str | None:
                if label == rec.name:
                    return rec.label if ts in targets else None
                return replace_mixed_part(label, rec.name, rec.label) if ts in mixed else None

            def pick_line(tl: TranscriptLine) -> str | None:
                return old_label(tl.timestamp, tl.speaker_label) if tl.speaker_label else None
            reverted = {p.timestamp for ln in lines if (p := TranscriptLine.parse(ln)) and pick_line(p)}
            source = os.path.basename(t_path)
            # 名簿にもストアにもいない＝削除ボタンで消された人、noenroll＝塊の「消す」で消したサンプル。
            # 明示的に消した生体情報は戻さない。戻すのは既にあったデータなので speaker_enrollment には関係なく戻す
            entry = entries.get(rec.label)
            restore = [VoiceSample(v.embedding, v.timestamp, source) for v in read_voices(t_path)
                       if v.timestamp in reverted and v.timestamp in rec.removed and v.label == rec.name
                       and not v.no_enroll] \
                if (entry.person if entry else rec.label in people) else []
            remove = {rec.name: {(source, ts) for ts in rec.added}} if rec.added else {}
            try:
                change = store.update({PersonName(rec.label): restore} if restore else {}, remove) \
                    if remove or restore else StoreChange()
            except (VoiceprintStoreError, OSError) as e:
                logger.error("声紋を保存できない: %s", e)
                self._speaker_error("dash.voiceprint_store_error")
                return
            try:
                restored = self._apply_relabel(
                    t_path, lines, pick_line,
                    lambda e: old_label(e.timestamp, e.label)) if reverted else 0
                # 印を戻さないと、後のグループ変更などで確認していない行が声紋に足されてしまう
                if rec.auto_cleared:
                    set_auto(t_path, rec.label, set(rec.auto_cleared))
                mark_undone(t_path, rec.id)
            except (OSError, NamingHistoryError) as e:
                logger.error("取り消しを書き込めない: %s", e)
                self._speaker_error("dash.speakers_write_error")
                return
        removed, lost = len(change.removed.get(rec.name, ())), len(rec.added) - len(change.removed.get(rec.name, ()))
        given_back = len(change.added.get(rec.label, ()))
        message = " ".join([t("dash.naming_undone", label=rec.label, lines=restored, removed=removed)]
                           + ([t("dash.naming_undo_restored", count=given_back)] if given_back else [])
                           + ([t("dash.naming_undo_lost", count=lost)] if lost else []))
        self._send_json({"status": "ok", "restored_lines": restored, "removed_samples": removed,
                         "restored_samples": given_back, "lost_samples": lost,
                         "has_summary": self._has_summary(t_path), "message": message})

    def _serve_voiceprints(self) -> None:
        """GET /api/voiceprints — 登録済みの人と件数"""
        try:
            people = VoiceprintStore().people()
        except VoiceprintStoreError:
            self._speaker_error("dash.voiceprint_store_error")
            return
        self._send_json({"status": "ok", "people": [{"name": n, "count": c} for n, c in people.items()]})

    def _delete_voiceprint(self) -> None:
        """POST /api/voiceprints/delete — その人の声紋と名簿の名前と、各サイドカーに残る名前付きの埋め込みを全部消す"""
        data = read_local_json_body(self, "voiceprints")
        if data is None:
            return
        name = data.get("name")
        if not isinstance(name, str) or not name:
            self._speaker_error("dash.speakers_invalid")
            return
        try:
            deleted = VoiceprintStore().delete(name)
        except (VoiceprintStoreError, OSError):
            self._speaker_error("dash.voiceprint_store_error")
            return
        try:
            name_removed = SpeakerNameBook().remove(name)
        except (SpeakerNameBookError, OSError) as e:
            logger.warning("名前を名簿から消せない: %s", e)
            name_removed = False
        self._send_json({"status": "ok", "deleted": deleted, "name_removed": name_removed,
                         "sidecar_entries_removed": self._purge_sidecar_label(name)})

    def _purge_sidecar_label(self, name: str) -> int:
        """全サイドカーから name の埋め込みを消し、消した件数を返す"""
        removed = 0
        with self.recorder.transcript_lock:
            for f, vp in sorted(TranscriptLayout.from_config(root=self.recorder._output_dir).files().items()):
                if not f.endswith(".voices.jsonl"):
                    continue
                try:
                    kept = voice_lines_without_label(vp, name)
                    if kept is None:
                        continue
                    n = len(self._read_lines(vp)) - len(kept)
                    self._atomic_write_lines(vp, kept)
                    removed += n
                except OSError as e:
                    logger.error("サイドカーから声紋を消せない: %s", e)
        return removed
