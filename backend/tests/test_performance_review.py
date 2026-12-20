from threading import Barrier
from time import monotonic
from types import SimpleNamespace

import pytest

from narravant.api.playback import PlaybackStartRequest
from narravant.core.fountain import FountainParser
from narravant.services.narrative_adaptation import NarrativeAdaptationError
from narravant.services.performance_review import (
    InlineCue,
    PerformanceReviewConfig,
    PerformanceReviewResult,
    PerformanceReviewService,
    TurnPerformance,
    apply_performance_review,
)
from narravant.services.playback import build_playback_plan


@pytest.mark.parametrize(
    "source",
    [
        "INT. ROOM - DAY #1#\n\n@MINA\nHello ice cream.\n",
        "\r\nINT. ROOM - DAY #1#\r\n\r\n@ミナ\r\n待って😀。来るのね。\r\n",
        "INT. ROOM - DAY #1#\n\n@Narrator\nHello.\nWorld.\n",
    ],
)
def test_renderer_preserves_words_tags_and_untouched_material(source):
    text = FountainParser.parse(source).all_utterances()[0].text
    edit = TurnPerformance(
        scene_number=1,
        utterance_index=0,
        split_offsets=[],
        styles=["calm"],
        insertions=[InlineCue(offset=0, tag="breath")],
    )
    rendered = apply_performance_review(source, [edit])
    turns = FountainParser.parse(rendered).all_utterances()
    assert turns[0].text == "<breath>" + text
    assert turns[0].performance_direction == "calm"


@pytest.mark.parametrize("style", ["x" * 121, "calm\n@EVIL", "（別話者）"])
def test_renderer_rejects_control_line_injection(style):
    edit = TurnPerformance(scene_number=1, utterance_index=0, split_offsets=[], styles=[style], insertions=[])
    with pytest.raises(ValueError):
        apply_performance_review("INT. ROOM - DAY #1#\n\n@MINA\nHello.\n", [edit])


def test_existing_direction_and_pause_are_preserved():
    source = "INT. ROOM - DAY #1#\n\n@MINA\n(urgent)\nHello.<short pause> Wait.\n"
    edit = TurnPerformance(scene_number=1, utterance_index=0, split_offsets=[], styles=["calm"], insertions=[])
    with pytest.raises(ValueError, match="existing_direction"):
        apply_performance_review(source, [edit], preserve_existing_directions=True)
    edit.styles = ["urgent"]
    edit.insertions = [InlineCue(offset=6, tag="long pause")]
    with pytest.raises(ValueError):
        apply_performance_review(source, [edit])


class FakePerformanceClient:
    def __init__(self):
        self.windows = []
        self.scenes = []

    def summarize_performance_window(self, text, numbers, analysis, *, deadline, ensure_not_cancelled=None):
        self.windows.append((text, numbers))
        return {number: "静かな確認" for number in numbers}

    def review_scene_performance(self, number, utterances, context, **kwargs):
        self.scenes.append((number, context, kwargs))
        return PerformanceReviewResult(edits=[])


def test_context_covers_all_scenes_without_persistence_or_rewrite():
    client = FakePerformanceClient()
    service = PerformanceReviewService(client, PerformanceReviewConfig(window_max_characters=70))
    source = "INT. ROOM - DAY #1#\n\n@ミナ\n" + "待つの？" * 30 + "\n\nINT. ROAD - DAY #2#\n\n@ミナ\n行くのね。\n"
    result = service.review_performance(
        source,
        SimpleNamespace(metadata={"synopsis": "あらすじ"}),
        source_cards=(),
        deadline=monotonic() + 10,
        ensure_not_cancelled=lambda: None,
        on_progress=lambda _: None,
        preserve_existing_directions=True,
    )
    assert result == source
    assert [v[0] for v in client.scenes] == [1, 2]
    assert all(set(v[1].scene_intents) == {1, 2} for v in client.scenes)
    assert all(len(text) <= 70 for text, _ in client.windows)


