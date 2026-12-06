"""A small BM25 knowledge base over markdown files, split into `##` sections."""

from __future__ import annotations

import math
import re
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

K1 = 1.5
B = 0.75
_TOKEN = re.compile(r"[a-z0-9]+")
_NON_ALNUM = re.compile(r"[^a-z0-9]+")


@dataclass(frozen=True)
class Passage:
    """One section of one knowledge-base file, with its BM25 score for a query."""

    ref: str
    title: str
    text: str
    score: float


@dataclass(frozen=True)
class _Section:
    ref: str
    title: str
    text: str
    terms: Counter[str]
    length: int


def _tokens(text: str) -> list[str]:
    return _TOKEN.findall(text.lower())


def _slug(heading: str) -> str:
    return _NON_ALNUM.sub("-", heading.lower()).strip("-")


def _split(name: str, source: str) -> list[_Section]:
    sections: list[_Section] = []
    title: str | None = None
    body: list[str] = []

    def flush() -> None:
        if title is None:
            return
        text = "\n".join(body).strip()
        terms = Counter(_tokens(f"{title} {text}"))
        sections.append(
            _Section(f"kb/{name}#{_slug(title)}", title, text, terms, sum(terms.values()))
        )

    for line in source.splitlines():
        if line.startswith("## "):
            flush()
            title, body = line[3:].strip(), []
        elif title is not None:
            body.append(line)
    flush()
    return sections


class KnowledgeBase:
    """BM25 search (k1=1.5, b=0.75) over the `##` sections of a directory of markdown files."""

    def __init__(self, sections: list[_Section]) -> None:
        """Index sections. Use `load` to build one from a directory."""
        self._sections = sections
        self._df: Counter[str] = Counter()
        for s in sections:
            self._df.update(s.terms.keys())
        total = sum(s.length for s in sections)
        self._avg = total / len(sections) if sections else 0.0

    @classmethod
    def load(cls, directory: Path) -> KnowledgeBase:
        """Read every `*.md` file in `directory`; other files are ignored."""
        sections: list[_Section] = []
        for path in sorted(directory.glob("*.md")):
            sections.extend(_split(path.name, path.read_text(encoding="utf-8")))
        return cls(sections)

    @classmethod
    def load_if_present(cls, directory: Path) -> KnowledgeBase | None:
        """Load `directory`, or return None when it does not exist (then there is no `search_kb`).

        Every process that builds the tool set uses this one rule, so the tool sets agree.
        """
        return cls.load(directory) if directory.is_dir() else None

    def search(self, query: str, k: int = 3) -> list[Passage]:
        """Return up to `k` passages with a positive score, best first."""
        terms = set(_tokens(query))
        n = len(self._sections)
        scored: list[Passage] = []
        for s in self._sections:
            score = 0.0
            for term in terms:
                tf = s.terms.get(term, 0)
                if tf == 0:
                    continue
                df = self._df[term]
                idf = math.log(1 + (n - df + 0.5) / (df + 0.5))
                norm = 1 - B + B * s.length / self._avg
                score += idf * tf * (K1 + 1) / (tf + K1 * norm)
            if score > 0:
                scored.append(Passage(s.ref, s.title, s.text, score))
        scored.sort(key=lambda p: (-p.score, p.ref))
        return scored[: max(k, 0)]
