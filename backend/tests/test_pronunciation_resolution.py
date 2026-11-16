import pytest

from narravant.core.fountain import FountainParser
from narravant.domain.pronunciation import PronunciationDictionary
from narravant.services.playback import PlannedUtterance
from narravant.services.pronunciation import prepare_pronunciation_segment, resolve_readings
from narravant.services.speech_segments import build_speech_segments
from test_pronunciation_dictionary import dictionary


def test_long_word_span_is_not_cut_and_wrapped_text_is_send_copy_only():
    text = "a" * 177 + " API ready."
    u = FountainParser.parse("Title: T\n\n.INT\n\n" + text).all_utterances()[0]
    value = dictionary()
    value["entries"][0].update(surface="API", reading="A P I", reading_format="letter_spelling", language_code="en-US")
    r = resolve_readings(u, PronunciationDictionary.model_validate(value), language_code="en-US")
    planned = PlannedUtterance(
        1, 0, "Narrator", "narrator", text, "Kore", performance_direction="calm", reading_hints=r.hints
    )
    segments = build_speech_segments(planned)
    assert sum("API" in s.text for s in segments) == 1
    sent = [prepare_pronunciation_segment(s, r.hints) for s in segments]
    assert sum('"A P I"' in s.text for s in sent) == 1
    assert all(s.style == "calm" for s in (*segments, *sent))
    assert planned.text == text
    legacy = PlannedUtterance(1, 0, "Narrator", "narrator", text, "Kore", "", None, None, False, "en-US")
    assert build_speech_segments(legacy)[0].language_code == "en-US"


def test_source_map_handles_notes_multiline_emoji_and_forced_action():
    source = "  Title: T\n\n.INT\n\n!😀人気の店\n[[人気の注記]]\n  人気のない道。\n"
    u = FountainParser.parse(source).all_utterances()[0]
    assert len(u.source_spans) == 2
    for span in u.source_spans:
        assert source[span.source_start : span.source_end] == u.text[span.text_start : span.text_end]
    assert u.text == "😀人気の店 人気のない道。"


@pytest.mark.parametrize(
    "text,expected",
    [("API CAPITAL APIv2 (API) [API]", [0]), ("一日と十一日", [0]), ("骸と亡骸と骸骨", [0])],
)
def test_common_reading_boundaries(text, expected):
    u = FountainParser.parse("Title: T\n\n.INT\n\n" + text).all_utterances()[0]
    v = dictionary()
    if text.startswith("API"):
        v["entries"][0].update(surface="API", language_code="en-US", reading="A P I", reading_format="letter_spelling")
    elif text.startswith("骸"):
        v["entries"][0].update(surface="骸", reading="むくろ")
    else:
        v["entries"][0].update(surface="一日", reading="ついたち")
    d = PronunciationDictionary.model_validate(v)
    assert [h.start for h in resolve_readings(u, d, language_code=d.entries[0].language_code).hints] == expected


def test_cursor_keeps_utterance_identity_and_only_remaining_complete_hints():
    from narravant.services.playback import build_playback_plan

    source = "  Title: T\n\n.INT\n\n@ナレーター\n😀東海林さんと東海林さん。"
    v = dictionary()
    data = {
        "source_fountain": source,
        "voice_assignments": [{"speaker": "ナレーター", "voice_id": "Kore"}],
        "pronunciation_dictionary": v,
    }
    cursor = source.index("東海林") + 1
    plan = build_playback_plan(data, start_source_offset=cursor)
    u = plan.utterances[0]
    assert u.utterance_index == 0 and u.text == "海林さんと東海林さん。"
    assert [h.surface for h in u.reading_hints] == ["東海林"]
    assert data["source_fountain"] == source
    off = build_playback_plan(data).utterances[0]
    assert len(off.reading_hints) == 2
    assert off.text.startswith("😀")


def test_style_budget_preflight_preserves_original_acting():
    from narravant.domain.pronunciation import ReadingHint, SourceTextSpan
    from narravant.services.speech_segments import SegmentVoice, SpeechSegment

    hint = ReadingHint("synthetic", 0, 3, "東海林", "しょうじ", "kana")
    base = SpeechSegment(
        "東海林", SegmentVoice("A", "Kore"), None, "a" * 501, source_spans=(SourceTextSpan(0, 3, 0, 3),)
    )
    with pytest.raises(ValueError, match="style_budget"):
        prepare_pronunciation_segment(base, (hint,))
    assert base.style == "a" * 501 and base.text == "東海林"
    assert prepare_pronunciation_segment(base, ()) is base