def test_parallel_scene_reviews_overlap_and_apply_in_order():
    source = (
        "INT. FIRST - DAY #1#\n\n@MINA\nFirst line.\n\n"
        "INT. SECOND - DAY #2#\n\n@MINA\nSecond line.\n"
    )
    barrier = Barrier(2, timeout=3)
    progress = []

    class Client(FakePerformanceClient):
        def review_scene_performance(self, number, utterances, context, **kwargs):
            barrier.wait()
            return PerformanceReviewResult(edits=[
                TurnPerformance(
                    scene_number=number, utterance_index=0, split_offsets=[],
                    styles=[f"delivery {number}"], insertions=[],
                ),
            ])

    result = PerformanceReviewService(Client(), PerformanceReviewConfig(parallel_scenes=2)).review_performance(
        source, SimpleNamespace(metadata={}), source_cards=(), deadline=monotonic() + 10,
        ensure_not_cancelled=lambda: None, on_progress=progress.append, preserve_existing_directions=False,
    )
    assert progress == [1, 2]
    assert [(turn.text, turn.performance_direction) for turn in FountainParser.parse(result).all_utterances()] == [
        ("First line.", "delivery 1"), ("Second line.", "delivery 2"),
    ]


def test_scene_retry_receives_fixed_reason_and_can_recover(caplog):
    source = "INT. ROOM - DAY #1#\n\n@MINA\nHello.<short pause> Wait.\n"
    reasons = []

    class Client(FakePerformanceClient):
        def review_scene_performance(self, number, utterances, context, **kwargs):
            reasons.append(kwargs.get("retry_reason"))
            return PerformanceReviewResult(edits=[
                TurnPerformance(
                    scene_number=1, utterance_index=0, split_offsets=[], styles=["calm"],
                    insertions=[] if kwargs.get("retry_reason") else [InlineCue(offset=6, tag="long pause")],
                ),
            ])

    result = PerformanceReviewService(Client(), PerformanceReviewConfig()).review_performance(
        source, SimpleNamespace(metadata={}), source_cards=(), deadline=monotonic() + 10,
        ensure_not_cancelled=lambda: None, on_progress=lambda _: None, preserve_existing_directions=False,
    )
    assert reasons == [None, "performance_adjacent_pause"]
    turn, = FountainParser.parse(result).all_utterances()
    assert turn.text == "Hello.<short pause> Wait." and turn.performance_direction == "calm"
    assert not [record for record in caplog.records if record.levelname == "WARNING"]


def test_invalid_context_is_retried_with_fixed_reason_only(caplog):
    client = FakePerformanceClient()

    def invalid(*args, **kwargs):
        client.windows.append(None)
        return {999: "PRIVATE_SENTINEL"}

    client.summarize_performance_window = invalid
    service = PerformanceReviewService(client, PerformanceReviewConfig())
    with pytest.raises(NarrativeAdaptationError):
        service.review_performance(
            "INT. ROOM - DAY #1#\n\n@MINA\nHello.\n",
            SimpleNamespace(metadata={}),
            source_cards=(),
            deadline=monotonic() + 10,
            ensure_not_cancelled=lambda: None,
            on_progress=lambda _: None,
            preserve_existing_directions=False,
        )
    assert len(client.windows) == 2
    assert "PRIVATE_SENTINEL" not in caplog.text


def test_expired_deadline_makes_no_provider_requests():
    client = FakePerformanceClient()
    with pytest.raises(NarrativeAdaptationError):
        PerformanceReviewService(client, PerformanceReviewConfig()).build_performance_context(
            "INT. ROOM - DAY #1#\n\nHello.\n",
            SimpleNamespace(metadata={}),
            deadline=0,
            ensure_not_cancelled=lambda: None,
        )
    assert client.windows == []


@pytest.mark.parametrize("splits,styles", [([], ["calm"]), ([7], ["calm", "urgent"])])
def test_note_inside_utterance_is_retained(splits, styles):
    source = "INT. ROOM - DAY #1#\n\n@MINA\nHello.\n[[note\nwith detail]]\nWorld.\n"
    edit = TurnPerformance(scene_number=1, utterance_index=0, split_offsets=splits, styles=styles, insertions=[])
    rendered = apply_performance_review(source, [edit])
    assert "[[note\nwith detail]]\n" in rendered
    turns = FountainParser.parse(rendered).all_utterances()
    assert [u.text for u in turns] == (["Hello. World."] if not splits else ["Hello.", "World."])


