"""shadow-clerk domain: 声紋（話者の埋め込み）と人名のバリューオブジェクト"""
from __future__ import annotations

import base64
import binascii
import json
from dataclasses import dataclass
from enum import Enum

import numpy as np

from shadow_clerk.domain.speaker import Speaker

_MAX_NAME_LEN = 50
TENTATIVE_MARK = "?"  # 声紋の照合で自信が足りない名前に付ける印（「alice?」）。名前として断定しない
MIXED_SEPARATOR = " or "  # 2 人に似ていて決められない行のラベル（「alice or bob?」）の区切り


def encode_embedding(embedding: np.ndarray) -> str:
    """埋め込みを float16 の base64 文字列にする（1本 約 700 バイト）"""
    return base64.b64encode(np.asarray(embedding, dtype=np.float16).tobytes()).decode("ascii")


def decode_embedding(text: str) -> np.ndarray:
    """encode_embedding の逆。L2 正規化した float32 を返す。壊れていれば ValueError"""
    try:
        raw = base64.b64decode(text, validate=True)
    except (binascii.Error, TypeError) as e:
        raise ValueError(f"埋め込みを復号できない: {e}") from e
    if not raw or len(raw) % 2:
        raise ValueError("埋め込みの長さが不正")
    v = np.frombuffer(raw, dtype=np.float16).astype(np.float32)
    norm = float(np.linalg.norm(v))
    if not np.isfinite(norm) or norm < 1e-8:
        raise ValueError("埋め込みがゼロまたは非有限")
    return v / norm


@dataclass(frozen=True)
class PersonName:
    """名前付けで付ける人の名前。transcript の話者ラベルとしてそのまま書かれる。

    `相手` で始まる名前は未命名の会議内ラベルと区別できなくなり、
    `自分` / `Claude` は既存の Speaker と衝突するので受け付けない。
    `?` で終わる名前は未確定の印（`alice?`）と、` or ` を含む名前は `alice or bob?` と区別できなくなるので受け付けない。
    """

    value: str

    def __post_init__(self) -> None:
        v = self.value.strip() if isinstance(self.value, str) else ""
        if not v:
            raise ValueError("名前が空")
        if len(v) > _MAX_NAME_LEN:
            raise ValueError("名前が長すぎる")
        if "[" in v or "]" in v or any(ord(c) < 32 for c in v):
            raise ValueError("名前に使えない文字がある")
        if v in {s.value for s in Speaker} or v.startswith(Speaker.OTHER.value):
            raise ValueError("既存の話者ラベルと紛らわしい名前")
        if v.endswith(TENTATIVE_MARK):
            raise ValueError("未確定の印で終わる名前")
        if MIXED_SEPARATOR in v:
            raise ValueError("2 人の候補の区切りを含む名前")
        object.__setattr__(self, "value", v)


def tentative_name(label: str) -> str | None:
    """「alice?」形式の未確定ラベルなら alice。相手? のような未命名ラベルや名前として不正なものは None"""
    if not label.endswith(TENTATIVE_MARK):
        return None
    try:
        return PersonName(label[:-len(TENTATIVE_MARK)]).value
    except ValueError:
        return None


def mixed_label(first: str, second: str) -> str:
    """2 人に似た行のラベル。「alice?」のような候補の印は外し、最後に 1 つだけ付ける"""
    return MIXED_SEPARATOR.join(x.removesuffix(TENTATIVE_MARK) for x in (first, second)) + TENTATIVE_MARK


def mixed_parts(label: str) -> tuple[str, str] | None:
    """「alice or 相手B?」なら (alice, 相手B)。その形でなければ None"""
    if not label.endswith(TENTATIVE_MARK):
        return None
    parts = label.removesuffix(TENTATIVE_MARK).split(MIXED_SEPARATOR)
    return (parts[0], parts[1]) if len(parts) == 2 and all(p.strip() for p in parts) else None


def replace_mixed_part(label: str, old: str, new: str) -> str | None:
    """候補のうち最初の old を new にしたラベル。2 人の候補のラベルでない、old が候補に無ければ None"""
    parts, old = mixed_parts(label), old.removesuffix(TENTATIVE_MARK)
    if parts is None or old not in parts:
        return None
    return mixed_label(new, parts[1]) if parts[0] == old else mixed_label(parts[0], new)


