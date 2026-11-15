from hashlib import sha256
from uuid import uuid4

import pytest

from narravant.core.fountain import FountainParser
from narravant.core.speech_notation import SpeechNotationError, parse_speech_notation, spoken_turns
from narravant.domain.pronunciation import PronunciationDictionary
from narravant.services.playback import PlannedUtterance, build_playback_plan
from narravant.services.pronunciation import prepare_pronunciation_segment, resolve_readings
from narravant.services.speech_segments import build_speech_segments


def entry(surface="人気", reading="にんき"):
    return {
        "id": str(uuid4()),
        "surface": surface,
        "reading": reading,
        "language_code": "ja-JP",
        "reading_format": "kana",
        "scope": {"type": "document"},
    }


def test_inline_overrides_common_and_send_copy_uses_each_pronunciation():
    text = "😀人気の店と{{人気|ひとけ}}のない道。"
    source = "Title: T\n\n.INT\n\n" + text
    parsed = FountainParser.parse(source)
    u = parsed.all_utterances()[0]
    dictionary = PronunciationDictionary.model_validate({"entries": [entry()]})
    result = resolve_readings(u, dictionary, language_code="ja-JP")
    assert [hint.reading for hint in result.hints] == ["にんき", "ひとけ"]
    planned = PlannedUtterance(
        1, 0, "ナレーター", "narrator", u.text, "Kore", performance_direction="calm", reading_hints=result.hints
    )
    segment = build_speech_segments(planned)[0]
    assert segment.text == "😀人気の店と人気のない道。"
    sent = prepare_pronunciation_segment(segment, result.hints)
    assert sent.text == "😀「にんき」の店と「ひとけ」のない道。" and sent.style == "calm"
    assert "{{" not in sent.text and "kana:" not in sent.text
    assert u.text == text and source.endswith(text)
    hint = result.hints[-1]
    assert u.text[hint.start : hint.end] == "人気"
    span = next(s for s in u.source_spans if s.text_start <= hint.start < s.text_end)
    offset = span.source_start + hint.start - span.text_start
    assert source[offset : offset + 2] == "人気"


@pytest.mark.parametrize("notation", ["{{API|A P I}}", "{{API|a p i}}", "{{NASA|NAS-uh}}", "{{Name|Showji}}"])
def test_inline_english_has_no_kana_and_notation_pipe_does_not_break_listener(notation):
    text = "We checked " + notation + ". |Yes.|"
    parsed = parse_speech_notation(text, "Listener")
    turns = spoken_turns("Speaker", parsed)
    assert "{{" not in turns[0][1] and turns[-1] == ("Listener", "Yes.")


@pytest.mark.parametrize("text", ["{{人気|unknown:ひとけ}}", "{{人気|人け}}", "{{NASA|/næsə/}}", "{{人気|ひとけ}"])
def test_invalid_inline_is_rejected_without_exposing_content(text):
    with pytest.raises(SpeechNotationError) as error:
        parse_speech_notation(text)
    assert "人気" not in str(error.value)


def test_empty_inline_blocks_common_fallback_without_losing_word():
    u = FountainParser.parse("Title: T\n\n.INT\n\n人気の店と{{人気|}}のない道。").all_utterances()[0]
    result = resolve_readings(u, PronunciationDictionary.model_validate({"entries": [entry()]}), language_code="ja-JP")
    assert [hint.reading for hint in result.hints] == ["にんき"]
    segment = build_speech_segments(
        PlannedUtterance(1, 0, "N", "narrator", u.text, "Kore", reading_hints=result.hints)
    )[0]
    sent = prepare_pronunciation_segment(segment, result.hints)
    assert sent.text == "「にんき」の店と人気のない道。" and not sent.style


def test_playback_retains_original_source_and_inline_at_cursor():
    source = "Title: T\n\n.INT\n\n😀{{東海林|しょうじ}}さん。"
    data = {"source_fountain": source, "voice_assignments": [{"speaker": "ナレーター", "voice_id": "Kore"}]}
    plan = build_playback_plan(data)
    assert plan.utterances[0].reading_hints[0].reading == "しょうじ"
    assert data["source_fountain"] == source


