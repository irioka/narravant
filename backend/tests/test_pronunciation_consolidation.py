"""Promote unanimous source readings without guessing or losing explicit overrides."""

import re
from uuid import uuid4

import pytest

from narravant.core.fountain import FountainParser
from narravant.domain.pronunciation import PronunciationDictionary
from narravant.services.pronunciation import resolve_readings
from narravant.services.pronunciation_generation import PronunciationGenerationService


def item(surface="掾", reading=None, **fields):
    return {
        "id": str(uuid4()),
        "surface": surface,
        "reading": reading,
        "language_code": "ja-JP",
        "reading_format": "kana",
        **fields,
    }


class Analyzer:
    def __init__(self, emit=False, fail=False):
        self.emit, self.fail, self.inputs = emit, fail, []

    def extract_pronunciation_candidates(self, fragments, **kwargs):
        self.inputs.append(fragments)
        if self.fail:
            raise ValueError("synthetic provider failure")
        return {
            "candidates": [
                {
                    "fragment_id": f["fragment_id"],
                    "start": m.start(),
                    "end": m.end(),
                    "surface": "掾",
                    "reading": "じょう",
                    "reading_format": "kana",
                }
                for f in fragments
                for m in re.finditer("掾", f["text"])
            ]
            if self.emit
            else []
        }


def source(text):
    return "Title: Synthetic\n\n.INT\n\n" + text


def test_uniform_ai_readings_inside_kanji_compounds_become_common_without_annotations():
    original = source("甲掾が来た。掾は帰った。乙掾を待つ。")
    result = PronunciationGenerationService(Analyzer(emit=True)).generate(original, PronunciationDictionary())
    assert [(e.surface, e.reading) for e in result.dictionary.entries] == [("掾", "じょう")]
    assert result.source_fountain == original
    assert result.dictionary.initialization == "completed"


@pytest.mark.parametrize("existing", [False, True])
def test_all_existing_annotations_promote_to_dictionary_and_remove_only_redundant_markup(existing):
    original = source("この{{掾|じょう}}が来た。{{掾|じょう}}は帰った。あの{{掾|じょう}}と甲掾を待つ。")
    dictionary = PronunciationDictionary.model_validate({"entries": [item()] if existing else []})
    before = dictionary.model_dump()
    analyzer = Analyzer()
    result = PronunciationGenerationService(analyzer).generate(original, dictionary)
    assert [(e.surface, e.reading) for e in result.dictionary.entries] == [("掾", "じょう")]
    if existing:
        assert result.dictionary.entries[0].id == dictionary.entries[0].id
    assert result.source_fountain == source("この掾が来た。掾は帰った。あの掾と甲掾を待つ。")
    assert dictionary.model_dump() == before
    assert all("じょう" not in f["text"] for window in analyzer.inputs for f in window)
    hints = [
        h
        for u in FountainParser.parse(result.source_fountain).all_utterances()
        for h in resolve_readings(u, result.dictionary, language_code="ja-JP").hints
    ]
    assert len(hints) == 3 and all(h.reading == "じょう" for h in hints)


def test_annotation_only_source_can_consolidate_without_provider_calls():
    original = source("{{掾|じょう}}\n\n{{掾|じょう}}")
    analyzer = Analyzer()
    result = PronunciationGenerationService(analyzer).generate(original, PronunciationDictionary())
    assert not analyzer.inputs
    assert result.source_fountain == source("掾\n\n掾")
    assert result.dictionary.entries[0].reading == "じょう"
    assert result.completed_windows == result.planned_windows == 0


