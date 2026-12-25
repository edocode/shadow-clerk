"""聞き間違い候補の一覧（値オブジェクト）

glossary が「訳語と読み」の表なのに対し、こちらは **transcript を読むときに
文脈で判断が要る対**を貯める。どちらも transcript には適用しない——同音の
一般語が本当にその意味で使われている箇所と切り分けられるのは読み手だけで、
置換は不可逆だから。

1 行 1 対の TSV にしてあるのは、気づくたびに**行を足すだけで済ませる**ため。
同じ語の別表記は行を足す。
"""
from __future__ import annotations
import logging
import os
import threading
from dataclasses import dataclass

from shadow_clerk._atomic_file import atomic_write_lines
from shadow_clerk._daemon_constants import MISHEARD_FILE

logger = logging.getLogger("shadow-clerk")

HEADER = "actual\theard\tnote"
MAX_FIELD_LEN = 200
MAX_ENTRIES = 2000  # 読み手（Claude）が毎回全部読むので増やしすぎない

_lock = threading.Lock()


@dataclass(frozen=True)
class Misheard:
    """`実際 <TAB> 観測された表記 <TAB> 備考` の 1 行"""

    actual: str
    heard: str
    note: str = ""

    @property
    def key(self) -> tuple[str, str]:
        """同じ対を二重に貯めないための同一性。備考は含めない"""
        return (self.actual, self.heard)

    def to_row(self) -> str:
        return "\t".join((self.actual, self.heard, self.note))


def _clean(value: object) -> str:
    """TSV を壊さないよう、タブと改行を落として長さを詰める"""
    if not isinstance(value, str):
        return ""
    return value.replace("\t", " ").replace("\n", " ").strip()[:MAX_FIELD_LEN]


def _parse(raw: str) -> Misheard | None:
    """1 行を読む。ヘッダ行・`#` 始まり・片欠けの行は None"""
    line = raw.rstrip("\n")
    if not line.strip() or line.startswith("#") or line == HEADER:
        return None
    cols = [_clean(c) for c in line.split("\t")] + ["", ""]
    return Misheard(*cols[:3]) if cols[0] and cols[1] else None


def _read_lines(path: str) -> list[str]:
    try:
        with open(path, encoding="utf-8") as f:
            return f.readlines()
    except FileNotFoundError:
        return []


def load(path: str = "") -> list[Misheard]:
    """記録を読む。無ければ空。手で上限より増やしたファイルは新しいほうを返す"""
    try:
        return [e for raw in _read_lines(path or MISHEARD_FILE) if (e := _parse(raw))][-MAX_ENTRIES:]
    except OSError:
        return []


def append(entries: object, path: str = "") -> list[Misheard]:
    """まだ無い対だけを足して、追加できたものを返す

    スキルが会議中に呼ぶので、**既にある対は黙って捨てる**。同じ崩れは何度も
    現れるため、これが無いと同じ行が積み上がる。上限を超えたら古い対から落とす
    （新しい対を捨てると、満杯になってからの観測がどこにも残らない）。
    """
    target = path or MISHEARD_FILE
    with _lock:
        try:
            lines = _read_lines(target)
            known = {e.key for raw in lines if (e := _parse(raw))}
            added: list[Misheard] = []
            for item in entries if isinstance(entries, list) else []:
                if not isinstance(item, dict):
                    continue
                e = Misheard(_clean(item.get("actual")), _clean(item.get("heard")),
                             _clean(item.get("note")))
                if not e.actual or not e.heard or e.key in known:
                    continue
                known.add(e.key)
                added.append(e)
            if not added:
                return []
            added = added[-MAX_ENTRIES:]
            if lines and not lines[-1].endswith("\n"):
                lines[-1] += "\n"
            stored = [i for i, raw in enumerate(lines) if _parse(raw)]
            old = set(stored[:max(len(stored) + len(added) - MAX_ENTRIES, 0)])
            kept = [raw for i, raw in enumerate(lines) if i not in old] or [HEADER + "\n"]
            os.makedirs(os.path.dirname(target), exist_ok=True)
            atomic_write_lines(target, kept + [e.to_row() + "\n" for e in added], prefix=".misheard-")
        except (OSError, UnicodeDecodeError) as err:
            logger.error("misheard の追記に失敗: %s", err)
            return []
    if old:
        logger.info("misheard が上限 %d 件に達したので、古い対を %d 件落としました", MAX_ENTRIES, len(old))
    return added