def test_adjacent_pauses_across_split_are_rejected():
    source = "INT. ROOM - DAY #1#\n\n@MINA\nHello.<short pause> World.\n"
    edit = TurnPerformance(
        scene_number=1,
        utterance_index=0,
        split_offsets=[19],
        styles=["calm", "urgent"],
        insertions=[InlineCue(offset=19, tag="long pause")],
    )
    with pytest.raises(ValueError, match="adjacent_pause"):
        apply_performance_review(source, [edit])


@pytest.mark.parametrize("speaker", ["MINA", "Narrator"])
def test_dialogue_exclamation_is_not_forced_action(speaker):
    source = f"INT. ROOM - DAY #1#\n\n@{speaker}\n!Stop!\n"
    edit = TurnPerformance(scene_number=1, utterance_index=0, split_offsets=[], styles=['urgent'], insertions=[])
    result = apply_performance_review(source, [edit])
    assert FountainParser.parse(result).all_utterances()[0].text == '!Stop!'


def test_generation_stream_progress_checks_cancellation(monkeypatch):
    from narravant.services.vertex_analysis import CanonicalAnalysis, VertexDocumentAnalyzer
    analyzer = VertexDocumentAnalyzer.__new__(VertexDocumentAnalyzer)
    analyzer.performance_review_max_output_tokens = 4096
    def cancelled():
        raise RuntimeError('synthetic cancellation')
    def collect(**kwargs):
        kwargs['on_progress'](1)
        pytest.fail('cancelled stream continued')
    monkeypatch.setattr(analyzer, '_collect_stream_text', collect)
    with pytest.raises(RuntimeError, match='synthetic cancellation'):
        analyzer.summarize_performance_window('Hello.', [1],
            CanonicalAnalysis(metadata={}, emotion_arc={}, characters=[], turning_points=[]),
            deadline=monotonic() + 10, ensure_not_cancelled=cancelled)


def test_generation_methods_use_frozen_edits_and_shared_deadline(monkeypatch):
    from narravant.services.performance_review import PerformanceContext
    from narravant.services.vertex_analysis import CanonicalAnalysis, CollectedStream, VertexDocumentAnalyzer

    analyzer = VertexDocumentAnalyzer.__new__(VertexDocumentAnalyzer)
    analyzer.performance_review_max_output_tokens = 4096
    calls = []

    def collect(**kwargs):
        calls.append(kwargs)
        text = (
            '{"scenes":[{"scene_number":1,"intent":"静かな確認"}]}'
            if kwargs["operation"] == "performance_context"
            else '{"edits":[]}'
        )
        return CollectedStream(text, len(text), ("STOP",))

    monkeypatch.setattr(analyzer, "_collect_stream_text", collect)
    analysis = CanonicalAnalysis(
        metadata={"synopsis": "合成あらすじ"}, emotion_arc={}, characters=[], turning_points=[]
    )
    source = "INT. ROOM - DAY #1#\n\n@ミナ\n待つの？来るのね。\n"
    assert analyzer.summarize_performance_window(source, [1], analysis, deadline=12345) == {1: "静かな確認"}
    response = analyzer.review_scene_performance(
        1,
        FountainParser.parse(source).all_utterances(),
        PerformanceContext("合成あらすじ", {1: "静かな確認"}),
        related_turns=[],
        source_cards=[],
        deadline=12345,
        preserve_existing_directions=True,
    )
    assert response.edits == []
    assert all(c["processing_deadline"] == 12345 and c["max_output_tokens"] == 4096 for c in calls)
    assert "candidate_offsets" in calls[1]["contents"]
    assert "120" in calls[1]["contents"]
    schema = calls[1]["config"]["response_json_schema"]
    assert schema["additionalProperties"] is False


