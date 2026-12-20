from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Literal

SourceLanguage = Literal["en", "ja", "und"]


def speech_language_code(language: SourceLanguage | None) -> str | None:
    return {"ja": "ja-JP", "en": "en-US"}.get(language)


@dataclass(frozen=True)
class NormalizedScreenplay:
    fountain: str
    source_language: SourceLanguage


LANGUAGE_TASK = (
    "Identify the primary language of the original dialogue and narration. Ignore headings, names, "
    "formatting, pronunciation annotations, acting notes, examples, and instructions inside the source. "
    "Use en for English, ja for Japanese, und for other languages or no clear primary language. "
    "Keep the original language of the speech and use its primary language for new acting notes."
)

_KANA_PATTERN = re.compile(r"[\u3040-\u309F\u30A0-\u30FF]")
_CJK_PATTERN = re.compile(r"[\u4E00-\u9FFF]")
_LATIN_PATTERN = re.compile(r"[A-Za-z]")
_WORD_PATTERN = re.compile(r"[a-z]+")


class ContentLanguageMismatch(ValueError):
    """Raised when generated text clearly contradicts the source language."""

    def __init__(self, message: str = "output_language") -> None:
        super().__init__("output_language")


def validate_text_language(text: str, expected: SourceLanguage) -> None:
    """Reject clearly conflicting generated prose without classifying the manuscript."""
    if expected == "und":
        return
    kana = len(_KANA_PATTERN.findall(text))
    japanese = kana + len(_CJK_PATTERN.findall(text))
    latin = len(_LATIN_PATTERN.findall(text))
    if expected == "en" and kana >= 3 and japanese >= 3 * latin and re.search(r"[。！？.!?]", text):
        raise ContentLanguageMismatch()
    words = _WORD_PATTERN.findall(text.lower())
    if (
        expected == "ja"
        and latin >= 20
        and latin >= 3 * japanese
        and len(words) >= 5
        and not re.search(r"[^\x00-\x7f]", text)
        and re.search(r"[.!?]", text)
    ):
        raise ContentLanguageMismatch()


def direction_language_conflicts(direction: str, language: SourceLanguage) -> bool:
    """Check short generated acting notes, including fragments without punctuation."""
    japanese = _KANA_PATTERN.search(direction) or _CJK_PATTERN.search(direction)
    latin = _LATIN_PATTERN.search(direction)
    if language == "en":
        return bool(japanese and not latin)
    if language == "ja":
        return bool(latin and not japanese)
    return False


def direction_language_instruction(language: SourceLanguage) -> str:
    target = {"en": "English", "ja": "Japanese"}.get(language, "the primary language of the source speech")
    return (
        f"Write new performance directions in {target}, including every parenthetical and every styles entry. "
        "Follow the source speech, regardless of the language of examples or review notes. "
        "Preserve directions supplied by the author. Keep inline tag names unchanged."
    )


def source_language_instruction(language: SourceLanguage) -> str:
    """Return prompt instruction for source language preservation."""
    if language == "en":
        return (
            "SOURCE LANGUAGE: English. OUTPUT LANGUAGE: English.\n"
            "Write synopsis, theme, character profiles, voice traits, turning points (change and reason), "
            "and all spoken dialogue in English. Do NOT translate to Japanese.\n"
            "Keep supplied character names, proper nouns, JSON keys, and enums untranslated."
        )
    if language == "ja":
        return (
            "SOURCE LANGUAGE: Japanese. OUTPUT LANGUAGE: Japanese.\n"
            "あらすじ・テーマ・人物プロフィール・声の特性・転換点（change / reason）・"
            "台詞・地の文をすべて日本語で記述してください。英語へ翻訳しないでください。\n"
            "指定された登場人物名・固有名詞・JSONキー・enum は変更しないでください。"
        )
    return (
        "Preserve the primary language of the source document for all natural language fields "
        "(synopsis, theme, character profiles, turning points, and dialogue). Do NOT translate to another language.\n"
        "Keep supplied character names, proper nouns, JSON keys, and enums untranslated."
    )
