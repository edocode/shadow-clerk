"""Shadow-clerk daemon: レコーダー文字起こし・実行ループ ミックスイン

翻訳ループ・中間翻訳・LLMクエリは _daemon_recorder_translate.py 参照。
"""
from __future__ import annotations
import json
import logging
import os
import queue
import re
import threading
import time
from http.server import ThreadingHTTPServer
from typing import Any

import numpy as np

from shadow_clerk.i18n import t
from shadow_clerk._daemon_constants import (
    PRONOUNCE_MIN_CLEAR_SEC, SAMPLE_RATE, SELF_BASELINE_MIN, SELF_ENROLL_SEC, SELF_VOICEPRINT_INTERVAL_SEC,
    SELF_VOICEPRINT_MAX, SESSION_FILE,
    SHUTDOWN_JOIN_BUDGET_SEC,
    _HAS_PYNPUT, _HAS_EVDEV,
)
from shadow_clerk._daemon_config import load_config

from shadow_clerk._daemon_vad import VADSegmenter
from shadow_clerk._daemon_transcriber import Transcriber
from shadow_clerk._daemon_dashboard import LogBuffer, FileWatcher, DashboardHandler
from shadow_clerk.domain import Speaker, TranscriptLine
from shadow_clerk._daemon_kana_hint import KanaHinter
from shadow_clerk._daemon_pronounce import PronounceDriver
from shadow_clerk._daemon_speaker_diarization import Identification
from shadow_clerk._daemon_talk import TalkDriver
from shadow_clerk._daemon_voice_sidecar import append_voice
from shadow_clerk._daemon_voiceprint_clusters import majority_shape, voiceprint_number
from shadow_clerk._daemon_voiceprint_match import is_own_voice, resolve_label
from shadow_clerk.domain.voiceprint import (
    TENTATIVE_MARK, PersonName, SampleOrigin, SampleStatus, VoiceSample, mixed_label,
)
from shadow_clerk._transcript_attendees import read_attendees

logger = logging.getLogger("shadow-clerk")