@pytest.mark.parametrize(
    ("language_code", "first", "second", "known", "purpose", "restraint"),
    [
        ("ja-JP", "どの道を行くの？", "橋は塞がっていたよ。", "橋が通れない", "相手を引き止める",
         "気づいたことを悟らせない"),
        ("en-US", "Which way are you going?", "The bridge was blocked.", "The bridge is blocked",
         "Keep the other person waiting", "Keep the suspicion out of the delivery"),
    ],
)
def test_reviewed_source_intent_is_scoped_to_the_matching_turn(
    monkeypatch, language_code, first, second, known, purpose, restraint
):
    import json

    from narravant.services.narrative_adaptation import (
        AdaptationResult,
        SceneContext,
        SourceAnchor,
        SourceContext,
        StoryEvent,
    )
    from narravant.services.performance_review import ReviewedPerformanceEvidence, SourcePerformanceIntent
    from narravant.services.speech_segments import build_speech_segments
    from narravant.services.tts import build_tts_request
    from narravant.services.vertex_analysis import CanonicalAnalysis, CollectedStream, VertexDocumentAnalyzer

    fountain = f"INT. ROOM #1#\n\n@MINA\n{first}\n\nEXT. ROAD #2#\n\n@MINA\n{second}\n"
    original = f"{known}。{purpose}。{restraint}。\n{second}"
    end = original.index("\n")
    source = SourceContext.from_text(original, ())
    first_event = StoryEvent(event_id="wait", summary=purpose, source_anchor=SourceAnchor.text(0, end))
    later_event = StoryEvent(
        event_id="reveal", summary=second, source_anchor=SourceAnchor.text(end + 1, len(original))
    )
    adaptation = AdaptationResult(
        fountain=fountain,
        source_context=source,
        scene_contexts={1: SceneContext(1, (), (first_event,), ()), 2: SceneContext(2, (), (later_event,), ())},
    )
    evidence = ReviewedPerformanceEvidence(adaptation, (
        SourcePerformanceIntent(1, 0, "MINA", first, "wait", original[:end], purpose, known, restraint),
        SourcePerformanceIntent(1, 0, "MINA", first, "reveal", second, "Future event must stay out"),
        SourcePerformanceIntent(2, 0, "MINA", second, "reveal", "Different source text", "Unsupported purpose"),
        SourcePerformanceIntent(2, 0, "OTHER", second, "reveal", second, "Different speaker must stay out"),
    ))
    analyzer = VertexDocumentAnalyzer.__new__(VertexDocumentAnalyzer)
    analyzer.performance_review_max_output_tokens = 4096
    analysis = CanonicalAnalysis(metadata={}, emotion_arc={}, characters=[], turning_points=[])
    calls = []

    def collect(**kwargs):
        calls.append(kwargs)
        if kwargs["operation"] == "performance_context":
            response = '{"scenes":[{"scene_number":1,"intent":"Wait."},{"scene_number":2,"intent":"Reply."}]}'
        else:
            data = json.loads(kwargs["contents"].rsplit("\n", 1)[1])
            edits = [dict(scene_number=1, utterance_index=0, split_offsets=[], styles=["calm"], insertions=[])]
            response = json.dumps({"edits": edits if data["context"].get("reviewed_turn_intents") else []})
        return CollectedStream(response, len(response), ("STOP",))

    monkeypatch.setattr(analyzer, "_collect_stream_text", collect)
    service = PerformanceReviewService(analyzer, PerformanceReviewConfig())
    options = dict(
        source_cards=(), deadline=monotonic() + 10, ensure_not_cancelled=lambda: None,
        on_progress=lambda _: None, preserve_existing_directions=False,
    )
    assert service.review_performance(fountain, analysis, **options) == fountain
    baseline = calls[:]
    calls.clear()
    candidate = service.review_performance(fountain, analysis, reviewed_evidence=evidence, **options)
    expected_operations = ["performance_context", "performance_review", "performance_review"]
    assert [call["operation"] for call in baseline] == [call["operation"] for call in calls] == expected_operations
    assert [call["max_output_tokens"] for call in calls] == [4096] * 3
    assert [call["processing_deadline"] for call in calls] == [options["deadline"]] * 3
    for index in (0, 2):
        assert {key: value for key, value in calls[index].items() if key != "on_progress"} == {
            key: value for key, value in baseline[index].items() if key != "on_progress"
        }
    assert calls[1]["config"] == baseline[1]["config"]
    extra_bytes = len(calls[1]["contents"].encode()) - len(baseline[1]["contents"].encode())
    assert 0 < extra_bytes < 1000
    candidate_data = json.loads(calls[1]["contents"].rsplit("\n", 1)[1])
    assert candidate_data["context"]["reviewed_turn_intents"] == [
        dict(utterance_index=0, purpose=purpose, known=known, restraint=restraint)
    ]
    assert "Future event must stay out" not in calls[1]["contents"]
    assert "Unsupported purpose" not in calls[2]["contents"]
    assert "Different speaker must stay out" not in calls[2]["contents"]
    before, after = FountainParser.parse(fountain), FountainParser.parse(candidate)
    assert [scene.heading for scene in before.scenes] == [scene.heading for scene in after.scenes]
    assert [(u.speaker, u.text) for u in before.all_utterances()] == [
        (u.speaker, u.text) for u in after.all_utterances()
    ]
    assert after.all_utterances()[0].performance_direction == "calm"

    def tts_body(script):
        plan = build_playback_plan({
            "source_fountain": script,
            "voice_assignments": [
                {"speaker": "MINA", "voice_id": "voice_synthetic_mina"},
                {"speaker": "Narrator", "voice_id": "voice_synthetic_narrator"},
            ],
        }, start_utterance_index=1)
        segments = build_speech_segments(plan.utterances[0])
        assert len(segments) == 1
        return build_tts_request(segments[0], "gemini-3.8-flash-tts", language_code)

    baseline_tts = tts_body(fountain)
    candidate_tts = tts_body(candidate)
    assert candidate_tts["contents"][0]["parts"][0].pop("speechMetadata") == {"style": "calm"}
    assert candidate_tts == baseline_tts

    calls.clear()
    edited = fountain.replace(first, first + "!")
    assert service.review_performance(edited, analysis, reviewed_evidence=evidence, **options) == edited
    assert all("reviewed_turn_intents" not in call["contents"] for call in calls)


