"""Document-scoped reading data, shared by storage, import and playback."""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, StrictInt, ValidationError, field_validator, model_validator


class ReadingModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


def infer_pronunciation_format(reading: str) -> tuple[str, str]:
    """Infer representation from a pronunciation value, never from the target word."""
    if re.fullmatch(r"[ぁ-ゖァ-ヺー・ ]+", reading) and re.search(r"[ぁ-ゖァ-ヺ]", reading):
        return "ja-JP", "kana"
    if re.fullmatch(r"[A-Za-z](?: [A-Za-z])*", reading):
        return "en-US", "letter_spelling"
    if re.fullmatch(r"[A-Za-z '\-]+", reading) and re.search(r"[A-Za-z]", reading):
        return "en-US", "english_respelling"
    raise ValueError("invalid_pronunciation_value")


class DocumentReadingScope(ReadingModel):
    type: Literal["document"] = "document"


class PronunciationEntry(ReadingModel):
    id: UUID
    surface: str = Field(min_length=1, max_length=80)
    language_code: Literal["ja-JP", "en-US"]
    reading: str | None = Field(max_length=80)
    reading_format: Literal["kana", "letter_spelling", "english_respelling"]
    scope: DocumentReadingScope = Field(default_factory=DocumentReadingScope)

    @field_validator("surface", "reading", mode="before")
    @classmethod
    def safe_text(cls, value):
        if value is None:
            return value
        if not isinstance(value, str) or any(unicodedata.category(c).startswith("C") or c in "[]()|" for c in value):
            raise ValueError("Invalid reading text")
        value = value.strip()
        if not value:
            raise ValueError("Empty reading text")
        return value

    @model_validator(mode="after")
    def language_and_format(self):
        if not any(c.isalnum() for c in self.surface):
            raise ValueError("Surface must contain a letter or number")
        if self.language_code == "ja-JP":
            if self.reading_format != "kana" or (
                self.reading is not None and not re.fullmatch(r"[ぁ-ゖァ-ヺー・ ]+", self.reading)
            ):
                raise ValueError("Japanese readings must use kana")
        else:
            if self.reading_format == "kana" or (
                self.reading is not None and not re.fullmatch(r"[A-Za-z '\-]+", self.reading)
            ):
                raise ValueError("English readings must use English spelling")
            if (
                self.reading is not None
                and self.reading_format == "letter_spelling"
                and not re.fullmatch(r"[A-Za-z](?: [A-Za-z])*", self.reading)
            ):
                raise ValueError("Letter spelling requires separate letters")
        if self.reading is not None:
            infer_pronunciation_format(self.reading)
        return self


class PronunciationDictionary(ReadingModel):
    schema_version: Annotated[StrictInt, Field(ge=1, le=1)] = 1
    initialization: Literal["not_started", "completed", "partial", "failed"] = "not_started"
    entries: list[PronunciationEntry] = Field(default_factory=list, max_length=500)

    @model_validator(mode="after")
    def unique_entries(self):
        ids = [e.id for e in self.entries]
        scopes = [(e.language_code, e.surface, e.scope.model_dump_json()) for e in self.entries]
        if len(set(ids)) != len(ids) or len(set(scopes)) != len(scopes):
            raise ValueError("Duplicate reading id or scope")
        return self


def read_pronunciation_dictionary(value) -> PronunciationDictionary:
    """Read stored data through the current schema without accepting invalid entries."""
    if not isinstance(value, dict):
        return PronunciationDictionary()
    fields = {key: item for key, item in value.items() if key in PronunciationDictionary.model_fields}
    raw_entries = fields.pop("entries", [])
    try:
        dictionary = PronunciationDictionary.model_validate(fields)
    except ValidationError:
        return PronunciationDictionary()
    entries, ids, keys = [], set(), set()
    for raw in raw_entries[:500] if isinstance(raw_entries, list) else []:
        try:
            entry = PronunciationEntry.model_validate(
                {key: item for key, item in raw.items() if key in PronunciationEntry.model_fields}
                if isinstance(raw, dict)
                else raw
            )
        except ValidationError:
            continue
        key = (entry.language_code, entry.surface)
        if entry.id in ids or key in keys:
            continue
        ids.add(entry.id)
        keys.add(key)
        entries.append(entry)
    return dictionary.model_copy(update={"entries": entries}, deep=True)


@dataclass(frozen=True)
class SourceTextSpan:
    source_start: int
    source_end: int
    text_start: int
    text_end: int


@dataclass(frozen=True)
class ReadingHint:
    entry_id: str
    start: int
    end: int
    surface: str
    reading: str
    reading_format: str


@dataclass(frozen=True)
class ReadingDiagnostic:
    entry_id: str
    reason: str
    scene_number: int
    utterance_index: int


@dataclass(frozen=True)
class ReadingResolution:
    hints: tuple[ReadingHint, ...] = ()
    diagnostics: tuple[ReadingDiagnostic, ...] = ()