@pytest.mark.parametrize(
    "body,common",
    [
        ("{{掾|じょう}}と{{掾|えん}}。", None),
        ("{{掾|じょう}}と{{掾|}}。", None),
        ("{{掾|じょう}}と掾。", None),
        ("{{掾|じょう}}と{{掾|じょう}}。", "えん"),
    ],
)
def test_unknown_conflicting_or_uncovered_occurrences_keep_source_and_existing_dictionary(body, common):
    original = source(body)
    dictionary = PronunciationDictionary.model_validate({"entries": [item(reading=common)]})
    result = PronunciationGenerationService(Analyzer()).generate(original, dictionary)
    assert result.source_fountain == original
    assert result.dictionary.entries == dictionary.entries


def test_same_confirmed_default_is_preserved_while_redundant_annotations_are_removed():
    dictionary = PronunciationDictionary.model_validate({"entries": [item(reading="じょう")]})
    result = PronunciationGenerationService(Analyzer()).generate(source("{{掾|じょう}}だ。"), dictionary)
    assert result.dictionary.entries == dictionary.entries
    assert result.source_fountain == source("掾だ。")


def test_notes_explanatory_parentheses_and_source_positions_are_not_rewritten():
    original = source("!😀この{{掾|じょう}}が来た。\n[[掾の注記]]\n{{掾|じょう}}（掾の説明）。")
    result = PronunciationGenerationService(Analyzer()).generate(original, PronunciationDictionary())
    assert result.source_fountain == source("!😀この掾が来た。\n[[掾の注記]]\n掾（掾の説明）。")
    assert result.dictionary.entries[0].reading == "じょう"


@pytest.mark.parametrize(
    "body,entry",
    [
        ("{{API|A P I}}{{API|A P I}}.", item("API", None, language_code="en-US", reading_format="letter_spelling")),
        ("{{一|いち}}{{一|いち}}。", item("一")),
        ("甲{{掾|じょう}}と乙{{掾|じょう}}。", item("掾")),
    ],
)
def test_consolidation_does_not_break_ascii_or_numeric_boundaries(body, entry):
    original = source(body)
    dictionary = PronunciationDictionary.model_validate({"entries": [entry]})
    result = PronunciationGenerationService(Analyzer()).generate(original, dictionary)
    assert result.source_fountain == original
    assert result.dictionary.entries == dictionary.entries


@pytest.mark.parametrize("reading", ["あおばのじょう", None])
@pytest.mark.parametrize("body", ["青葉掾が到着した。", "青葉掾。青葉掾。"])
def test_generation_skips_new_words_fully_shadowed_by_registered_longer_word(reading, body):
    original = source(body)
    dictionary = PronunciationDictionary.model_validate({"entries": [item("青葉掾", reading)]})
    before = dictionary.model_dump()
    result = PronunciationGenerationService(Analyzer(emit=True)).generate(original, dictionary)
    assert result.dictionary.entries == dictionary.entries
    assert result.source_fountain == original and not result.diagnostics
    assert dictionary.model_dump() == before


@pytest.mark.parametrize("reading", ["あおばのじょう", None])
def test_generation_counts_only_effective_shorter_word_occurrences(reading):
    class CoveredReadingsAnalyzer(Analyzer):
        def extract_pronunciation_candidates(self, fragments, **kwargs):
            result = super().extract_pronunciation_candidates(fragments, **kwargs)
            for candidate in result["candidates"][:2]:
                candidate["reading"] = "えん"
            return result

    original = source("青葉掾。青葉掾。掾。")
    dictionary = PronunciationDictionary.model_validate({"entries": [item("青葉掾", reading)]})
    service = PronunciationGenerationService(CoveredReadingsAnalyzer(emit=True))
    result = service.generate(original, dictionary)
    assert result.source_fountain == original and not result.diagnostics
    assert result.dictionary.entries[0] == dictionary.entries[0]
    assert [(e.surface, e.reading) for e in result.dictionary.entries] == [("青葉掾", reading), ("掾", "じょう")]
    u = FountainParser.parse(result.source_fountain).all_utterances()[0]
    hints = resolve_readings(u, result.dictionary, language_code="ja-JP").hints
    assert [(h.surface, h.reading) for h in hints] == ([("青葉掾", reading)] * 2 if reading is not None else []) + [
        ("掾", "じょう")
    ]
    repeated = service.generate(result.source_fountain, result.dictionary)
    assert repeated.source_fountain == original and repeated.dictionary.entries == result.dictionary.entries