@pytest.mark.parametrize(
    ("change", "expected"),
    [
        ("same", {"utterance_index": 1, "previous_utterance_index": 0}),
        ("reordered", None),
        ("wrong speaker", None),
        ("case-folded speaker", None),
        ("duplicated", None),
        ("outside anchor", None),
        ("direction without predecessor", None),
    ],
)
def test_import_performance_grounds_turns_in_preserved_source_order(change, expected):
    import json

    from narravant.services.narrative_adaptation import (
        AdaptationResult,
        SceneContext,
        SourceAnchor,
        SourceContext,
        StoryEvent,
    )
    from narravant.services.vertex_analysis import CanonicalAnalysis, CollectedStream, VertexDocumentAnalyzer

    first = "@INEZ\nThree flashes mean the crossing is clear."
    second = "@OMAR\nThen wait until the rope is tied."
    source = (
        f"\nTitle: Synthetic\n\nINT. ROOM #1#\n\n{first}\n\n"
        "@OMAR\n(with quiet urgency)\nThen wait until the rope is tied."
        "\n\nEXT. DOCK #2#\n\n@OMAR\nThe messenger was an impostor.\n"
    )
    turns = [first, second]
    if change == "reordered":
        turns = [second, first]
    elif change == "wrong speaker":
        turns[1] = second.replace("@OMAR", "@MINA")
    elif change == "case-folded speaker":
        source = source.replace("@OMAR", "@Straße", 1)
        turns[1] = second.replace("@OMAR", "@STRASSE")
    elif change == "duplicated":
        turns.append(second)
    elif change == "direction without predecessor":
        source = source.replace(first + "\n\n", "")
        turns = [second]
    draft = "INT. ROOM #1#\n\n" + "\n\n".join(turns)
    start = source.index("Then wait") if change == "direction without predecessor" else 0
    end = source.index("EXT. DOCK") if change != "outside anchor" else source.index("@OMAR")
    event = StoryEvent(
        event_id="signal",
        summary="The signal is delayed.",
        source_anchor=SourceAnchor.text(start, end),
        knowledge_changes={"OMAR": "Knowledge acquired later must stay out."},
    )
    adaptation = AdaptationResult(
        fountain=draft, source_context=SourceContext.from_text(source, ()),
        scene_contexts={1: SceneContext(1, (), (event,), ())},
    )
    analyzer = VertexDocumentAnalyzer.__new__(VertexDocumentAnalyzer)
    analyzer.performance_review_max_output_tokens = 4096
    captured = []

    def collect(**kwargs):
        captured.append(kwargs)
        text = (
            '{"scenes":[{"scene_number":1,"intent":"Agree when to send the signal."}]}'
            if kwargs["operation"] == "performance_context"
            else '{"edits":[]}'
        )
        return CollectedStream(text, len(text), ("STOP",))

    analyzer._collect_stream_text = collect
    service = PerformanceReviewService(analyzer, PerformanceReviewConfig())
    analysis = CanonicalAnalysis(metadata={}, emotion_arc={}, characters=[], turning_points=[])
    opts = dict(
        source_cards=(), deadline=monotonic() + 10, ensure_not_cancelled=lambda: None,
        on_progress=lambda _: None, preserve_existing_directions=False,
    )
    assert service.review_performance(draft, analysis, **opts) == draft
    baseline_prompt = captured[-1]["contents"]
    captured.clear()
    assert service.review_performance(draft, analysis, source_adaptation=adaptation, **opts) == draft
    assert [call["operation"] for call in captured] == ["performance_context", "performance_review"]
    assert {call["max_output_tokens"] for call in captured} == {4096}
    assert {call["processing_deadline"] for call in captured} == {opts["deadline"]}
    prompt = captured[-1]["contents"]
    assert "impostor" not in prompt and "Knowledge acquired later" not in prompt and "with quiet urgency" not in prompt
    if expected is None:
        assert prompt == baseline_prompt
    else:
        body = json.loads(prompt.rsplit("\n", 1)[1])
        assert body["context"]["source_turns"] == [expected]


