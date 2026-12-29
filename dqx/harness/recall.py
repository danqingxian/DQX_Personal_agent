import json
import re
import sqlite3

_COMMON = {
    "a",
    "an",
    "are",
    "as",
    "at",
    "and",
    "be",
    "by",
    "can",
    "could",
    "did",
    "do",
    "does",
    "for",
    "from",
    "had",
    "has",
    "have",
    "he",
    "her",
    "his",
    "how",
    "i",
    "in",
    "is",
    "it",
    "last",
    "me",
    "my",
    "of",
    "on",
    "or",
    "our",
    "please",
    "she",
    "should",
    "that",
    "the",
    "their",
    "them",
    "they",
    "this",
    "to",
    "was",
    "we",
    "were",
    "what",
    "when",
    "where",
    "which",
    "who",
    "why",
    "will",
    "with",
    "would",
    "you",
    "your",
    "not",
    "我们",
    "你的",
    "我的",
    "什么",
    "怎么",
    "上次",
    "那个",
    "是否",
    "一下",
    "可以",
    "记得",
    "时候",
    "还是",
    "今天",
    "这个",
    "帮我",
    "请问",
}


# Characters that say nothing about the subject two sentences share.
_FILLER = set(
    "的了是在我你他她它们这那有和与就都也还要会不很再把被给对请一以后前上下个"
)


def _terms(text: str) -> set[str]:
    text = text.casefold()
    words = {w for w in re.findall(r"[a-z0-9]+", text) if w not in _COMMON}
    return words | set(re.findall(r"[\u3400-\u9fff]", text)) - _FILLER


def overlap(a: str, b: str) -> int:
    """How many words, or single Han characters, two short texts share."""
    return len(_terms(a) & _terms(b))


def search(
    db: sqlite3.Connection, bot: str, query: str, limit: int, now: float = 0
) -> list[sqlite3.Row]:
    if limit <= 0:
        return []
    query = query[:2048].casefold()
    words = list(dict.fromkeys(re.findall(r"[a-z0-9]+", query)))[:32]
    # unicode61 indexes a continuous Han sentence as one token. Overlapping
    # pairs also match a short phrase in the middle of a longer sentence.
    pairs = list(dict.fromkeys(re.findall(r"(?=([\u3400-\u9fff]{2}))", query)))[:32]
    words = [w for w in words if w not in _COMMON and len(w) >= 2]
    pairs = [p for p in pairs if p not in _COMMON]
    if not words and not pairs:
        return []
    expression = " OR ".join(f'"{word}"' for word in words) or '""'
    return db.execute(
        """
        WITH hits(id, score) AS (
            SELECT rowid, -rank FROM memories_fts WHERE memories_fts MATCH ?
            UNION ALL
            SELECT m.rowid, 1 FROM json_each(?) term CROSS JOIN memories m
            WHERE m.bot IN (?,'shared') AND m.status='active' AND instr(m.text, term.value)
            UNION ALL
            -- The situation a memory is about counts as much as its words.
            SELECT m.rowid, 1 FROM json_each(?) term CROSS JOIN memories m
            WHERE m.bot IN (?,'shared') AND m.status='active' AND instr(lower(m.applies), term.value)
        )
        SELECT m.* FROM hits JOIN memories m ON m.rowid=hits.id
        WHERE m.bot IN (?,'shared') AND m.status='active' AND (m.until IS NULL OR m.until>?)
        GROUP BY m.rowid HAVING sum(score)>=0.0000001 OR count(*)>=2 ORDER BY sum(score) DESC, m.updated_at DESC, m.id
        LIMIT ?
        """,
        (
            expression,
            json.dumps(pairs),
            bot,
            json.dumps(words + pairs),
            bot,
            bot,
            now,
            min(limit, 50),
        ),
    ).fetchall()