class _RecorderTranscribeMixin:
    """文字起こし・実行ループ ミックスイン"""

    # 短いノイズ語フィルタ: 3文字以内、かな/カナ開始、小書きかな/カナ終了
    _SMALL_KANA = set("ぁぃぅぇぉっゃゅょゎゕゖァィゥェォッャュョヮヵヶ")
    _KANA_START = re.compile(r"^[\u3041-\u3096\u30A1-\u30F6]")
    # 半濁音 + ン/ん パターン（「ピン」「プン」等の効果音）
    _HANDAKUON_N = re.compile(r"^[パピプペポぱぴぷぺぽ][ンん]$")
    # 単独のかな/カナ（「あ」「い」「フ」等）
    _SINGLE_KANA = re.compile(r"^[\u3041-\u3096\u30A1-\u30F6]$")
    # 同じかなの繰り返し（「フフ」「ハハ」「ああ」等の笑い声・フィラー）
    _REPEATED_KANA = re.compile(r"^([\u3041-\u3096\u30A1-\u30F6])\1+$")
    # 短いフィラー語（「はあ」「ふう」等）
    _SHORT_FILLERS = frozenset({
        "はあ", "はぁ", "ハア", "ハァ",
        "ふう", "ふぅ", "フウ", "フゥ",
        "ほう", "ほぅ", "ホウ", "ホゥ",
    })
    # 末尾句読点（Whisper が付加することがある）
    _TRAILING_PUNCT = re.compile(r"[。、！？\.,!?\s]+$")

    def _append_transcript_line(self, tl: TranscriptLine) -> None:
        """transcript に1行追記する。日付が変わって output_path が切り替わっても、書く時点の値を使う"""
        with self.transcript_lock:
            with open(self.output_path, "a", encoding="utf-8") as f:
                f.write(tl.format())
                f.flush()

    def _append_voice(self, timestamp: str, label: str, embedding: Any, duration: float | None = None,
                      cluster: str | None = None, auto: bool = False,
                      sample: bool = True, mixed: tuple[str, str] | None = None) -> None:
        """声紋サイドカーに追記する。名前付け・声紋削除の書き換えと同じ transcript_lock で直列化する"""
        with self.transcript_lock:
            append_voice(self.output_path, timestamp, label, embedding, duration, cluster=cluster, auto=auto,
                         sample=sample, mixed=mixed)

    def _resolve_display_label(self, cluster_label: str) -> tuple[str, bool]:
        """会議内クラスタを声紋と照合した (表示ラベル, 名前が付いたか)。

        クラスタに発話が入るたびに照合し直す。声紋ストアが読めない等の失敗では識別せず
        会議内ラベルのまま返し、warning は transcript（会議）ごとに 1 回だけ出す
        """
        try:
            label = resolve_label(cluster_label, self.diarizer.cluster_embeddings(cluster_label),
                                  self.voiceprints.candidate_pools(), read_attendees(self.output_path),
                                  str(load_config().get("self_name") or "").strip())
        except Exception as e:
            if self._voiceprint_warned_path != self.output_path:
                self._voiceprint_warned_path = self.output_path
                logger.warning("声紋照合できないので会議内ラベルのまま書く: %s", e)
            return cluster_label, False
        return label, label != cluster_label

    def _write_identified(self, result: Identification, timestamp: str, duration: float) -> str:
        """話者分離の結果から表示ラベルを決めて返す。声紋の登録が有効ならサイドカーにも残す"""
        enrollment = load_config().get("speaker_enrollment", False)
        label, auto = self._resolve_display_label(result.label) if enrollment else (result.label, False)
        mixed: tuple[str, str] | None = None
        if result.second:
            other, other_auto = self._resolve_display_label(result.second) if enrollment else (result.second, False)
            # どちらも同じ人の名前になるなら、1 人が 2 つのラベルに割れているだけ
            if label.removesuffix(TENTATIVE_MARK) != other.removesuffix(TENTATIVE_MARK):
                label, auto, mixed = mixed_label(label, other), auto or other_auto, (result.label, result.second)
        if enrollment:
            self._append_voice(timestamp, label, result.embedding, duration, cluster=result.label, auto=auto,
                               sample=result.sample, mixed=mixed)
        return label

    def start_self_enroll(self) -> None:
        """「自分の声を登録」: これから SELF_ENROLL_SEC 秒のマイクの声を、照合なしで自分の声紋の基準として取る"""
        self._self_enroll_until = time.monotonic() + SELF_ENROLL_SEC

    def _enroll_self_voice(self, segment: Any, timestamp: str) -> None:
        """自分の名前の設定があれば、マイクの声から自分の声紋を取る。
        会議室で他の人のマイク越しに届く自分の声にも名前が付き、書き出して他の人にも配れる。
        マイクには他の人の声も入るので、ふだんは基準に近く他の誰よりも自分に近い声だけを 1 分おきに取る。
        「自分の声を登録」を押した直後だけは、照合も間隔もなしに基準として取る"""
        cfg = load_config()
        if not (cfg.get("speaker_diarization") and cfg.get("speaker_enrollment")):
            return
        enrolling = time.monotonic() < self._self_enroll_until
        if ((not enrolling and time.monotonic() - self._self_voiceprint_at < SELF_VOICEPRINT_INTERVAL_SEC)
                or len(segment) / SAMPLE_RATE < voiceprint_number(cfg, "voiceprint_min_sec")):
            return
        try:
            name = PersonName(str(cfg.get("self_name") or "").strip())
        except ValueError:
            return
        self._self_voiceprint_at = time.monotonic()
        if (emb := self.diarizer.extract_embedding(segment)) is None:
            return
        try:
            if not (enrolling or self._sounds_like_me(name, emb)):
                return
            self.voiceprints.add_own_sample(name, VoiceSample(
                emb, timestamp, os.path.basename(self.output_path),
                origin=SampleOrigin.ENROLLED if enrolling else SampleOrigin.MIC), SELF_VOICEPRINT_MAX)
        except Exception as e:
            logger.warning("自分の声紋を保存できない: %s", e)

    def _sounds_like_me(self, name: PersonName, emb: Any) -> bool:
        """自動で取った分を除いた自分の声紋（基準）が SELF_BASELINE_MIN 件以上あり、その声に近いか"""
        own = [s.embedding for s in self.voiceprints.samples(name)
               if s.origin is not SampleOrigin.MIC and s.status is not SampleStatus.OUTLIER]
        if len(own) < SELF_BASELINE_MIN:
            return False
        others = {n: p for n, p in self.voiceprints.candidate_pools().items() if n != name.value}
        return is_own_voice(emb, np.stack([own[i] for i in majority_shape(own)]), others)

    @staticmethod
    def _is_noise_text(text: str) -> bool:
        """短いノイズ語（「あっ」「ピッ」「ピン」「フフ」「はあ」「あ」等）かどうか判定"""
        s = _RecorderTranscribeMixin._TRAILING_PUNCT.sub("", text.strip())
        if len(s) > 3 or len(s) == 0:
            return False
        if _RecorderTranscribeMixin._KANA_START.match(s) and s[-1] in _RecorderTranscribeMixin._SMALL_KANA:
            return True
        if _RecorderTranscribeMixin._HANDAKUON_N.match(s):
            return True
        if _RecorderTranscribeMixin._SINGLE_KANA.match(s):
            return True
        if _RecorderTranscribeMixin._REPEATED_KANA.match(s):
            return True
        if s in _RecorderTranscribeMixin._SHORT_FILLERS:
            return True
        return False

    @staticmethod
    def _should_skip_response(text: str, file_speaker: Speaker, last_speaker: Speaker | None) -> bool:
        """「はい」「いいえ」などの相手にたいする応答のみの発話を、直前が同じ話者の場合スキップ"""
        s = text.strip()
        if s not in ("はい", "いいえ", "ああ", "うん", "はー", "ひー", "ふー", "へー", "ほー", "あー", "いー", "うー", "えー", "おー"):
            return False
        # 直前の話者が別人なら記録する（= スキップしない）
        if last_speaker is not None and last_speaker != file_speaker:
            return False
        # 直前が同じ話者 or 不明 → スキップ
        return True

    def _process_transcribe_item(self, segment: Any, timestamp: str, seg_start: float, source: str,
                                 command_mode: bool, display_labels: dict[str, str],
                                 last_file_speaker: Speaker | None, pre_roll: float = 0.0) -> Speaker | None:
        """キューから取り出した1セグメントを文字起こし・書き込みし、更新後の直前話者を返す。
        seg_start は声の開始。音声はその pre_roll 秒前から始まる"""
        # ミュート中のソースと、talk mode が捨てるソース（Claude の声）はスキップ（コマンドモード中は除く）
        is_muted = ((source == "mic" and self.mute_mic) or (source == "monitor" and self.mute_monitor)
                    or self.talk.is_suppressed(source))
        if is_muted and not command_mode:
            logger.debug("%s ミュート中、スキップ", source)
            return last_file_speaker

        duration = len(segment) / SAMPLE_RATE
        display_speaker = display_labels.get(source, source)
        logger.info("文字起こし中 (%s, %.1f秒)...", display_speaker, duration)

        text = self.transcriber.transcribe(segment)
        if not text.strip():
            logger.debug("空テキスト、スキップ")
            return last_file_speaker

        # mic ソースからの音声コマンド検出
        if source == "mic":
            if command_mode:
                config = load_config()
                if config.get("api_endpoint") and config.get("llm_provider") != "claude":
                    # LLM ベースマッチング（別スレッドで実行）
                    threading.Thread(
                        target=self._llm_match_and_execute,
                        args=(text.strip(),),
                        name="cmd-match", daemon=True,
                    ).start()
                else:
                    # spell-check → 正規表現マッチング
                    threading.Thread(
                        target=self._spell_and_match,
                        args=(text.strip(), timestamp, display_speaker),
                        name="cmd-spell-match", daemon=True,
                    ).start()
                return last_file_speaker
            # プレフィックス/サフィックス検出 → 誤字訂正経由でマッチング
            prefix_body = self._extract_command_body(text)
            if prefix_body is not None:
                config = load_config()
                if config.get("api_endpoint") and config.get("llm_provider") != "claude":
                    threading.Thread(
                        target=self._llm_match_and_execute,
                        args=(prefix_body,),
                        name="cmd-match", daemon=True,
                    ).start()
                else:
                    threading.Thread(
                        target=self._spell_and_match,
                        args=(prefix_body, timestamp, display_speaker),
                        name="cmd-spell-match", daemon=True,
                    ).start()
                return last_file_speaker

        # 日付変更チェック（セッション中でなく、明示的 output 指定でない場合のみ）
        with self.transcript_lock:  # 会議の開始・終了（録音先と SESSION_FILE の切り替え）の途中を見ない
            if not self._explicit_output and not os.path.exists(SESSION_FILE):
                new_path = self._get_default_output()
                if new_path != self.output_path:
                    logger.info("日付変更検出、出力先切り替え: %s", new_path)
                    self.output_path = new_path

        if self.talk.uses_glossary:
            text = self.word_replacer.apply(text, self.transcriber.language)
        if self.talk.is_echo(source, seg_start, seg_start + duration, text):
            logger.debug("talk: Claude 自身の声として捨てる: %r", text.strip())
            self._clear_interim(source)
            return last_file_speaker
        # 発音フィードバック。お手本の読み上げと重なるセグメントは渡さない（設計書 §8.1）。
        # talk.active も見る: arm は TTL（5分）の間生きるので、talk mode を止めたあとの /api/say は
        # gate フックの無い使い捨てプレーヤーで鳴り、お手本を学習者の発話として解析してしまう。
        # ここで止めれば talk mode 外ではワーカーにセグメントが届かない。
        # ノイズフィルタより前に置く: 相槌として捨てる行も、課題の発話かは Claude が asr_text で判断する。
        # transcript 行の書き込みより前でもある（skill が行を見て poll するとき pending が増えている）
        # 重なる部分だけを切り落とし、残りが短すぎるときだけ捨てる（_PlaybackSpan.clear_part）。
        # 重なりは声の開始から見る。お手本の直後に言い始めるとプリロールだけが tail に掛かり、
        # そこを切ると文頭の弱い子音（θ など）が消える
        try:
            if source == "mic" and self.talk.active:
                audio = (seg_start - pre_roll, seg_start - pre_roll + duration)
                voice = (seg_start, audio[1])
                if trimmed := self.talk.clear_part(*voice) != voice:
                    lo, hi = self.talk.clear_part(*audio)
                else:
                    lo, hi = audio
                if not trimmed or hi - lo >= PRONOUNCE_MIN_CLEAR_SEC:
                    if trimmed:
                        logger.info("pronounce: 読み上げと重なる %.1f秒を除き、%.1f秒を渡します: %r",
                                    duration - (hi - lo), hi - lo, text.strip())
                    self.pronounce.offer(segment[round((lo - audio[0]) * SAMPLE_RATE):
                                                 round((hi - audio[0]) * SAMPLE_RATE)],
                                         timestamp, text.strip(), trimmed=trimmed)
                else:
                    # skill からは「attempt が来ない」としか見えないので、捨てた事実を残す
                    logger.info("pronounce: 読み上げと重なるセグメント (%.1f秒、重ならない部分 %.1f秒) は渡しません: %r",
                                duration, hi - lo, text.strip())
        except Exception as e:   # 文字起こしを止めない（設計書 §10）。条件式の評価も含めて守る
            logger.warning("pronounce: セグメントを渡せませんでした: %s", e)
        file_speaker = Speaker.from_source(source)

        # ノイズフィルタ: 短い感嘆語（「あっ」「ピッ」等）
        if self._is_noise_text(text):
            logger.debug("ノイズフィルタ: %r をスキップ", text.strip())
            return last_file_speaker
        # はい/いいえフィルタ: 直前が同じ話者ならスキップ
        # talk mode では Claude の行がこのループの外で書かれる。直前は Claude として扱わないと、
        # Claude の質問への「はい」が同じ話者の繰り返しとして捨てられ、会話が止まる
        last_speaker = Speaker.CLAUDE if self.talk.active else last_file_speaker
        if self._should_skip_response(text, file_speaker, last_speaker):
            logger.debug("応答フィルタ: %r (speaker=%s) をスキップ", text.strip(), file_speaker)
            return last_file_speaker

        speaker_label: str | None = None
        if file_speaker == Speaker.OTHER and load_config().get("speaker_diarization", False):
            self.diarizer.bind_output(self.output_path)
            result = self.diarizer.identify_speaker(segment)
            speaker_label = "相手?" if result is None else self._write_identified(result, timestamp, duration)
        elif file_speaker == Speaker.SELF and not self.talk.active:
            self._enroll_self_voice(segment, timestamp)
        # 聞き間違いの目印。捨てる行の分まで計算しないよう、フィルタを通った後に付ける
        text = self.kana_hint.annotate(text, segment, self.transcriber.language)
        tl = TranscriptLine(timestamp=timestamp, speaker=file_speaker, text=text,
                            speaker_label=speaker_label)
        self._append_transcript_line(tl)
        if file_speaker == Speaker.SELF:
            self.talk.on_self_line(tl)
        else:
            self.talk.on_other_line(tl)
        effective_speaker = speaker_label if speaker_label else display_speaker
        display_line = f"[{timestamp}] [{effective_speaker}] {text}"
        logger.info("%s", display_line)
        self._clear_interim(source)
        return file_speaker

    def _clear_interim(self, source: str) -> None:
        if hasattr(self, "_file_watcher"):
            self._file_watcher._broadcast("interim_clear", json.dumps({"source": source}, ensure_ascii=False))

    def _transcribe_thread(self) -> None:
        """文字起こしスレッド"""
        logger.info("文字起こしスレッド開始")
        try:
            self.transcriber.load_model()
        except Exception:  # pylint: disable=broad-except  # スレッドを残す。セグメントが来るたびに読み直す
            logger.exception("モデルを読み込めません。発話が来たら読み直します")

        # ターミナル表示用ラベル（i18n 対応）
        display_labels = {"mic": t("speaker.mic"), "monitor": t("speaker.monitor")}
        last_file_speaker: Speaker | None = None  # 直前に書き込んだ話者（はい/いいえフィルタ用）

        while not self.stop_event.is_set():
            try:
                segment, timestamp, source, command_mode, seg_start, pre_roll = self.transcribe_queue.get(timeout=1.0)
            except queue.Empty:
                continue
            try:
                last_file_speaker = self._process_transcribe_item(
                    segment, timestamp, seg_start, source, command_mode, display_labels, last_file_speaker, pre_roll)
            except Exception:
                # ここでスレッドが死ぬと以降の文字起こしが無言で全停止するため、
                # セグメント単位でエラーを記録して継続する
                logger.exception("文字起こし処理でエラー、セグメントをスキップして継続します")
            self.talk.clear_interim(source)

        # キュー残りを処理（VAD スレッドの flush がまだ put していない可能性があるため猶予付き）
        while True:
            try:
                segment, timestamp, source, _, seg_start, _ = self.transcribe_queue.get(timeout=2.0)
            except queue.Empty:
                break
            if self.talk.is_suppressed(source):
                continue
            try:
                file_speaker = Speaker.from_source(source)
                display_speaker = display_labels.get(source, source)
                text = self.transcriber.transcribe(segment)
                if text.strip():
                    if self.talk.uses_glossary:
                        text = self.word_replacer.apply(text, self.transcriber.language)
                    if self.talk.is_echo(source, seg_start, seg_start + len(segment) / SAMPLE_RATE, text):
                        continue
                    if self._is_noise_text(text):
                        continue
                    if self._should_skip_response(text, file_speaker, last_file_speaker):
                        continue
                    tl = TranscriptLine(timestamp=timestamp, speaker=file_speaker, text=text)
                    self._append_transcript_line(tl)
                    last_file_speaker = file_speaker
                    display_line = f"[{timestamp}] [{display_speaker}] {text}"
                    logger.info("%s", display_line)
            except Exception:
                logger.exception("終了時の文字起こし処理でエラー、スキップします")

    def _interim_transcribe_thread(self) -> None:
        """中間文字起こしスレッド（interim_transcription 有効時か届け先ありの talk mode 中だけモデルをロード）"""
        display_labels = {"mic": t("speaker.mic"), "monitor": t("speaker.monitor")}
        interim_transcriber = None
        interim_model_name = None
        interim_ja_asr = None
        interim_engine = None
        current_seq: dict[str, int] = {}  # source ごとの最新 seq

        while not self.stop_event.is_set():
            config = load_config()
            show = config.get("interim_transcription", False)
            # talk mode 中は、誰が何を話しているかを Claude に先に渡すため表示が無効でも動かす
            if not (show or self.talk.active):
                # 無効中はモデルをロードせず待機
                self.stop_event.wait(timeout=2.0)
                continue

            # 有効化されたらモデルを遅延ロード（モデル変更時は再ロード）
            model_name = config.get("interim_model", "tiny")
            ja_asr = config.get("interim_japanese_asr_model", "default")
            engine = config.get("interim_asr_engine", "whisper")
            if (interim_transcriber is None or interim_model_name != model_name
                    or interim_ja_asr != ja_asr or interim_engine != engine):
                logger.info("中間文字起こし: %s モデル読み込み中...", model_name)
                interim_transcriber = Transcriber(
                    model_size=model_name,
                    language=self.transcriber.language,
                    initial_prompt=self.transcriber.initial_prompt,
                    beam_size=1,
                    compute_type=config.get("whisper_compute_type", "int8"),
                    device=config.get("whisper_device", "cpu"),
                    ja_asr_config_key="interim_japanese_asr_model",
                    engine_config_key="interim_asr_engine",
                    label="interim",
                )
                interim_transcriber.load_model()
                interim_model_name = model_name
                interim_ja_asr = ja_asr
                interim_engine = engine
                logger.info("中間文字起こし: %s モデル読み込み完了", model_name)
            # 言語同期
            if interim_transcriber.language != self.transcriber.language:
                interim_transcriber.language = self.transcriber.language
                interim_transcriber.ensure_model_for_language()

            try:
                audio_segment, timestamp, source, seq = self.interim_queue.get(timeout=1.0)
            except queue.Empty:
                continue

            # stale チェック
            if seq < current_seq.get(source, 0):
                continue
            current_seq[source] = seq

            try:
                text = interim_transcriber.transcribe(audio_segment).strip()
                if text:
                    self.talk.on_interim(source, text)
                # ダッシュボードの途中表示は monitor だけ（mic の中間は talk mode で Claude に渡すためのもの）
                if text and show and source == "monitor" and hasattr(self, "_file_watcher"):
                    speaker = display_labels.get(source, source)
                    self._file_watcher._broadcast("interim_transcript", json.dumps(
                        {"source": source, "speaker": speaker, "text": text,
                         "timestamp": timestamp}, ensure_ascii=False))
                    # リアルタイム翻訳キューに投入（最新のみ保持）
                    try:
                        self._interim_translate_queue.put_nowait(
                            (text, source, speaker, timestamp, seq))
                    except queue.Full:
                        pass
            except Exception as e:
                logger.debug("中間文字起こしエラー: %s", e)

    def run(self) -> None:
        """メイン実行"""
        self._setup_signal_handlers()

        # LogBuffer をロガーに追加
        self._log_buffer = LogBuffer()
        self._log_buffer.setFormatter(logging.Formatter(
            "%(asctime)s [%(name)s] %(levelname)s: %(message)s",
            datefmt="%H:%M:%S"))
        logging.getLogger().addHandler(self._log_buffer)

        logger.info("Shadow-clerk recorder 開始")
        logger.info("バックエンド: %s", self.backend_name)
        logger.info("出力先: %s", self.output_path)
        logger.info("モデル: %s", self.args.model)
        logger.info("言語: %s", self.args.language or "auto")
        from shadow_clerk import is_microsoft_store_python
        if is_microsoft_store_python():
            logger.warning(
                "Microsoft Store 版 Python を検出。データディレクトリは "
                "AppContainer サンドボックス内 (%LOCALAPPDATA%\\Packages\\"
                "PythonSoftwareFoundation.Python.X.YY_*\\LocalCache\\Roaming\\"
                "shadow-clerk) に作られ、Python マイナーバージョンが変わると "
                "別パスに移ります。uv 管理 Python (`uv python install` + "
                "`uv tool install --python 3.13 ...`) か python.org 版 Python "
                "の使用を推奨。SHADOW_CLERK_DATA_DIR で固定パスへ強制も可")
        logger.info(t("rec.recording"))
        logger.info(t("rec.output", path=self.output_path))

        self.talk = TalkDriver(self._append_transcript_line, heard_language=lambda: self.transcriber.language,
                               monitor_muted=lambda: self.mute_monitor)
        self.pronounce = PronounceDriver()
        self.kana_hint = KanaHinter()
        self.mic_segmenter = VADSegmenter()
        self.monitor_segmenter = VADSegmenter()

        threads = [
            threading.Thread(target=self._audio_capture_thread, name="audio-capture", daemon=True),
            threading.Thread(
                target=self._vad_thread_for_queue,
                args=(self.mic_queue, self.mic_segmenter, "mic"),
                name="vad-mic", daemon=True,
            ),
            threading.Thread(
                target=self._vad_thread_for_queue,
                args=(self.monitor_queue, self.monitor_segmenter, "monitor"),
                name="vad-monitor", daemon=True,
            ),
            threading.Thread(target=self._transcribe_thread, name="transcribe", daemon=True),
            threading.Thread(target=self._interim_transcribe_thread, name="interim-transcribe", daemon=True),
            threading.Thread(target=self._interim_translate_thread, name="interim-translate", daemon=True),
        ]

        # Push-to-Talk キーリスナー（Wayland → evdev、X11 → pynput）
        if self._voice_command_key:
            is_wayland = os.environ.get("XDG_SESSION_TYPE") == "wayland"
            if is_wayland and _HAS_EVDEV:
                threads.append(
                    threading.Thread(target=self._key_listener_thread_evdev, name="key-listener", daemon=True),
                )
            elif _HAS_PYNPUT:
                threads.append(
                    threading.Thread(target=self._key_listener_thread, name="key-listener", daemon=True),
                )
            elif _HAS_EVDEV:
                # X11 でも pynput がなければ evdev にフォールバック
                threads.append(
                    threading.Thread(target=self._key_listener_thread_evdev, name="key-listener", daemon=True),
                )
            else:
                logger.warning("Push-to-Talk に必要なパッケージがありません。"
                               " Wayland: 'uv pip install evdev' + input グループ追加、"
                               " X11: 'uv pip install pynput'")

        # ダッシュボード
        if getattr(self.args, "dashboard", True):
            self._file_watcher = FileWatcher(self, self._log_buffer)
            threads.append(self._file_watcher)

            DashboardHandler.recorder = self
            DashboardHandler.log_buffer = self._log_buffer
            DashboardHandler.file_watcher = self._file_watcher

            # Console の差分は既存の SSE に相乗りする
            from shadow_clerk._daemon_console import get_console
            from shadow_clerk.domain import ConsoleRole
            for role in ConsoleRole:
                get_console(role).set_broadcaster(self._file_watcher._broadcast)
            # 練習言語の文をブラウザで読ませる talk_speak も同じ SSE で送る
            self.talk.set_broadcaster(self._file_watcher._broadcast)

            port = getattr(self.args, "dashboard_port", 8765)
            # 子（AI アシスタント）が API を叩けるよう、実際のポートを教える
            for role in ConsoleRole:
                get_console(role).set_dashboard_url(f"http://localhost:{port}")
            ThreadingHTTPServer.allow_reuse_address = True

            class _QuietServer(ThreadingHTTPServer):
                def handle_error(self, request: Any, client_address: Any) -> None:
                    # ブラウザの接続切断は害がないので、ConnectionError 系は静かに無視する
                    import sys as _sys
                    exc = _sys.exc_info()[1]
                    if isinstance(exc, (ConnectionError, BrokenPipeError, TimeoutError)):
                        logger.debug("dashboard 接続切断: %s", exc)
                        return
                    super().handle_error(request, client_address)

            # 既定は loopback だけ。LAN に見せるのは --dashboard-host 0.0.0.0 を明示したときのみ
            host = getattr(self.args, "dashboard_host", "127.0.0.1")
            self._dashboard_server = _QuietServer((host, port), DashboardHandler)
            threads.append(threading.Thread(
                target=self._dashboard_server.serve_forever,
                name="dashboard", daemon=True))
            logger.info("ダッシュボード: http://localhost:%d", port)

        for th in threads:
            th.start()

        # メインスレッドで待機
        try:
            while not self.stop_event.is_set():
                self.stop_event.wait(timeout=0.5)
        except KeyboardInterrupt:
            self.stop_event.set()

        self.talk.stop()
        logger.info("スレッド終了待機中...")
        # serve_forever は stop_event を見ないので、明示的に止めない限り
        # join は必ずタイムアウトぶん待たされる
        server = getattr(self, "_dashboard_server", None)
        if server is not None:
            server.shutdown()
        # monitor-backend は遅延起動で threads に載らないが、join しないと
        # pw-record/parec の子プロセスが finally を通らず取り残される。
        # 個別に上限を置くと応答しないスレッドの数だけ待ち時間が積み上がるので、
        # 全体の期限で打ち切る
        deadline = time.monotonic() + SHUTDOWN_JOIN_BUDGET_SEC
        for th in threads + [self._monitor_backend]:
            if th is not None:
                th.join(timeout=max(0.0, deadline - time.monotonic()))

        logger.info("Shadow-clerk recorder 終了")