def test_review_changes_directions_without_rewriting_dialogue():
    source = "INT. ROOM - DAY #1#\n\n@ミナ\n待つの？来るのね。\n"
    edit = TurnPerformance(
        scene_number=1, utterance_index=0, split_offsets=[4], styles=["不安を抑えて", "ほっとして"], insertions=[]
    )
    result = apply_performance_review(source, [edit])
    turns = FountainParser.parse(result).all_utterances()
    assert [u.text for u in turns] == ["待つの？", "来るのね。"]
    assert "".join(u.text for u in turns) == "待つの？来るのね。"
    assert [u.performance_direction for u in turns] == edit.styles


@pytest.mark.parametrize("offset", [0, 1, 99, -1])
def test_review_rejects_unoffered_offsets(offset):
    source = "INT. ROOM - DAY #1#\n\n@MINA\nHello world.\n"
    edit = TurnPerformance(
        scene_number=1, utterance_index=0, split_offsets=[offset], styles=["calm", "urgent"], insertions=[]
    )
    with pytest.raises(ValueError):
        apply_performance_review(source, [edit])


def test_review_empty_edits_preserve_exact_source():
    source = "\r\nINT. ROOM - DAY #1#\r\n\r\n@MINA\r\nHello world.\r\n"
    assert apply_performance_review(source, []) == source


def test_parenthetical_after_speech_starts_next_performance_turn():
    source = "INT. ROOM - DAY #1#\n\n@ミナ\n(不安を抑えて)\nここで待つの？\n(ほっとして)\nあなたも来るのね。\n"
    turns = FountainParser.parse(source).all_utterances()
    assert [(u.text, u.performance_direction) for u in turns] == [
        ("ここで待つの？", "不安を抑えて"),
        ("あなたも来るのね。", "ほっとして"),
    ]
    assert [u.source_line for u in turns] == [5, 7]


def test_narrator_delivery_is_ephemeral_and_narrator_only():
    data = {
        "source_fountain": "INT. ROOM - DAY #1#\n\n@Narrator\n(urgent)\nHello.\n\n@MINA\nWait.\n",
        "voice_assignments": [
            {"speaker": "Narrator", "voice_id": "voices/synthetic-narrator"},
            {"speaker": "MINA", "voice_id": "voices/synthetic-mina"},
        ],
    }
    request = PlaybackStartRequest.model_validate({"action": "start", "narrator_style": " calm "})
    assert request.narrator_style == "calm"
    plan = build_playback_plan(data, narrator_style=request.narrator_style)
    assert plan.utterances[0].performance_direction == "calm"
    assert "urgent" in plan.utterances[1].performance_direction
    assert "overrides" in plan.utterances[1].performance_direction
    assert plan.utterances[2].performance_direction == ""
    assert "narrator_style" not in data
    assert build_playback_plan(data).utterances[0].performance_direction == ""


