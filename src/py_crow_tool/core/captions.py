"""Turning a stream of speech-recognition events into readable caption lines.

A recogniser sends the *whole sentence so far* again and again, rewriting its tail as it
hears more, and it may run many sentences together before it declares one finished. What a
person wants to read is different: short lines that stop moving once they are complete, with
only the newest words still shifting. :class:`CaptionComposer` is that translation, with no
Qt and no network so it can be tested on its own.
"""
from __future__ import annotations

from dataclasses import dataclass

_SENTENCE_END = (".", "?", "!")


@dataclass(frozen=True, slots=True)
class CaptionEvent:
    """One update from the recogniser.

    ``partial`` replaces the sentence being spoken: ``stable`` words have survived two
    updates in a row, ``tentative`` words are the newest and may still change. ``final``
    is the recogniser's last word on the sentence and is carried in ``stable``.
    """

    kind: str
    stable: str = ""
    tentative: str = ""

    @property
    def text(self) -> str:
        return f"{self.stable} {self.tentative}".strip()


@dataclass(frozen=True, slots=True)
class CaptionLine:
    stable: str
    tentative: str = ""
    # True once the line can no longer change, i.e. the speaker has moved on from it.
    done: bool = False
    translation: str = ""

    @property
    def text(self) -> str:
        return f"{self.stable} {self.tentative}".strip()

    def as_dict(self) -> dict[str, object]:
        return {
            "stable": self.stable,
            "tentative": self.tentative,
            "done": self.done,
            "translation": self.translation,
        }


def wrap_words(words: list[str], max_chars: int) -> list[tuple[int, int]]:
    """Split words into display lines as (start, end) index ranges.

    A line ends after a sentence-ending word, unless that would leave a fragment of fewer
    than three words ("Yeah.", "Okay so."), and before a word that would make it too long.
    """
    ranges: list[tuple[int, int]] = []
    start = 0
    length = 0
    for index, word in enumerate(words):
        extra = len(word) + (1 if index > start else 0)
        if index > start and length + extra > max_chars:
            ranges.append((start, index))
            start, length, extra = index, 0, len(word)
        length += extra
        if word.endswith(_SENTENCE_END) and index + 1 - start >= 3:
            ranges.append((start, index + 1))
            start, length = index + 1, 0
    if start < len(words):
        ranges.append((start, len(words)))
    return ranges


class CaptionComposer:
    """Keeps finished lines, the line(s) being spoken, and a translation for each."""

    def __init__(self, *, max_chars: int = 84, keep: int = 400, cache_limit: int = 600):
        self._max_chars = max_chars
        self._keep = keep
        self._cache_limit = cache_limit
        self._done: list[str] = []
        self._live: list[CaptionLine] = []
        self._translations: dict[str, str] = {}

    # ---- feeding -----------------------------------------------------------------------

    def apply(self, event: CaptionEvent) -> None:
        if event.kind == "final":
            words = event.text.split()
            self._done.extend(" ".join(words[a:b]) for a, b in wrap_words(words, self._max_chars))
            del self._done[: max(0, len(self._done) - self._keep)]
            self._live = []
            return
        stable = event.stable.split()
        tentative = event.tentative.split()
        words = stable + tentative
        ranges = wrap_words(words, self._max_chars)
        lines = []
        for position, (a, b) in enumerate(ranges):
            is_last = position == len(ranges) - 1
            lines.append(
                CaptionLine(
                    stable=" ".join(words[a : min(b, len(stable))]) if a < len(stable) else "",
                    tentative=" ".join(words[max(a, len(stable)) : b]),
                    # Every line before the last is complete; the last one is still growing.
                    done=not is_last and b <= len(stable),
                )
            )
        self._live = lines

    def clear(self) -> None:
        self._done = []
        self._live = []

    # ---- reading -----------------------------------------------------------------------

    def done_lines(self, limit: int | None = None) -> list[CaptionLine]:
        texts = self._done if limit is None else self._done[-limit:]
        return [CaptionLine(text, done=True, translation=self._translations.get(text, "")) for text in texts]

    def live_lines(self) -> list[CaptionLine]:
        return [
            CaptionLine(line.stable, line.tentative, line.done, self._translations.get(line.text, ""))
            for line in self._live
        ]

    def transcript(self) -> str:
        lines = [*self._done, *(line.text for line in self._live)]
        return "\n".join(lines)

    # ---- translation -------------------------------------------------------------------

    def set_translation(self, text: str, translation: str) -> None:
        self._translations[text] = translation
        while len(self._translations) > self._cache_limit:
            del self._translations[next(iter(self._translations))]

    def has_translation(self, text: str) -> bool:
        return text in self._translations

    def untranslated(self, *, include_current: bool = False) -> list[str]:
        """Lines worth translating now, oldest first.

        Finished lines never change, so they are translated once. The line still being
        spoken is only included on request, because its text is a moving target and a
        translation of half a sentence is thrown away on the next update.
        """
        wanted = [*(line for line in self._done[-12:])]
        for position, line in enumerate(self._live):
            if line.done or (include_current and position == len(self._live) - 1 and line.text):
                wanted.append(line.text)
        seen: set[str] = set()
        result = []
        for text in wanted:
            if text and text not in seen and text not in self._translations:
                seen.add(text)
                result.append(text)
        return result