def test_excessive_repetitions_fail_before_synthesis_but_empty_dictionary_keeps_playback():
    from narravant.services.playback import PlaybackPlanError, build_playback_plan

    text = "東海林さんと" * 5001
    v = dictionary()
    data = {
        "source_fountain": "Title: T\n\n.INT\n\n" + text,
        "voice_assignments": [{"speaker": "ナレーター", "voice_id": "Kore"}],
        "pronunciation_dictionary": v,
    }
    with pytest.raises(PlaybackPlanError, match="resolution_limit"):
        build_playback_plan(data)
    data["pronunciation_dictionary"] = {**v, "entries": []}
    assert build_playback_plan(data).utterances[0].text == text


@pytest.mark.parametrize(
    "text, surface, reading, language, reading_format, script_language",
    [
        ("日本語のAPIを確認した。", "API", "A P I", "en-US", "letter_spelling", "ja-JP"),
        ("He said 東海林 and left.", "東海林", "しょうじ", "ja-JP", "kana", "en-US"),
    ],
)
def test_registered_pronunciation_always_applies_across_script_languages(
    text, surface, reading, language, reading_format, script_language
):
    u = FountainParser.parse("Title: T\n\n.INT\n\n" + text).all_utterances()[0]
    value = dictionary()
    value["entries"][0].update(surface=surface, reading=reading, language_code=language, reading_format=reading_format)
    result = resolve_readings(u, PronunciationDictionary.model_validate(value), language_code=script_language)
    assert [h.reading for h in result.hints] == [reading]
    segment = build_speech_segments(
        PlannedUtterance(1, 0, "Narrator", "narrator", text, "Kore", reading_hints=result.hints)
    )[0]
    sent = prepare_pronunciation_segment(segment, result.hints)
    assert reading in sent.text and sent.style == segment.style
    assert u.text == text


def test_inline_overrides_common_and_ambiguous_defaults_are_not_order_dependent():
    from uuid import uuid4

    u = FountainParser.parse("Title: T\n\n.INT\n\nAPIを確認した。").all_utterances()[0]
    jp = {**dictionary()["entries"][0], "surface": "API", "reading": "エーピーアイ"}
    en = {**jp, "id": str(uuid4()), "language_code": "en-US", "reading_format": "letter_spelling", "reading": "A P I"}
    for entries in ([jp, en], [en, jp]):
        result = resolve_readings(
            u, PronunciationDictionary.model_validate({"entries": entries}), language_code="ja-JP"
        )
        assert not result.hints
        assert {d.reason for d in result.diagnostics} == {"ambiguous_pronunciation"}
    u = FountainParser.parse("Title: T\n\n.INT\n\n{{API|A P I}}を確認した。").all_utterances()[0]
    result = resolve_readings(u, PronunciationDictionary.model_validate({"entries": [jp, en]}), language_code="ja-JP")
    assert [h.reading for h in result.hints] == ["A P I"]


def test_playback_uses_mixed_language_entries():
    from uuid import uuid4

    from narravant.services.playback import build_playback_plan

    jp = dictionary()["entries"][0]
    en = {
        **jp,
        "id": str(uuid4()),
        "surface": "API",
        "language_code": "en-US",
        "reading_format": "letter_spelling",
        "reading": "A P I",
    }
    source = "Title: T\n\n.INT\n\n東海林さんがAPIを確認した。"
    data = {
        "source_fountain": source,
        "voice_assignments": [{"speaker": "ナレーター", "voice_id": "Kore"}],
        "pronunciation_dictionary": {"entries": [jp, en]},
    }
    planned = build_playback_plan(data).utterances[0]
    assert [h.reading for h in planned.reading_hints] == ["しょうじ", "A P I"]
    sent = prepare_pronunciation_segment(build_speech_segments(planned)[0], planned.reading_hints)
    assert sent.text == '「しょうじ」さんが"A P I"を確認した。'
    assert not sent.style
    assert data["source_fountain"] == source