@pytest.mark.parametrize("value", [5, [], {}, "x" * 501])
def test_invalid_narrator_delivery(value):
    with pytest.raises(ValueError):
        PlaybackStartRequest.model_validate({"action": "start", "narrator_style": value})


@pytest.mark.parametrize("failure", ["target", "offset", "style", "schema", "unknown"])
def test_invalid_scene_review_is_skipped_without_losing_other_scene_edits(failure, caplog):
    source = (
        "INT. FIRST - DAY #6#\n\n@MINA\nAlpha. Beta.\n\n"
        "INT. SECOND - DAY #7#\n\n@MINA\n(urgent)\nHello.<short pause> World.\n\n"
        "INT. THIRD - DAY #8#\n\n@MINA\nGoodbye.\n"
    )
    valid_edits = [
        TurnPerformance(scene_number=number, utterance_index=0, split_offsets=[], styles=["calm"], insertions=[])
        for number in (6, 8)
    ]

    class Client(FakePerformanceClient):
        def review_scene_performance(self, number, utterances, context, **kwargs):
            self.scenes.append(number)
            if number != 7:
                return PerformanceReviewResult(edits=[valid_edits[0 if number == 6 else 1]])
            payload = {
                "scene_number": 7, "utterance_index": 0, "split_offsets": [],
                "styles": ["urgent"], "insertions": [],
            }
            if failure == "target":
                payload["utterance_index"] = 999
            elif failure == "offset":
                payload.update(split_offsets=[1], styles=["urgent", "calm"])
            elif failure == "style":
                payload["styles"] = ["PRIVATE_STYLE\n@EVIL"]
            elif failure == "schema":
                payload["insertions"] = [{"offset": 0, "tag": "PRIVATE_UNSUPPORTED_TAG"}]
            else:
                raise ValueError("PRIVATE_PROVIDER_ERROR")
            return PerformanceReviewResult.model_validate({"edits": [payload]})

    client = Client()
    progress = []
    result = PerformanceReviewService(client, PerformanceReviewConfig(max_attempts=5)).review_performance(
        source, SimpleNamespace(metadata={}), source_cards=(), deadline=monotonic() + 10,
        ensure_not_cancelled=lambda: None, on_progress=progress.append, preserve_existing_directions=False,
    )
    assert result == apply_performance_review(source, valid_edits)
    assert client.scenes == [6, 7, 7, 8]
    assert progress == [1, 2, 3]
    assert "(urgent)\nHello.<short pause> World." in result
    assert "reason=scene_edits_skipped" in caplog.text
    assert "PRIVATE_" not in caplog.text
    assert "Hello." not in caplog.text


def test_successful_scene_review_retry_is_applied(caplog):
    source = "INT. ROOM - DAY #7#\n\n@MINA\nHello.\n"

    class Client(FakePerformanceClient):
        def review_scene_performance(self, number, utterances, context, **kwargs):
            self.scenes.append(number)
            if len(self.scenes) == 1:
                raise ValueError("PRIVATE_REJECTED_RESPONSE")
            return PerformanceReviewResult(edits=[
                TurnPerformance(
                    scene_number=7, utterance_index=0, split_offsets=[],
                    styles=["calm"], insertions=[],
                ),
            ])

    client = Client()
    result = PerformanceReviewService(client, PerformanceReviewConfig()).review_performance(
        source, SimpleNamespace(metadata={}), source_cards=(), deadline=monotonic() + 10,
        ensure_not_cancelled=lambda: None, on_progress=lambda _: None, preserve_existing_directions=False,
    )
    assert "(calm)\nHello." in result
    assert client.scenes == [7, 7]
    assert "scene_edits_skipped" not in caplog.text
    assert "PRIVATE_" not in caplog.text


@pytest.mark.parametrize("failure", [RuntimeError("cancelled"), TimeoutError("PRIVATE_TRANSPORT")])
def test_scene_review_does_not_skip_cancellation_or_transport_failures(failure):
    class Client(FakePerformanceClient):
        def review_scene_performance(self, *args, **kwargs):
            raise failure

    with pytest.raises(type(failure), match=str(failure)):
        PerformanceReviewService(Client(), PerformanceReviewConfig()).review_performance(
            "INT. ROOM - DAY #7#\n\n@MINA\nHello.\n", SimpleNamespace(metadata={}),
            source_cards=(), deadline=monotonic() + 10, ensure_not_cancelled=lambda: None,
            on_progress=lambda _: pytest.fail("failed review advanced progress"),
            preserve_existing_directions=False,
        )


