"""Wrapped readings change only the provider copy, never manuscript positions."""

from copy import deepcopy
from uuid import uuid4

import pytest

from narravant.domain.pronunciation import PronunciationDictionary, ReadingHint, SourceTextSpan
from narravant.services.playback import PlaybackPlanError, build_playback_plan
from narravant.services.pronunciation import prepare_pronunciation_segment
from narravant.services.speech_segments import SegmentVoice, SpeechSegment, build_speech_segments
from narravant.services.tts import GeminiTtsClient, TtsPlaybackCoordinator


@pytest.mark.parametrize(
    "surface,reading,fmt,expected",
    [
        ("信夫郡", "しのぶごおり", "kana", "「しのぶごおり」"),
        ("信夫郡", "シノブゴオリ", "kana", "「しのぶごおり」"),
        ("API", "A P I", "letter_spelling", '"A P I"'),
        ("API", "a p i", "letter_spelling", '"A P I"'),
        ("API", "ay-pee-eye", "english_respelling", '"ay-pee-eye"'),
        ("NASA", "NAS-uh", "english_respelling", '"NAS-uh"'),
    ],
)
def test_all_confirmed_readings_are_wrapped_in_send_copy(surface, reading, fmt, expected):
    text = "😀 " + surface + "（説明用）へ。"
    start = text.index(surface)
    base = SpeechSegment(
        text, SegmentVoice("A", "Kore"), None, "calm", source_spans=(SourceTextSpan(0, len(text), 0, len(text)),)
    )
    hint = ReadingHint("entry", start, start + len(surface), surface, reading, fmt)
    sent = prepare_pronunciation_segment(base, (hint,))
    assert sent.text == "😀 " + expected + "（説明用）へ。"
    assert sent.style == base.style == "calm"
    assert base.text == text and sent.source_spans == base.source_spans
    assert hint.reading == reading


def test_full_acting_style_is_not_consumed_by_pronunciation_instructions():
    base = SpeechSegment(
        "東海林", SegmentVoice("A", "Kore"), None, "a" * 500, source_spans=(SourceTextSpan(0, 3, 0, 3),)
    )
    hint = ReadingHint("entry", 0, 3, "東海林", "しょうじ", "kana")
    sent = prepare_pronunciation_segment(base, (hint,))
    assert sent.text == "「しょうじ」" and sent.style == base.style
    assert prepare_pronunciation_segment(base, ()) is base


@pytest.mark.parametrize("prefix,over_budget", [(173, False), (174, True)])
def test_wrappers_count_towards_existing_budget_without_resplitting(prefix, over_budget):
    text = "あ" * prefix + "語"
    base = SpeechSegment(
        text, SegmentVoice("A", "Kore"), None, "", source_spans=(SourceTextSpan(0, len(text), 0, len(text)),)
    )
    hint = ReadingHint("entry", prefix, prefix + 1, "語", "あいうえお", "kana")
    if over_budget:
        with pytest.raises(ValueError, match="replacement_budget"):
            prepare_pronunciation_segment(base, (hint,))
    else:
        assert len(prepare_pronunciation_segment(base, (hint,)).text) == 180
    assert base.text == text and not base.style


@pytest.mark.parametrize(
    "serialized,start_at_target,language,surface,reading,fmt,expected",
    [
        (False, False, "ja-JP", "青葉郡", "アオバゴオリ", "kana", "「あおばごおり」"),
        (True, True, "ja-JP", "青葉郡", "アオバゴオリ", "kana", "「あおばごおり」"),
        (False, True, "en-US", "API", "A P I", "letter_spelling", '"A P I"'),
        (True, False, "en-US", "API", "A P I", "letter_spelling", '"A P I"'),
        (False, False, "en-US", "API", "ay-pee-eye", "english_respelling", '"ay-pee-eye"'),
        (True, True, "en-US", "API", "ay-pee-eye", "english_respelling", '"ay-pee-eye"'),
    ],
)
async def test_snapshot_and_cursor_send_wrapped_reading_without_pronunciation_style(
    monkeypatch,
    serialized,
    start_at_target,
    language,
    surface,
    reading,
    fmt,
    expected,
):
    import json

    from test_tts_stream import _StubAsyncClient, _StubResponse

    body = (
        f"はじめの文。{surface}へ向かった。" if language == "ja-JP" else f"We started. We checked the {surface} guide."
    )
    source = "Title: Synthetic\n\n.INT #9#\n\n" + body
    entry = {
        "id": str(uuid4()),
        "surface": surface,
        "reading": reading,
        "reading_format": fmt,
        "language_code": language,
    }
    data = {
        "source_fountain": source,
        "pronunciation_dictionary": {"entries": [entry]},
        "voice_assignments": [{"speaker": "ナレーター", "voice_id": "Kore"}],
    }
    if serialized:
        data["pronunciation_dictionary"] = json.loads(
            PronunciationDictionary.model_validate(data["pronunciation_dictionary"]).model_dump_json()
        )
        data = json.loads(json.dumps(data))
    before = deepcopy(data)
    plan = build_playback_plan(
        data, start_scene=9, **({"start_source_offset": source.index(surface)} if start_at_target else {})
    )
    count = sum(len(build_speech_segments(u)) for u in plan.utterances)
    _StubAsyncClient.requests = []
    _StubAsyncClient.responses = [
        _StubResponse(200, lines=['data: {"candidates":[{"content":{"parts":[{"inlineData":{"data":"AAA="}}]}}]}'])
        for _ in range(count)
    ]
    monkeypatch.setattr("narravant.services.tts.httpx.AsyncClient", _StubAsyncClient)
    events = [
        e
        async for e in TtsPlaybackCoordinator(GeminiTtsClient(api_key="synthetic", max_attempts=1)).run_stream(
            plan.utterances
        )
    ]
    parts = [r["json"]["contents"][0]["parts"][0] for _, r in _StubAsyncClient.requests]
    assert sum(expected in p["text"] for p in parts) == 1
    assert all("speechMetadata" not in p for p in parts)
    assert len(_StubAsyncClient.requests) == count
    assert data == before and events[-1]["type"] == "playback_complete"


def test_over_budget_playback_fails_before_provider_without_changing_source():
    source = "Title: Synthetic\n\n.INT\n\n語と語と語。"
    entry = {
        "id": str(uuid4()),
        "surface": "語",
        "reading": "あ" * 80,
        "language_code": "ja-JP",
        "reading_format": "kana",
    }
    data = {
        "source_fountain": source,
        "pronunciation_dictionary": {"entries": [entry]},
        "voice_assignments": [{"speaker": "ナレーター", "voice_id": "Kore"}],
    }
    with pytest.raises(PlaybackPlanError, match="replacement_budget"):
        build_playback_plan(data)
    assert data["source_fountain"] == source