def test_generation_probe_does_not_supply_a_reading_for_an_unspecified_candidate():
    class UnspecifiedAnalyzer(Analyzer):
        def extract_pronunciation_candidates(self, fragments, **kwargs):
            result = super().extract_pronunciation_candidates(fragments, **kwargs)
            for candidate in result["candidates"]:
                candidate["reading"] = None
            return result

    original = source("青葉掾。掾。")
    dictionary = PronunciationDictionary.model_validate({"entries": [item("青葉掾", "あおばのじょう")]})
    result = PronunciationGenerationService(UnspecifiedAnalyzer(emit=True)).generate(original, dictionary)
    assert result.source_fountain == original and not result.diagnostics
    assert [(e.surface, e.reading) for e in result.dictionary.entries] == [("青葉掾", "あおばのじょう"), ("掾", None)]


def test_generation_prefers_longer_ai_words_independently_of_candidate_order():
    class NestedAnalyzer(Analyzer):
        def extract_pronunciation_candidates(self, fragments, **kwargs):
            result = super().extract_pronunciation_candidates(fragments, **kwargs)
            result["candidates"].append(
                {
                    "fragment_id": fragments[0]["fragment_id"],
                    "start": 0,
                    "end": 3,
                    "surface": "青葉掾",
                    "reading": "あおばのじょう",
                    "reading_format": "kana",
                }
            )
            return result

    original = source("青葉掾。")
    result = PronunciationGenerationService(NestedAnalyzer(emit=True)).generate(original, PronunciationDictionary())
    assert result.source_fountain == original and not result.diagnostics
    assert [(e.surface, e.reading) for e in result.dictionary.entries] == [("青葉掾", "あおばのじょう")]


def test_generation_keeps_existing_shadowed_entries_without_deleting_user_data():
    original = source("青葉掾。")
    dictionary = PronunciationDictionary.model_validate(
        {"entries": [item("青葉掾", "あおばのじょう"), item("掾", "じょう")]}
    )
    result = PronunciationGenerationService(Analyzer(emit=True)).generate(original, dictionary)
    assert result.dictionary.entries == dictionary.entries and result.source_fountain == original


def test_longer_registered_word_still_wins_and_blocks_unsafe_consolidation():
    original = source("甲{{掾|じょう}}が来た。")
    dictionary = PronunciationDictionary.model_validate({"entries": [item(), item("甲掾", "こうえん")]})
    result = PronunciationGenerationService(Analyzer()).generate(original, dictionary)
    assert result.source_fountain == original and result.dictionary.entries == dictionary.entries
    plain = FountainParser.parse(source("甲掾が来た。掾は帰った。")).all_utterances()[0]
    hints = resolve_readings(plain, dictionary, language_code="ja-JP").hints
    assert hints[0].surface == "甲掾" and hints[0].reading == "こうえん"


def test_failed_ai_generation_keeps_all_input_data_even_with_unanimous_annotations():
    original = source("甲{{掾|じょう}}が来た。")
    dictionary = PronunciationDictionary.model_validate({"entries": [item()]})
    result = PronunciationGenerationService(Analyzer(fail=True)).generate(original, dictionary)
    assert result.dictionary.initialization == "failed"
    assert result.source_fountain == original and result.dictionary.entries == dictionary.entries


def test_uniform_annotation_consolidation_is_idempotent():
    service = PronunciationGenerationService(Analyzer())
    first = service.generate(source("この{{掾|じょう}}が来た。"), PronunciationDictionary())
    second = service.generate(first.source_fountain, first.dictionary)
    assert second.dictionary.entries == first.dictionary.entries
    assert second.source_fountain == first.source_fountain