@pytest.mark.parametrize("cursor_part", ["東海林", "しょうじ"])
def test_cursor_inside_inline_starts_with_the_complete_annotated_word(cursor_part):
    source = "Title: T\n\n.INT\n\n😀{{東海林|しょうじ}}さん。"
    data = {"source_fountain": source, "voice_assignments": [{"speaker": "ナレーター", "voice_id": "Kore"}]}
    plan = build_playback_plan(data, start_source_offset=source.index(cursor_part) + 1)
    assert plan.utterances[0].text == "{{東海林|しょうじ}}さん。"
    assert plan.utterances[0].reading_hints[0].reading == "しょうじ"


def test_ai_result_contains_only_global_entries_and_minor_readings_in_source():
    from narravant.services.pronunciation_generation import PronunciationGenerationService
    from test_pronunciation_generation import RepeatedWordAnalyzer

    source = "Title: T\n\n.INT\n\n人気の店、人気の店、人気のない道。"
    result = PronunciationGenerationService(RepeatedWordAnalyzer()).generate(source, PronunciationDictionary())
    assert [(e.scope.type, e.reading) for e in result.dictionary.entries] == [("document", "にんき")]
    assert result.source_fountain == "Title: T\n\n.INT\n\n人気の店、人気の店、{{人気|ひとけ}}のない道。"
    assert result.input_source_sha256 == sha256(source.encode()).hexdigest()


def test_existing_inline_and_user_common_are_preserved_and_readings_do_not_leak_to_ai():
    from narravant.services.pronunciation_generation import PronunciationGenerationService
    from test_pronunciation_generation import RepeatedWordAnalyzer

    class Recording(RepeatedWordAnalyzer):
        def extract_pronunciation_candidates(self, fragments, **kwargs):
            assert all("kana:" not in f["text"] and "ひとけ" not in f["text"] for f in fragments)
            return super().extract_pronunciation_candidates(fragments, **kwargs)

    source = "Title: T\n\n.INT\n\n人気の店と{{人気|ひとけ}}のない道。"
    dictionary = PronunciationDictionary.model_validate({"entries": [entry()]})
    result = PronunciationGenerationService(Recording()).generate(source, dictionary)
    assert result.source_fountain == source and result.dictionary.entries == dictionary.entries


def test_annotation_size_limit_keeps_both_source_and_existing_dictionary():
    from narravant.services.pronunciation_generation import PronunciationGenerationService
    from test_pronunciation_generation import RepeatedWordAnalyzer

    source = "Title: T\n\n.INT\n\n人気の店、人気の店、人気のない道。"
    result = PronunciationGenerationService(RepeatedWordAnalyzer()).generate(
        source, PronunciationDictionary(), max_source_bytes=len(source.encode())
    )
    assert result.source_fountain == source
    assert not result.dictionary.entries and result.dictionary.initialization == "failed"


def test_native_json_preserves_inline_without_initial_ai_generation():
    import json

    from narravant.services.ingestion import native_exchange_to_v1, validate_import
    from test_import_api import _native_bytes

    raw = json.loads(_native_bytes())
    raw["format_version"] = 2
    raw["document"]["pronunciation_dictionary"] = {"entries": [entry()]}
    raw["document"]["source_fountain"] += "\n\n{{人気|ひとけ}}のない道。"
    body = json.dumps(raw, ensure_ascii=False).encode()
    imported = validate_import(
        "synthetic.json", body, 1024 * 1024, pdf_max_pages=100, fdx_max_depth=32, txt_minimum_confidence=0.7
    )
    restored = native_exchange_to_v1(body.decode(), "synthetic", "owner", imported, max_points=100)
    assert restored["source_fountain"].endswith("{{人気|ひとけ}}のない道。")
    assert restored["pronunciation_dictionary"]["entries"][0]["scope"]["type"] == "document"