class SampleStatus(str, Enum):
    NORMAL = "normal"
    OUTLIER = "outlier"
    KEPT = "kept"  # 人が「戻す」した。自動判定で除外しない


IMPORT_SOURCE = "import"  # 取り込んだサンプルの source（書き出しは会議名を持たない）


class SampleOrigin(str, Enum):
    HEARD = "heard"  # 相手側（スピーカー）に届いた声。名前付けで登録する
    MIC = "mic"  # 自分のマイクの声。自分の名前の設定があるとき、自分の声紋に近いものだけ自動で取る
    ENROLLED = "enroll"  # 「自分の声を登録」で取ったマイクの声。自動で取るときの基準になる
    IMPORTED = "import"  # 他の人の書き出しから取り込んだ。source は IMPORT_SOURCE


@dataclass(frozen=True, eq=False)
class VoiceSample:
    """声紋ストアに保存する1発話分の埋め込み"""

    embedding: np.ndarray
    recorded_at: str
    source: str
    status: SampleStatus = SampleStatus.NORMAL
    origin: SampleOrigin = SampleOrigin.HEARD

    @property
    def key(self) -> tuple[str, str]:
        return (self.source, self.recorded_at)

    def to_dict(self) -> dict[str, str]:
        d = {"emb": encode_embedding(self.embedding), "recorded_at": self.recorded_at,
             "source": self.source}
        if self.status is not SampleStatus.NORMAL:
            d["status"] = self.status.value
        if self.origin is not SampleOrigin.HEARD:
            d["origin"] = self.origin.value
        return d

    @classmethod
    def from_dict(cls, d: dict) -> VoiceSample:
        try:
            status = SampleStatus(d.get("status", SampleStatus.NORMAL.value))
        except ValueError:  # 未知の status 1件でストア全体を読めなくしない
            status = SampleStatus.NORMAL
        try:
            origin = SampleOrigin(d.get("origin", SampleOrigin.HEARD.value))
        except ValueError:
            origin = SampleOrigin.HEARD
        return cls(decode_embedding(d["emb"]), str(d.get("recorded_at", "")), str(d.get("source", "")), status, origin)


@dataclass(frozen=True, eq=False)
class VoiceEntry:
    """voices サイドカーの1行: transcript に書いたラベルと、その発話の埋め込み・発話秒数。

    cluster は話者分離が付けた会議内ラベル（相手A 等）、auto は声紋照合で名前を付けたとき true。
    sample が false の行（弱い一致・2 人に似た行）は声紋に登録しない。mixed は 2 人に似た行の会議内ラベル
    """

    timestamp: str
    label: str
    embedding: np.ndarray
    duration: float | None = None
    no_enroll: bool = False
    cluster: str | None = None
    auto: bool = False
    sample: bool = True
    mixed: tuple[str, str] | None = None

    def to_json_line(self) -> str:
        d: dict = {"ts": self.timestamp, "label": self.label, "emb": encode_embedding(self.embedding)}
        if self.duration is not None:
            d["dur"] = round(self.duration, 2)
        if self.no_enroll:
            d["noenroll"] = True
        if self.cluster is not None:
            d["cluster"] = self.cluster
        if self.auto:
            d["auto"] = True
        if not self.sample:
            d["sample"] = False
        if self.mixed is not None:
            d["mixed"] = list(self.mixed)
        return json.dumps(d, ensure_ascii=False) + "\n"

    @classmethod
    def parse(cls, line: str) -> VoiceEntry | None:
        """1行をパースする。書きかけ・壊れた行は None"""
        try:
            d = json.loads(line)
            dur, cluster, mixed = d.get("dur"), d.get("cluster"), d.get("mixed")
            return cls(str(d["ts"]), str(d["label"]), decode_embedding(d["emb"]),
                       None if dur is None else float(dur), d.get("noenroll") is True,
                       cluster if isinstance(cluster, str) else None, d.get("auto") is True,
                       d.get("sample") is not False,
                       (mixed[0], mixed[1]) if isinstance(mixed, list) and len(mixed) == 2
                       and all(isinstance(x, str) for x in mixed) else None)
        except (json.JSONDecodeError, KeyError, TypeError, ValueError, AttributeError):
            return None