@pytest.mark.parametrize("stop", ["cancelled", "deadline"])
def test_last_invalid_response_checks_stop_before_skipping(stop, monkeypatch, caplog):
    state = {"calls": 0}
    monkeypatch.setattr("narravant.services.performance_review.monotonic", lambda: int(state["calls"] == 2))

    class Client(FakePerformanceClient):
        def review_scene_performance(self, *args, **kwargs):
            state["calls"] += 1
            raise ValueError("PRIVATE_INVALID_RESPONSE")

    def check():
        if stop == "cancelled" and state["calls"] == 2:
            raise RuntimeError("cancelled")

    expected = RuntimeError if stop == "cancelled" else NarrativeAdaptationError
    with pytest.raises(expected, match="cancelled" if stop == "cancelled" else "ADAPTATION_VERIFICATION_FAILED"):
        PerformanceReviewService(Client(), PerformanceReviewConfig()).review_performance(
            "INT. ROOM - DAY #7#\n\n@MINA\nHello.\n", SimpleNamespace(metadata={}),
            source_cards=(), deadline=1, ensure_not_cancelled=check,
            on_progress=lambda _: pytest.fail("stopped review advanced progress"),
            preserve_existing_directions=False,
        )
    assert state["calls"] == 2
    assert "scene_edits_skipped" not in caplog.text
    assert "PRIVATE_" not in caplog.text


@pytest.mark.parametrize(("language", "wrong", "right"), [
    ("en", "驚いて", "with surprise"),
    ("ja", "quietly", "静かに"),
])
def test_review_retries_mismatched_style_in_source_language(language, wrong, right):
    class Client(FakePerformanceClient):
        def review_scene_performance(self, number, utterances, context, **kwargs):
            self.scenes.append(kwargs)
            return PerformanceReviewResult(edits=[TurnPerformance(
                scene_number=number, utterance_index=0, split_offsets=[],
                styles=[wrong if len(self.scenes) == 1 else right], insertions=[],
            )])

    client = Client()
    source = "INT. ROOM - DAY #1#\n\n@MINA\n" + ("Look!" if language == "en" else "見て！")
    result = PerformanceReviewService(client, PerformanceReviewConfig()).review_performance(
        source, SimpleNamespace(metadata={}), source_cards=(), deadline=monotonic() + 10,
        ensure_not_cancelled=lambda: None, on_progress=lambda _: None,
        preserve_existing_directions=True, source_language=language,
    )
    assert all(scene["source_language"] == language for scene in client.scenes)
    assert client.scenes[1]["retry_reason"] == "performance_style_language"
    assert FountainParser.parse(result).all_utterances()[0].performance_direction == right


def test_mismatched_review_exhaustion_keeps_spoken_text_and_original_direction():
    class Client(FakePerformanceClient):
        def review_scene_performance(self, number, utterances, context, **kwargs):
            self.scenes.append(kwargs)
            return PerformanceReviewResult(edits=[TurnPerformance(
                scene_number=number, utterance_index=1, split_offsets=[],
                styles=["驚いて"], insertions=[],
            )])

    source = "INT. ROOM - DAY #1#\n\n@MINA\n(静かに)\nWait.\n\n@MAX\nI am here."
    client = Client()
    result = PerformanceReviewService(client, PerformanceReviewConfig(max_attempts=2)).review_performance(
        source, SimpleNamespace(metadata={}), source_cards=(), deadline=monotonic() + 10,
        ensure_not_cancelled=lambda: None, on_progress=lambda _: None,
        preserve_existing_directions=True, source_language="en",
    )
    assert len(client.scenes) == 2
    assert result == source


def test_pdf_without_original_text_cannot_prove_a_direction_is_new():
    from narravant.services.performance_review import remove_mismatched_generated_directions

    script = "INT. ROOM #1#\n\n@MAYA\n(小声で)\nWelcome."
    assert remove_mismatched_generated_directions(script, None, "en") == script