def test_other_double_braces_and_explanatory_brackets_are_unchanged():
    text = "literal {{name}} and (explanation)."
    assert "".join(t.value for t in parse_speech_notation(text).tokens) == text


def test_expanding_pronunciations_does_not_create_extra_requests_or_unbounded_text():
    text = "語と語と{{語|" + "い" * 80 + "}}。"
    source = "Title: T\n\n.INT\n\n" + text
    data = {
        "source_fountain": source,
        "voice_assignments": [{"speaker": "ナレーター", "voice_id": "Kore"}],
        "pronunciation_dictionary": {"entries": [entry("語", "あ" * 80)]},
    }
    from narravant.services.playback import PlaybackPlanError

    with pytest.raises(PlaybackPlanError):
        build_playback_plan(data)
    assert data["source_fountain"] == source


def test_english_replacement_does_not_reapply_inserted_readings():
    text = "We saw ABC, NASA and {{ABC|A B C}}."
    entries = [
        {**entry("ABC", "NASA"), "language_code": "en-US", "reading_format": "english_respelling"},
        {**entry("NASA", "NAS-uh"), "language_code": "en-US", "reading_format": "english_respelling"},
    ]
    u = FountainParser.parse("Title: T\n\n.INT\n\n" + text).all_utterances()[0]
    hints = resolve_readings(
        u, PronunciationDictionary.model_validate({"entries": entries}), language_code="en-US"
    ).hints
    segment = build_speech_segments(PlannedUtterance(1, 0, "N", "narrator", u.text, "Kore", reading_hints=hints))[0]
    sent = prepare_pronunciation_segment(segment, hints)
    assert sent.text == 'We saw "NASA", "NAS-uh" and "A B C".'
    assert not sent.style and u.text == text


def test_listener_reaction_does_not_accept_pronunciation_metadata():
    with pytest.raises(SpeechNotationError):
        parse_speech_notation("Check it. |{{API|A P I}}|", "Listener")


@pytest.mark.parametrize(
    "notation, expected",
    [
        ("{{人気|ひとけ}}", ("ja-JP", "kana", "ひとけ")),
        ("{{API|A P I}}", ("en-US", "letter_spelling", "A P I")),
        ("{{API|a p i}}", ("en-US", "letter_spelling", "a p i")),
        ("{{X|A}}", ("en-US", "letter_spelling", "A")),
        ("{{NASA|NAS-uh}}", ("en-US", "english_respelling", "NAS-uh")),
        ("{{Name|Showji}}", ("en-US", "english_respelling", "Showji")),
        ("{{語|カタカナー・よみ}}", ("ja-JP", "kana", "カタカナー・よみ")),
    ],
)
def test_prefixless_notation_infers_format_and_still_maps_original_word(notation, expected):
    from narravant.core.pronunciation_notation import parse_pronunciation_at

    annotation = parse_pronunciation_at(notation, 0)
    assert (annotation.language_code, annotation.reading_format, annotation.reading) == expected
    assert notation[annotation.word_start : annotation.word_end] == annotation.surface


@pytest.mark.parametrize("prefix", ["kana", "letters", "respell", "ja", "ls", "re", "unknown"])
def test_prefix_notation_is_not_supported(prefix):
    with pytest.raises(SpeechNotationError, match="invalid_pronunciation_notation"):
        parse_speech_notation("{{API|" + prefix + ":A P I}}")


def test_empty_prefixless_overrides_dictionary_and_keeps_listener_separate():
    text = "人気の店と{{人気|}}のない道。 |はい。|"
    u = FountainParser.parse("Title: T\n\n.INT\n\n@N\n[[listener:L]]\n" + text).all_utterances()[0]
    result = resolve_readings(u, PronunciationDictionary.model_validate({"entries": [entry()]}), language_code="ja-JP")
    assert [h.reading for h in result.hints] == ["にんき"]
    assert spoken_turns("N", u.speech_notation) == (("N", "人気の店と人気のない道。 "), ("L", "はい。"))