def test_full_dictionary_does_not_remove_annotations_that_cannot_be_registered():
    entries = [item(f"Word{i}", "word", language_code="en-US", reading_format="english_respelling") for i in range(500)]
    dictionary = PronunciationDictionary.model_validate({"entries": entries})
    original = source("{{掾|じょう}}だ。")
    result = PronunciationGenerationService(Analyzer()).generate(original, dictionary)
    assert result.dictionary.entries == dictionary.entries and result.source_fountain == original


@pytest.mark.parametrize(
    "surface,reading,fmt",
    [
        ("API", "A P I", "letter_spelling"),
        ("NASA", "NAS-uh", "english_respelling"),
    ],
)
def test_uniform_english_annotations_keep_their_reading_format(surface, reading, fmt):
    original = source(f"We read {{{{{surface}|{reading}}}}} and {{{{{surface}|{reading}}}}}.")
    result = PronunciationGenerationService(Analyzer()).generate(original, PronunciationDictionary())
    assert result.source_fountain == source(f"We read {surface} and {surface}.")
    entry = result.dictionary.entries[0]
    assert (entry.surface, entry.reading, entry.reading_format, entry.language_code) == (surface, reading, fmt, "en-US")


def test_cancellation_during_local_consolidation_does_not_mutate_dictionary():
    from narravant.services.pronunciation_generation import PronunciationCancelled

    original = source("{{掾|じょう}}\n\n{{掾|じょう}}\n\n{{掾|じょう}}")
    dictionary = PronunciationDictionary.model_validate({"entries": [item()]})
    before = dictionary.model_dump()
    calls = 0

    def cancelled():
        nonlocal calls
        calls += 1
        return calls >= 7

    analyzer = Analyzer()
    with pytest.raises(PronunciationCancelled):
        PronunciationGenerationService(analyzer).generate(original, dictionary, should_cancel=cancelled)
    assert not analyzer.inputs and dictionary.model_dump() == before


def test_standalone_kanji_word_ignores_unannotated_kanji_compound_like_nakigara():
    class MukuroAnalyzer(Analyzer):
        def extract_pronunciation_candidates(self, fragments, **kwargs):
            self.inputs.append(fragments)
            return {
                "candidates": [
                    {
                        "fragment_id": f["fragment_id"],
                        "start": m.start(),
                        "end": m.end(),
                        "surface": "骸",
                        "reading": "むくろ",
                        "reading_format": "kana",
                    }
                    for f in fragments
                    for m in re.finditer(r"(?<![\u3400-\u9fff])骸(?![\u3400-\u9fff])", f["text"])
                ]
            }

    original = source("女の骸があった。冷たい骸だった。その亡骸を埋めた。")
    fresh = PronunciationGenerationService(MukuroAnalyzer()).generate(original, PronunciationDictionary())
    assert [(e.surface, e.reading) for e in fresh.dictionary.entries] == [("骸", "むくろ")]
    assert fresh.source_fountain == original
    assert "{{骸|むくろ}}" not in fresh.source_fountain
    u = FountainParser.parse(fresh.source_fountain).all_utterances()[0]
    hints = resolve_readings(u, fresh.dictionary, language_code="ja-JP").hints
    assert [(h.surface, h.reading, h.start, h.end) for h in hints] == [
        ("骸", "むくろ", 2, 3),
        ("骸", "むくろ", 11, 12),
    ]

    annotated = source("女の{{骸|むくろ}}があった。冷たい{{骸|むくろ}}だった。その亡骸を埋めた。")
    existing = PronunciationDictionary.model_validate({"entries": [item("骸", None)]})
    consolidated = PronunciationGenerationService(Analyzer()).generate(annotated, existing)
    assert [(e.surface, e.reading) for e in consolidated.dictionary.entries] == [("骸", "むくろ")]
    assert consolidated.dictionary.entries[0].id == existing.entries[0].id
    assert consolidated.source_fountain == original
