"""Synthetic tests for in-memory narrative adaptation, PDF windowing, and causal DAG."""

from __future__ import annotations

import logging
from collections import defaultdict
from collections.abc import Sequence
from io import BytesIO
from threading import Event
from unittest.mock import patch

import pytest
from pypdf import PageObject, PdfReader, PdfWriter

from narravant.core.content_language import ContentLanguageMismatch
from narravant.core.generated_fountain import GeneratedFountainCueError
from narravant.services.narrative_adaptation import (
    AdaptationResult,
    CausalEdge,
    CausalPlotGraph,
    CharacterKnowledge,
    GeneratedSceneStructureError,
    MergedPdfReaderData,
    NarrativeAdaptationConfig,
    NarrativeAdaptationError,
    NarrativeAdaptationService,
    NarrativeAdaptationTimeout,
    NarrativePlan,
    PdfPageWindow,
    PdfWindowClassification,
    PdfWindowKind,
    PlannedScene,
    QualityIssue,
    ReaderCandidateEvent,
    ReaderWindowResult,
    SceneContext,
    SourceAnchor,
    SourceContext,
    SourceKind,
    SourceTurningPoint,
    SourceUnit,
    StoryEvent,
    StoryPlan,
    TextSourceClassification,
    aggregate_pdf_classifications,
    build_causal_dag,
    merge_pdf_reader_candidates,
    split_pdf_windows,
)


def _create_synthetic_pdf(page_count: int) -> bytes:
    writer = PdfWriter()
    for _ in range(page_count):
        writer.add_page(PageObject.create_blank_page(width=100, height=100))
    buffer = BytesIO()
    writer.write(buffer)
    return buffer.getvalue()


def test_split_pdf_windows_creates_correct_windows_without_extracting_text() -> None:
    pdf_bytes = _create_synthetic_pdf(3)

    with patch.object(
        PageObject,
        "extract_text",
        side_effect=AssertionError("extract_text must not be called"),
    ):
        windows_no_overlap = split_pdf_windows(pdf_bytes, page_window=2, overlap=0)
        windows_with_overlap = split_pdf_windows(pdf_bytes, page_window=2, overlap=1)

    assert [(w.start_page, w.end_page) for w in windows_no_overlap] == [(1, 2), (3, 3)]
    assert all(w.pdf_bytes.startswith(b"%PDF-") for w in windows_no_overlap)

    assert [(w.start_page, w.end_page) for w in windows_with_overlap] == [
        (1, 2),
        (2, 3),
    ]
    assert all(w.pdf_bytes.startswith(b"%PDF-") for w in windows_with_overlap)


def test_aggregate_pdf_classifications_applies_screenplay_first_and_handles_inconclusive() -> None:
    w1 = PdfPageWindow(start_page=1, end_page=2, pdf_bytes=b"%PDF-stub1")
    w2 = PdfPageWindow(start_page=3, end_page=4, pdf_bytes=b"%PDF-stub2")
    w3 = PdfPageWindow(start_page=5, end_page=6, pdf_bytes=b"%PDF-stub3")

    cover = PdfWindowClassification(source_language="ja", window=w1, kind=PdfWindowKind.NO_STORY_CONTENT)
    narrative = PdfWindowClassification(source_language="ja", window=w2, kind=PdfWindowKind.NARRATIVE_PROSE)
    screenplay = PdfWindowClassification(source_language="ja", window=w3, kind=PdfWindowKind.SCREENPLAY_EVIDENCE)
    inconclusive = PdfWindowClassification(source_language="ja", window=w2, kind=PdfWindowKind.INCONCLUSIVE)

    # 1. Screenplay-First: even a single screenplay evidence makes the whole doc SCREENPLAY
    assert aggregate_pdf_classifications([cover, narrative, screenplay]) == SourceKind.SCREENPLAY

    # 2. Pure prose: cover + narrative -> NARRATIVE_PROSE
    assert aggregate_pdf_classifications([cover, narrative]) == SourceKind.NARRATIVE_PROSE

    # 3. Inconclusive window causes failure
    with pytest.raises(NarrativeAdaptationError, match="SOURCE_CLASSIFICATION_INCONCLUSIVE"):
        aggregate_pdf_classifications([narrative, inconclusive])

    # 4. No story content alone causes failure
    with pytest.raises(NarrativeAdaptationError, match="SOURCE_CLASSIFICATION_INCONCLUSIVE"):
        aggregate_pdf_classifications([cover, cover])


def test_merge_pdf_reader_candidates_overlap_deduplication_and_window_ownership() -> None:
    w1 = PdfPageWindow(start_page=1, end_page=6, pdf_bytes=b"%PDF-1-6")
    w2 = PdfPageWindow(start_page=6, end_page=11, pdf_bytes=b"%PDF-6-11")

    e_page6_w1 = ReaderCandidateEvent(
        summary="主人公が 鍵を発見する。",
        source_anchor=SourceAnchor.pdf(start_page=6, end_page=6),
    )
    # Same event from the overlapping window, with whitespace differences.
    e_page6_w2_duplicate = ReaderCandidateEvent(
        summary="主人公が  鍵を発見する。 ",
        source_anchor=SourceAnchor.pdf(start_page=6, end_page=6),
    )
    # The same concise summary can describe a different event when its evidence differs.
    e_page6_w2_distinct = ReaderCandidateEvent(
        summary="主人公が 鍵を発見する。",
        source_anchor=SourceAnchor.pdf(start_page=6, end_page=6),
        character_states={"主人公": "鍵を隠す"},
    )
    e_page6_7_w2 = ReaderCandidateEvent(
        summary="部屋を出る",
        source_anchor=SourceAnchor.pdf(start_page=6, end_page=7),
    )

    r1 = ReaderWindowResult(window=w1, candidate_events=[e_page6_w1])
    r2 = ReaderWindowResult(
        window=w2,
        candidate_events=[e_page6_w2_duplicate, e_page6_w2_distinct, e_page6_7_w2],
    )

    merged: MergedPdfReaderData = merge_pdf_reader_candidates([r1, r2])

    assert len(merged.events) == 3
    p6_events = [
        event
        for event in merged.events
        if event.source_anchor.start_page == 6 and event.source_anchor.end_page == 6
    ]
    assert len(p6_events) == 2
    assert {event.character_states.get("主人公") for event in p6_events} == {None, "鍵を隠す"}

    p6_7_events = [
        event
        for event in merged.events
        if event.source_anchor.start_page == 6 and event.source_anchor.end_page == 7
    ]
    assert len(p6_7_events) == 1
    assert all(event.event_id.startswith("ev_") for event in merged.events)


def test_build_causal_dag_drops_weakest_cycle_edge() -> None:
    # 4 events: e1 (start 0), e2 (start 100), e3 (start 200), e4 (start 300)
    e1 = StoryEvent(event_id="e1", summary="Event 1", source_anchor=SourceAnchor.text(0, 50))
    e2 = StoryEvent(event_id="e2", summary="Event 2", source_anchor=SourceAnchor.text(100, 150))
    e3 = StoryEvent(event_id="e3", summary="Event 3", source_anchor=SourceAnchor.text(200, 250))
    e4 = StoryEvent(event_id="e4", summary="Event 4", source_anchor=SourceAnchor.text(300, 350))
    events = [e1, e2, e3, e4]

    # Edges:
    # e1 -> e2 (high)
    # e2 -> e3 (high)
    # e3 -> e1 (low: forms cycle e1 -> e2 -> e3 -> e1, should be dropped)
    # e2 -> e4 (medium)
    edge_1_2 = CausalEdge(from_node_id="e1", to_node_id="e2", strength="high")
    edge_2_3 = CausalEdge(from_node_id="e2", to_node_id="e3", strength="high")
    edge_3_1 = CausalEdge(from_node_id="e3", to_node_id="e1", strength="low")
    edge_2_4 = CausalEdge(from_node_id="e2", to_node_id="e4", strength="medium")
    candidate_edges = [edge_3_1, edge_1_2, edge_2_3, edge_2_4]

    dag: CausalPlotGraph = build_causal_dag(events, candidate_edges)

    # edge_3_1 must be removed to break the cycle
    assert edge_3_1 not in dag.edges
    assert edge_1_2 in dag.edges
    assert edge_2_3 in dag.edges
    assert edge_2_4 in dag.edges


class FakeNarrativeClient:
    def __init__(self) -> None:
        self.verify_results: dict[int, list[tuple[bool, str | None]]] = {}
        self.issue_batches: dict[int, list[list[str]]] = {}
        self.invalid_verification_reference = False
        self.revision_requests: list[tuple[int, str, tuple[QualityIssue, ...], SceneContext, StoryPlan]] = []
        self.write_counts: dict[int, int] = defaultdict(int)
        self.verified_scenes: list[int] = []
        self.verified_analysis_contexts: list[dict[str, object]] = []
        self.read_languages: list[str] = []
        self.read_windows = []
        self.plan_policies = []
        self.verification_policies = []
        self.revision_policies = []
        self.duration_feedback = []
        self.plan_languages: list[str] = []
        self.write_languages: list[str] = []
        self.written_contexts: dict[int, object] = {}
        self.invalid_source_unit_reference = False

    def classify_text_source(self, text: str, on_progress=None, deadline=None) -> TextSourceClassification:
        if on_progress:
            on_progress(42)
        return TextSourceClassification(
            source_language="ja", source_type=SourceKind.NARRATIVE_PROSE, source_title="合成題名",
        )

    def classify_pdf_window(self, window: PdfPageWindow, on_progress=None, deadline=None) -> PdfWindowClassification:
        if on_progress:
            on_progress(42)
        return PdfWindowClassification(source_language="ja", window=window, kind=PdfWindowKind.NARRATIVE_PROSE)

    def read_text_window(
        self,
        text_window: str,
        source_anchor: SourceAnchor,
        on_progress=None,
        deadline=None,
        *,
        source_language="und",
        source_format="prose",
    ) -> list[ReaderCandidateEvent]:
        self.read_windows.append((text_window, source_anchor, source_format))
        self.read_languages.append(source_language)
        start = source_anchor.start
        end = source_anchor.end
        middle = start + (end - start) // 2
        first_anchor = SourceAnchor.text(start, middle) if middle > start else SourceAnchor.text(start, end)
        second_anchor = SourceAnchor.text(middle, end) if middle < end else first_anchor
        return [
            ReaderCandidateEvent(
                summary="アリスが庭を歩く",
                source_anchor=first_anchor,
                character_states={"アリス": "庭を歩き、周囲に興味を示す"},
                knowledge_changes={"アリス": "庭にいる"},
            ),
            ReaderCandidateEvent(
                summary="ウサギが走る",
                source_anchor=second_anchor,
                character_states={"ウサギ": "急いで走る"},
                relationship_changes={"アリス": "ウサギに関心を持ち始める"},
            ),
        ]

    def read_pdf_window(
        self, window: PdfPageWindow, on_progress=None, deadline=None, *, source_language,
    ) -> ReaderWindowResult:
        page_anchor = SourceAnchor.pdf(window.start_page, window.start_page)
        return ReaderWindowResult(
            window=window,
            candidate_events=[
                ReaderCandidateEvent(
                    summary="アリスが庭を歩く",
                    source_anchor=page_anchor,
                    character_states={"アリス": "庭を歩き、周囲に興味を示す"},
                ),
                ReaderCandidateEvent(
                    summary="ウサギが走る",
                    source_anchor=page_anchor,
                    character_states={"ウサギ": "急いで走る"},
                ),
            ],
            candidate_source_units=[
                SourceUnit(
                    unit_id=f"su_p{window.start_page}_{window.end_page}",
                    source_anchor=SourceAnchor.pdf(window.start_page, window.end_page),
                )
            ],
        )

    def build_causal_edges(self, events: Sequence[StoryEvent], on_progress=None, deadline=None) -> list[CausalEdge]:
        if len(events) >= 2:
            return [
                CausalEdge(
                    from_node_id=events[0].event_id,
                    to_node_id=events[1].event_id,
                    strength="high",
                )
            ]
        return []

    def plan_scenes(
        self,
        dag: CausalPlotGraph,
        source_context: SourceContext,
        character_knowledge: Sequence[CharacterKnowledge],
        on_progress=None,
        deadline=None,
        *,
        source_language="und",
        generation_policy=None,
    ) -> NarrativePlan:
        self.plan_policies.append(generation_policy)
        self.plan_languages.append(source_language)
        first_event = dag.events[0]
        turning_points = [
            SourceTurningPoint(
                tp_number=1,
                label="Opportunity",
                availability="identified",
                event_ids=[first_event.event_id],
                evidence=[first_event.source_anchor],
                change="アリスが物語の出来事へ関わる機会を得る。",
            )
        ] + [
            SourceTurningPoint(
                tp_number=tp_number,
                label=label,
                availability="not_applicable",
                reason="この短い合成原作には独立した該当イベントがありません。",
            )
            for tp_number, label in [
                (2, "Change of Plans"),
                (3, "Point of No Return"),
                (4, "Major Setback"),
                (5, "Climax"),
            ]
        ]
        story_plan = StoryPlan(
            turning_points=turning_points,
            important_event_ids=[event.event_id for event in dag.events],
            character_motivations={"アリス": "周囲を知りたい", "ウサギ": "急いでいる"},
            central_theme="好奇心から始まる冒険",
            intended_outcome="アリスが未知の世界へ進む。",
            presentation_order_event_ids=[event.event_id for event in dag.events],
        )
        return NarrativePlan(
            story_plan=story_plan,
            character_knowledge=list(character_knowledge),
            planned_scenes=[
                PlannedScene(
                    scene_number=1,
                    heading="EXT. GARDEN - DAY #1#",
                    source_unit_ids=["su_missing" if self.invalid_source_unit_reference else "su_0001"],
                    retained_event_ids=[dag.events[0].event_id],
                    purpose="日常の提示",
                    characters=["アリス"],
                    causal_notes="始まり",
                ),
                PlannedScene(
                    scene_number=2,
                    heading="EXT. PATH - DAY #2#",
                    source_unit_ids=["su_missing" if self.invalid_source_unit_reference else "su_0001"],
                    retained_event_ids=[dag.events[1].event_id],
                    purpose="事件発生",
                    characters=["アリス", "ウサギ"],
                    causal_notes="追いかける",
                    dependency_scene_numbers=[1],
                ),
                PlannedScene(
                    scene_number=3,
                    heading="INT. RABBIT HOLE - DAY #3#",
                    source_unit_ids=["su_missing" if self.invalid_source_unit_reference else "su_0001"],
                    retained_event_ids=[dag.events[1].event_id],
                    purpose="落下",
                    characters=["アリス"],
                    causal_notes="穴へ落ちる",
                    dependency_scene_numbers=[2],
                ),
            ],
        )

    def write_scene(
        self,
        scene_plan: PlannedScene,
        scene_context: SceneContext,
        on_progress=None,
        deadline=None,
        *,
        source_language="und",
    ) -> str:
        self.write_languages.append(source_language)
        self.written_contexts[scene_plan.scene_number] = scene_context
        self.write_counts[scene_plan.scene_number] += 1
        if source_language == "ja":
            return (
                f"{scene_plan.heading}\n\n"
                f"シーン{scene_plan.scene_number}の描写です（v{self.write_counts[scene_plan.scene_number]}）。\n"
            )
        return (
            f"{scene_plan.heading}\n\n"
            f"Action for scene {scene_plan.scene_number} (v{self.write_counts[scene_plan.scene_number]}).\n"
        )

    def _make_quality_issue(
        self,
        scene_plan: PlannedScene,
        scene_context: SceneContext,
        description: str,
    ) -> QualityIssue:
        event_ids = (
            ["unknown-event"] if self.invalid_verification_reference else scene_plan.retained_event_ids[:1]
        )
        source_anchors = [
            scene_context.source_material[0].source_anchor
        ] if scene_context.source_material else []
        return QualityIssue(
            scene_number=scene_plan.scene_number,
            issue_type="event_omission",
            severity="major",
            event_ids=event_ids,
            source_anchors=source_anchors,
            preservation_condition="Keep the planned event and its source meaning.",
            description=description,
            revision_direction="Restore the missing event locally.",
        )

    def verify_scene(
        self,
        scene_plan: PlannedScene,
        scene_text: str,
        *,
        scene_context: SceneContext,
        story_plan: StoryPlan,
        analysis_context: dict[str, object] | None = None,
        on_progress=None,
        deadline=None,
        generation_policy=None,
    ) -> list[QualityIssue]:
        self.verification_policies.append(generation_policy)
        self.verified_scenes.append(scene_plan.scene_number)
        self.verified_analysis_contexts.append(analysis_context or {})
        batches = self.issue_batches.get(scene_plan.scene_number)
        if batches:
            descriptions = batches.pop(0)
            return [
                self._make_quality_issue(scene_plan, scene_context, description)
                for description in descriptions
            ]
        results = self.verify_results.get(scene_plan.scene_number)
        if results:
            passed, reason = results.pop(0)
            if not passed:
                return [self._make_quality_issue(scene_plan, scene_context, reason or "Synthetic issue")]
        return []

    def revise_scene(
        self,
        scene_plan: PlannedScene,
        scene_context: SceneContext,
        scene_text: str,
        issues: Sequence[QualityIssue],
        story_plan: StoryPlan,
        *,
        analysis_context: dict[str, object] | None = None,
        on_progress=None,
        deadline=None,
        source_language="und",
        generation_policy=None,
        duration_feedback=None,
    ) -> str:
        self.revision_policies.append(generation_policy)
        self.duration_feedback.append(duration_feedback)
        self.verified_analysis_contexts.append(analysis_context or {})
        self.revision_requests.append(
            (scene_plan.scene_number, scene_text, tuple(issues), scene_context, story_plan)
        )
        return self.write_scene(
            scene_plan,
            scene_context,
            deadline=deadline,
            source_language=source_language,
        )

    def normalize_screenplay_text(
        self, text: str, on_progress=None, deadline=None, *, source_language="und"
    ) -> str:
        return text

    def normalize_screenplay_pdf(self, source_pdf: bytes, on_progress=None, deadline=None) -> str:
        return "Title: PDF Screenplay\n\nINT. ROOM - DAY #1#\n\nAction.\n"


def _make_test_config() -> NarrativeAdaptationConfig:
    return NarrativeAdaptationConfig(
        text_reader_source_unit_max_characters=1000,
        text_reader_source_unit_overlap_characters=100,
        pdf_classifier_page_window=8,
        pdf_reader_page_window=6,
        pdf_reader_page_overlap=1,
        reader_refinement_max_attempts=2,
        scene_regeneration_max_attempts=2,
        classification_max_output_tokens=2048,
        reader_max_output_tokens=8192,
        planning_max_output_tokens=16384,
        scene_writing_max_output_tokens=16384,
        verification_max_output_tokens=4096,
    )


def _verify_adaptation(service: NarrativeAdaptationService, result: AdaptationResult) -> AdaptationResult:
    return service.verify_after_analysis(
        result,
        {"metadata": {"title": "Synthetic analysis"}},
        ensure_not_cancelled=lambda: None,
    )


@pytest.mark.parametrize("allow_revision", [True, False])
def test_scene_verification_overlaps_requests_and_applies_results_in_scene_order(allow_revision):
    client = FakeNarrativeClient()
    config = _make_test_config().model_copy(update={"parallel_verification_scenes": 2})
    service = NarrativeAdaptationService(client, config)
    adaptation = service.adapt_text("合成小説")
    verify = client.verify_scene
    second_finished = Event()
    progress = []

    def verify_out_of_order(plan, text, **kwargs):
        previous = kwargs["scene_context"].related_previous_scenes
        assert all(adaptation.scene_fountains[number] == draft for number, draft in previous)
        if plan.scene_number == 1:
            assert second_finished.wait(2), "Scene 2 did not run concurrently with scene 1"
        if plan.scene_number == 3:
            assert client.verified_scenes == [2, 1]
        result = verify(plan, text, **kwargs)
        if plan.scene_number == 2:
            second_finished.set()
        return result

    client.verify_scene = verify_out_of_order
    result = service.verify_after_analysis(
        adaptation, {}, on_progress=lambda *args: progress.append(args), allow_revision=allow_revision,
    )

    assert client.verified_scenes == [2, 1, 3]
    assert progress == [("verifying", 33), ("verifying", 66), ("verifying", 100)]
    assert result.fountain == adaptation.fountain


@pytest.mark.parametrize("error", [RuntimeError("cancelled"), ConnectionError("synthetic network failure")])
def test_parallel_verification_stops_before_the_next_batch(error):
    client = FakeNarrativeClient()
    config = _make_test_config().model_copy(update={"parallel_verification_scenes": 2})
    service = NarrativeAdaptationService(client, config)
    adaptation = service.adapt_text("合成小説")
    cancelled = Event()
    progress = []

    def ensure_not_cancelled():
        if cancelled.is_set():
            raise error

    def verify(plan, text, *, on_progress=None, **kwargs):
        assert plan.scene_number in (1, 2)
        if plan.scene_number == 2:
            if isinstance(error, ConnectionError):
                raise error
            cancelled.set()
            if on_progress:
                on_progress(1)
        return []

    client.verify_scene = verify
    with pytest.raises(type(error)) as caught:
        service.verify_after_analysis(
            adaptation, {}, ensure_not_cancelled=ensure_not_cancelled,
            on_progress=lambda *args: progress.append(args),
        )
    assert caught.value is error
    assert progress == []
    assert client.revision_requests == []


def test_parallel_verification_does_not_start_after_the_processing_deadline():
    client = FakeNarrativeClient()
    config = _make_test_config().model_copy(update={"parallel_verification_scenes": 2})
    service = NarrativeAdaptationService(client, config)
    adaptation = service.adapt_text("合成小説")

    with pytest.raises(NarrativeAdaptationTimeout):
        service.verify_after_analysis(adaptation, {}, deadline=0.0)

    assert client.verified_scenes == []


def test_text_reader_skips_explicit_non_story_window_but_preserves_story() -> None:
    client = FakeNarrativeClient()
    original_reader = client.read_text_window
    config = _make_test_config().model_copy(
        update={
            "text_reader_source_unit_max_characters": 30,
            "text_reader_source_unit_overlap_characters": 0,
        }
    )
    source = "アリスが庭を歩き、ウサギを追いかける。".ljust(30) + "発行日・出版社・底本情報"
    calls = []

    def read(text, anchor, **kwargs):
        calls.append(anchor.start)
        return original_reader(text, anchor, **kwargs) if anchor.start == 0 else None

    client.read_text_window = read
    result = NarrativeAdaptationService(client, config).adapt_text(source)
    assert result.fountain
    assert calls == [0, 30]


@pytest.mark.parametrize("response", [None, []])
def test_text_reader_rejects_document_without_any_events(response) -> None:
    client = FakeNarrativeClient()
    client.read_text_window = lambda *args, **kwargs: response
    with pytest.raises(NarrativeAdaptationError) as exc:
        NarrativeAdaptationService(client, _make_test_config()).adapt_text("合成データ")
    assert exc.value.code == "ADAPTATION_VERIFICATION_FAILED"


def test_text_reader_rejects_invalid_anchor_after_bounded_retries(caplog) -> None:
    client = FakeNarrativeClient()
    calls = []

    def read(text, anchor, **kwargs):
        calls.append(anchor.start)
        return [ReaderCandidateEvent(summary="出来事", source_anchor=SourceAnchor.text(0, 999))]

    client.read_text_window = read
    with pytest.raises(NarrativeAdaptationError) as exc:
        NarrativeAdaptationService(client, _make_test_config()).adapt_text("合成原稿")
    assert exc.value.code == "ADAPTATION_VERIFICATION_FAILED"
    assert calls == [0, 0]
    assert "invalid_event_anchor_or_summary" in caplog.text
    assert "合成原稿" not in caplog.text


@pytest.mark.parametrize("max_attempts", [1, 2, 3])
def test_reader_max_attempts_includes_initial_read(max_attempts) -> None:
    client = FakeNarrativeClient()
    calls = []

    def read(text, anchor, **kwargs):
        calls.append(anchor.start)
        return [ReaderCandidateEvent(summary="出来事", source_anchor=SourceAnchor.text(0, 999))]

    client.read_text_window = read
    config = _make_test_config().model_copy(update={"reader_refinement_max_attempts": max_attempts})

    with pytest.raises(NarrativeAdaptationError):
        NarrativeAdaptationService(client, config).adapt_text("合成原稿")

    assert len(calls) == max_attempts


def test_text_reader_unexplained_empty_response_retries_and_keeps_story() -> None:
    client = FakeNarrativeClient()
    original_reader = client.read_text_window
    calls = []

    def read(text, anchor, **kwargs):
        calls.append(anchor.start)
        return [] if len(calls) == 1 else original_reader(text, anchor, **kwargs)

    client.read_text_window = read
    result = NarrativeAdaptationService(client, _make_test_config()).adapt_text("アリスはウサギを追う。")
    assert result.fountain
    assert calls == [0, 0]


def test_narrative_adaptation_service_adapts_text_prose_successfully() -> None:
    client = FakeNarrativeClient()
    config = _make_test_config()
    service = NarrativeAdaptationService(client, config)

    phases_reported: list[str] = []

    def on_progress(phase: str, _count: int) -> None:
        phases_reported.append(phase)

    result = service.adapt_text(
        "原作小説の長いテキストです。",
        on_progress=on_progress,
        ensure_not_cancelled=lambda: None,
    )

    assert "EXT. GARDEN - DAY #1#" in result.fountain
    assert "EXT. PATH - DAY #2#" in result.fountain
    assert "INT. RABBIT HOLE - DAY #3#" in result.fountain
    assert result.story_plan is not None
    assert len(result.story_plan.turning_points) == 5
    assert sum(point.availability == "not_applicable" for point in result.story_plan.turning_points) == 4
    assert len(result.planned_scenes) == 3
    alice = next(item for item in result.character_knowledge if item.character_name == "アリス")
    assert alice.knowledge_by_event
    assert alice.relationship_by_event
    assert "reading" in phases_reported
    assert "building_plot_graph" in phases_reported
    assert "planning" in phases_reported
    assert "writing" in phases_reported
    service.verify_after_analysis(
        result,
        {"metadata": {"title": "Synthetic analysis"}},
        on_progress=on_progress,
        ensure_not_cancelled=lambda: None,
    )
    assert "verifying" in phases_reported


def test_adapt_text_returns_resolved_source_context_in_internal_result() -> None:
    source_text = "原作小説の長いテキストです。"
    result = NarrativeAdaptationService(FakeNarrativeClient(), _make_test_config()).adapt_text(
        source_text,
        ensure_not_cancelled=lambda: None,
    )

    assert result.fountain.startswith("EXT. GARDEN - DAY #1#")
    assert result.source_context.source_text == source_text
    assert result.scene_contexts[1].source_material[0].content == source_text


def test_scene_writer_receives_resolved_original_source_material() -> None:
    source_text = "原文本文: ミナは青い鍵を古い歌集の後ろに隠した。"
    client = FakeNarrativeClient()

    NarrativeAdaptationService(client, _make_test_config()).adapt_text(
        source_text,
        ensure_not_cancelled=lambda: None,
    )

    context = client.written_contexts[1]
    assert isinstance(context, SceneContext)
    assert context.source_material[0].content == source_text


def test_scene_writer_receives_original_and_transitive_long_distance_context() -> None:
    source_text = "原作本文では青い鍵に三本の刻みがある。"
    client = FakeNarrativeClient()
    plan_scenes = client.plan_scenes
    write_scene = client.write_scene

    def plan_with_five_scenes(*args, **kwargs):
        narrative_plan = plan_scenes(*args, **kwargs)
        event_id = args[0].events[1].event_id
        narrative_plan.planned_scenes.extend(
            [
                PlannedScene(
                    scene_number=4,
                    heading="INT. ARCHIVE - DAY #4#",
                    source_unit_ids=["su_0001"],
                    retained_event_ids=[event_id],
                    purpose="手掛かりを保つ。",
                    characters=["アリス"],
                    causal_notes="前の発見を保持する。",
                    dependency_scene_numbers=[3],
                ),
                PlannedScene(
                    scene_number=5,
                    heading="INT. TOWER - NIGHT #5#",
                    source_unit_ids=["su_0001"],
                    retained_event_ids=[event_id],
                    purpose="古い手掛かりを回収する。",
                    characters=["アリス", "ウサギ"],
                    causal_notes="遠い場面の情報と一致させる。",
                    dependency_scene_numbers=[4],
                ),
            ]
        )
        return narrative_plan

    def write_with_early_clue(plan, context, **kwargs):
        result = write_scene(plan, context, **kwargs)
        if plan.scene_number == 1:
            return f"{plan.heading}\n\n青い鍵の刻みは三本だった。\n"
        return result

    client.plan_scenes = plan_with_five_scenes
    client.write_scene = write_with_early_clue

    NarrativeAdaptationService(client, _make_test_config()).adapt_text(
        source_text,
        ensure_not_cancelled=lambda: None,
    )

    context = client.written_contexts[5]
    assert isinstance(context, SceneContext)
    assert context.source_material[0].content == source_text
    related = dict(context.related_previous_scenes)
    assert "青い鍵の刻みは三本だった。" in related[1]
    assert 4 in related
    alice = next(item for item in client.written_contexts[1].character_knowledge if item.character_name == "アリス")
    assert alice.evidence_event_ids == ["ev_0001"]


def test_narrative_adaptation_rejects_unknown_scene_source_unit() -> None:
    client = FakeNarrativeClient()
    client.invalid_source_unit_reference = True

    with pytest.raises(NarrativeAdaptationError, match="ADAPTATION_VERIFICATION_FAILED"):
        NarrativeAdaptationService(client, _make_test_config()).adapt_text(
            "原作小説の長いテキストです。",
            ensure_not_cancelled=lambda: None,
        )


def test_source_context_resolves_original_pdf_pages_for_a_scene() -> None:
    source_pdf = _create_synthetic_pdf(3)
    result = NarrativeAdaptationService(FakeNarrativeClient(), _make_test_config()).adapt_pdf(
        source_pdf,
        ensure_not_cancelled=lambda: None,
    )

    material = result.scene_contexts[1].source_material[0]
    assert material.source_anchor == SourceAnchor.pdf(1, 3)
    assert isinstance(material.content, bytes)
    assert len(PdfReader(BytesIO(material.content)).pages) == 3


def test_source_context_rejects_out_of_range_source_unit_anchors() -> None:
    with pytest.raises(NarrativeAdaptationError, match="ADAPTATION_VERIFICATION_FAILED"):
        SourceContext.from_text(
            "short",
            [SourceUnit(unit_id="su_0001", source_anchor=SourceAnchor.text(0, 6))],
        )

    with pytest.raises(NarrativeAdaptationError, match="ADAPTATION_VERIFICATION_FAILED"):
        SourceContext.from_pdf(
            _create_synthetic_pdf(3),
            [SourceUnit(unit_id="su_0001", source_anchor=SourceAnchor.pdf(1, 4))],
        )


def test_source_context_rejects_event_outside_scene_source_units() -> None:
    source_context = SourceContext.from_text(
        "0123456789abcdefghij",
        [
            SourceUnit(unit_id="su_0001", source_anchor=SourceAnchor.text(0, 10)),
            SourceUnit(unit_id="su_0002", source_anchor=SourceAnchor.text(10, 20)),
        ],
    )
    event = StoryEvent(
        event_id="ev_0001",
        summary="合成イベント",
        source_anchor=SourceAnchor.text(11, 15),
    )
    plan = PlannedScene(
        scene_number=1,
        heading="INT. ROOM - DAY #1#",
        source_unit_ids=["su_0001"],
        retained_event_ids=["ev_0001"],
        purpose="合成目的",
        characters=["話者"],
        causal_notes="合成因果",
    )

    with pytest.raises(NarrativeAdaptationError, match="ADAPTATION_VERIFICATION_FAILED"):
        source_context.resolve_scene(plan, [event])


def test_narrative_adaptation_rejects_unaccounted_source_events() -> None:
    client = FakeNarrativeClient()
    original_plan = client.plan_scenes

    def drop_last_scene(*args, **kwargs) -> NarrativePlan:
        plan = original_plan(*args, **kwargs)
        return plan.model_copy(update={"planned_scenes": plan.planned_scenes[:1]})

    service = NarrativeAdaptationService(client, _make_test_config())
    with patch.object(client, "plan_scenes", side_effect=drop_last_scene):
        with pytest.raises(NarrativeAdaptationError, match="ADAPTATION_VERIFICATION_FAILED"):
            service.adapt_text("原作小説の長いテキストです。")


def test_narrative_adaptation_rejects_forward_scene_dependencies() -> None:
    client = FakeNarrativeClient()
    original_plan = client.plan_scenes

    def add_forward_dependency(*args, **kwargs) -> NarrativePlan:
        plan = original_plan(*args, **kwargs)
        scenes = list(plan.planned_scenes)
        scenes[0] = scenes[0].model_copy(update={"dependency_scene_numbers": [2]})
        return plan.model_copy(update={"planned_scenes": scenes})

    service = NarrativeAdaptationService(client, _make_test_config())
    with patch.object(client, "plan_scenes", side_effect=add_forward_dependency):
        with pytest.raises(NarrativeAdaptationError, match="ADAPTATION_VERIFICATION_FAILED"):
            service.adapt_text("原作小説の長いテキストです。")


def test_narrative_adaptation_service_retries_rejected_scene_and_reverifies_downstream() -> None:
    client = FakeNarrativeClient()
    # Scene 2 fails first time, passes on retry.
    # Scene 3 depends on scene 2, so after scene 2 is regenerated and passes,
    # scene 3 must be reverified!
    client.verify_results[2] = [(False, "Fountain syntax error"), (True, None)]
    config = _make_test_config()
    service = NarrativeAdaptationService(client, config)

    result = service.adapt_text("原作本文", on_progress=lambda *_: None, ensure_not_cancelled=lambda: None)
    _verify_adaptation(service, result)

    # Scene 2 was written twice
    assert client.write_counts[2] == 2
    # Scene 2 was verified twice
    assert client.verified_scenes.count(2) == 2
    # Scene 3 was verified at least twice (initial pass + downstream re-verification)
    assert client.verified_scenes.count(3) == 2


def test_multiple_quality_issues_share_one_local_revision() -> None:
    client = FakeNarrativeClient()
    client.issue_batches[1] = [["one omitted event", "one motivation mismatch"], []]

    service = NarrativeAdaptationService(client, _make_test_config())
    result = _verify_adaptation(service, service.adapt_text("合成原作"))

    assert len(client.revision_requests) == 1
    scene_number, initial_text, issues, scene_context, story_plan = client.revision_requests[0]
    assert scene_number == 1
    assert "Action for scene 1" in initial_text
    assert len(issues) == 2
    assert scene_context.source_material
    assert story_plan.intended_outcome
    assert client.verified_analysis_contexts[0]["metadata"] == {"title": "Synthetic analysis"}
    assert result.revision_count[1] == 1


@pytest.mark.parametrize("downstream_reverification", [False, True])
def test_minor_issue_after_cue_repair_preserves_scene_without_exceeding_budget(
    downstream_reverification, caplog,
) -> None:
    client = FakeNarrativeClient()
    write = client.write_scene
    verify = client.verify_scene

    def generate(plan, context, **kwargs):
        valid = write(plan, context, **kwargs)
        if plan.scene_number == 2 and client.write_counts[2] == 1:
            return f"{plan.heading}\n\n@アリス\n<breath>\n"
        return valid

    def verify_with_minor_issue(plan, text, **kwargs):
        issues = verify(plan, text, **kwargs)
        if plan.scene_number == 2:
            return [issue.model_copy(update={"severity": "minor"}) for issue in issues]
        return issues

    client.write_scene = generate
    client.verify_scene = verify_with_minor_issue
    if downstream_reverification:
        client.verify_results[1] = [(False, "PRIVATE_UPSTREAM_ISSUE"), (True, None)]
        client.verify_results[2] = [(True, None), (False, "PRIVATE_MINOR_ISSUE")]
    else:
        client.verify_results[2] = [(False, "PRIVATE_MINOR_ISSUE")]
    service = NarrativeAdaptationService(client, _make_test_config())
    caplog.set_level("INFO", logger="narravant.services.narrative_adaptation")
    adaptation = service.adapt_text("合成小説")

    result = _verify_adaptation(service, adaptation)

    assert result.scene_fountains[2] == adaptation.scene_fountains[2]
    assert result.revision_count[2] == 1
    assert client.write_counts[2] == 2
    assert sum(request[0] == 2 for request in client.revision_requests) == 1
    assert client.revision_requests[0][2][0].issue_type == "fountain_invalid"
    assert "reason=missing_speech" in caplog.text
    assert client.verified_scenes.count(2) == (2 if downstream_reverification else 1)
    assert "reason=minor_issues_without_revision_budget" in caplog.text
    assert "scene_number=2" in caplog.text
    assert "PRIVATE_" not in caplog.text


@pytest.mark.parametrize("resolved", [False, True])
def test_two_retries_share_structure_and_content_repairs_before_success_or_failure(resolved) -> None:
    client = FakeNarrativeClient()
    write = client.write_scene

    def generate(plan, context, **kwargs):
        valid = write(plan, context, **kwargs)
        if plan.scene_number == 2 and client.write_counts[2] == 1:
            return f"{plan.heading}\n\n@アリス\n<breath>\n"
        return valid

    client.write_scene = generate
    client.verify_results[2] = [
        (False, "PRIVATE_FIRST_ISSUE"),
        (resolved, None if resolved else "PRIVATE_REMAINING_ISSUE"),
    ]
    config = _make_test_config().model_copy(update={"scene_regeneration_max_attempts": 3})
    service = NarrativeAdaptationService(client, config)
    adaptation = service.adapt_text("合成小説")

    if resolved:
        result = _verify_adaptation(service, adaptation)
        assert result.revision_count[2] == 2
        assert result.scene_fountains[2].endswith("(v3).\n")
    else:
        with pytest.raises(NarrativeAdaptationError) as exc:
            _verify_adaptation(service, adaptation)
        assert exc.value.context == {
            "reason": "major_issues_after_revision",
            "scene_number": 2,
            "revision_count": 2,
            "max_retries": 2,
            "issue_types": ["event_omission"],
        }
        assert "PRIVATE_" not in str(exc.value.context)
    assert client.write_counts[2] == 3
    assert len(client.revision_requests) == 2


@pytest.mark.parametrize("max_attempts", [1, 2, 3])
def test_scene_max_attempts_includes_initial_write_and_reports_retry_budget(max_attempts) -> None:
    client = FakeNarrativeClient()
    client.verify_results[2] = [(False, "PRIVATE_QUALITY_ISSUE")] * (max_attempts + 1)
    config = _make_test_config().model_copy(update={"scene_regeneration_max_attempts": max_attempts})
    service = NarrativeAdaptationService(client, config)
    adaptation = service.adapt_text("合成小説")

    with pytest.raises(NarrativeAdaptationError) as exc:
        _verify_adaptation(service, adaptation)

    assert client.write_counts[2] == max_attempts
    assert exc.value.context["revision_count"] == max_attempts - 1
    assert exc.value.context["max_retries"] == max_attempts - 1


def test_invalid_heading_in_first_content_revision_uses_second_retry() -> None:
    client = FakeNarrativeClient()
    write = client.write_scene

    def generate(plan, context, **kwargs):
        valid = write(plan, context, **kwargs)
        if plan.scene_number == 2 and client.write_counts[2] == 2:
            return "INT. WRONG ROOM - NIGHT #99#\n\nA synthetic scene.\n"
        return valid

    client.write_scene = generate
    client.verify_results[2] = [(False, "PRIVATE_SOURCE_ISSUE"), (True, None)]
    config = _make_test_config().model_copy(update={"scene_regeneration_max_attempts": 3})
    service = NarrativeAdaptationService(client, config)
    result = _verify_adaptation(service, service.adapt_text("合成小説"))

    assert result.revision_count[2] == 2
    assert client.write_counts[2] == 3
    assert "WRONG ROOM" not in result.fountain
    assert result.planned_scenes[1].heading in result.fountain


@pytest.mark.parametrize(
    ("failure_stage", "expected_reason"),
    [
        ("budget", "revision_budget_exhausted"),
        ("after_revision", "major_issues_after_revision"),
        ("final", "major_issues_in_final_verification"),
    ],
)
def test_major_issue_rejection_logs_safe_reason_and_scene(failure_stage, expected_reason, caplog) -> None:
    client = FakeNarrativeClient()
    client.verify_results[2] = [(False, "PRIVATE_QUALITY_DESCRIPTION"), (False, "PRIVATE_QUALITY_DESCRIPTION")]
    config = _make_test_config()
    if failure_stage == "budget":
        config = config.model_copy(update={"scene_regeneration_max_attempts": 1})
    service = NarrativeAdaptationService(client, config)
    adaptation = service.adapt_text("合成小説")

    with pytest.raises(NarrativeAdaptationError, match="ADAPTATION_VERIFICATION_FAILED"):
        service.verify_after_analysis(
            adaptation, {"metadata": {"title": "PRIVATE_ANALYSIS"}}, allow_revision=failure_stage != "final",
        )

    assert f"reason={expected_reason}" in caplog.text
    assert "scene_number=2" in caplog.text
    assert "major_issue_count=1" in caplog.text
    assert "revision_count=" in caplog.text
    assert f"max_attempts={config.scene_regeneration_max_attempts}" in caplog.text
    assert "PRIVATE_" not in caplog.text


def test_after_analysis_revision_must_preserve_planned_scene_heading_and_number() -> None:
    client = FakeNarrativeClient()
    client.issue_batches[1] = [["synthetic omission"]]
    client.revise_scene = lambda plan, *_args, **_kwargs: (
        f"INT. WRONG PLACE - DAY #{plan.scene_number}#\n\n@アリス\n修正しました。\n"
    )
    service = NarrativeAdaptationService(client, _make_test_config())

    with pytest.raises(NarrativeAdaptationError, match="ADAPTATION_VERIFICATION_FAILED"):
        _verify_adaptation(service, service.adapt_text("合成原作"))


def test_narrative_adaptation_rejects_quality_issue_with_unknown_event_reference() -> None:
    client = FakeNarrativeClient()
    client.invalid_verification_reference = True
    client.verify_results[1] = [(False, "synthetic invalid reference")]

    service = NarrativeAdaptationService(client, _make_test_config())
    with pytest.raises(NarrativeAdaptationError, match="ADAPTATION_VERIFICATION_FAILED"):
        _verify_adaptation(service, service.adapt_text("合成原作"))

    assert client.revision_requests == []


def test_narrative_adaptation_service_fails_when_scene_regeneration_exhausted() -> None:
    client = FakeNarrativeClient()
    # Scene 2 fails twice (exceeds max_attempts=1)
    client.verify_results[2] = [(False, "Fail 1"), (False, "Fail 2")]
    config = _make_test_config()
    service = NarrativeAdaptationService(client, config)

    with pytest.raises(NarrativeAdaptationError, match="ADAPTATION_VERIFICATION_FAILED"):
        _verify_adaptation(
            service,
            service.adapt_text("原作本文", on_progress=lambda *_: None, ensure_not_cancelled=lambda: None),
        )


def test_narrative_adaptation_service_classify_text_and_pdf_passes_progress() -> None:
    client = FakeNarrativeClient()
    config = _make_test_config()
    service = NarrativeAdaptationService(client, config)

    progress_calls: list[int] = []

    def on_progress(received: int) -> None:
        progress_calls.append(received)

    text_classification = service.classify_text("テストテキスト", on_progress=on_progress)
    assert text_classification.source_type == SourceKind.NARRATIVE_PROSE
    assert text_classification.source_title == "合成題名"
    assert progress_calls == [42]

    progress_calls.clear()
    sample_pdf = _create_synthetic_pdf(page_count=2)
    kind_pdf = service.classify_pdf(sample_pdf, on_progress=on_progress)
    assert kind_pdf.source_type == SourceKind.NARRATIVE_PROSE
    assert kind_pdf.source_language == "ja"
    assert progress_calls == [42]


def test_narrative_adaptation_source_language_propagation() -> None:
    client = FakeNarrativeClient()
    config = _make_test_config()
    service = NarrativeAdaptationService(client, config)

    en_text = (
        "The river rose, and she knew that her friend must find shelter with the group. "
        "They searched the forest together and found a wooden cabin before the storm hit."
    )
    # Intermediate summaries are Japanese (FakeNarrativeClient returns "アリスが庭を歩く"),
    # but source_language must remain "en" across all stages.
    service.adapt_text(en_text, source_language="en")

    assert client.read_languages == ["en"]
    assert client.plan_languages == ["en"]
    assert all(lang == "en" for lang in client.write_languages)

    # Test Japanese source propagation
    client2 = FakeNarrativeClient()
    service2 = NarrativeAdaptationService(client2, config)
    ja_text = "川の水が増えたため、少女は友人と一緒に安全な小屋を探しました。二人は協力しながら出口を見つけました。"
    service2.adapt_text(ja_text, source_language="ja")
    assert client2.read_languages == ["ja"]
    assert client2.plan_languages == ["ja"]
    assert all(lang == "ja" for lang in client2.write_languages)


def test_narrative_adaptation_rejects_invalid_cues_before_verify() -> None:
    client = FakeNarrativeClient()
    client.write_scene = lambda plan, context, **kwargs: (  # type: ignore[assignment]
        f"{plan.heading}\n\n@アリス stands beside @ウサギ, watching.\nThe shutter rattles.\n"
    )
    config = _make_test_config()
    service = NarrativeAdaptationService(client, config)

    with pytest.raises(GeneratedFountainCueError, match="^inline_at_in_cue$"):
        service.adapt_text("原作本文", source_language="ja")

    assert len(client.verified_scenes) == 0


def test_narrative_adaptation_rejects_unknown_character_cue_before_verify() -> None:
    client = FakeNarrativeClient()
    client.write_scene = lambda plan, context, **kwargs: (  # type: ignore[assignment]
        f"{plan.heading}\n\n@UNKNOWN\nHello there.\n"
    )
    config = _make_test_config()
    service = NarrativeAdaptationService(client, config)

    with pytest.raises(GeneratedFountainCueError, match="^unknown_character_cue$"):
        service.adapt_text("原作本文", source_language="ja")

    assert len(client.verified_scenes) == 0


def test_narrative_adaptation_rejects_speech_language_mismatch_before_verify() -> None:
    client = FakeNarrativeClient()
    client.write_scene = lambda plan, context, **kwargs: (  # type: ignore[assignment]
        f"{plan.heading}\n\n@アリス\n川の水が増えたため、少女は友人と一緒に安全な小屋を探しました。二人は協力しながら出口を見つけました。\n"
    )
    config = _make_test_config()
    service = NarrativeAdaptationService(client, config)

    with pytest.raises(ContentLanguageMismatch, match="^output_language$"):
        service.adapt_text("English source text with enough length to be confirmed.", source_language="en")

    assert len(client.verified_scenes) == 0


@pytest.mark.parametrize(
    ("invalid_heading", "reason", "repair_succeeds"),
    [
        ("INT. WRONG PLACE - DAY #1#", "scene_heading_mismatch", True),
        ("INT. WRONG PLACE - DAY #99#", "scene_number_mismatch", True),
        ("Synthetic preamble", "scene_count_mismatch", True),
        ("INT. WRONG PLACE - DAY #1#", "scene_heading_mismatch", False),
    ],
)
def test_invalid_scene_structure_is_repaired_with_reason_before_verify(
    invalid_heading, reason, repair_succeeds, caplog,
) -> None:
    client = FakeNarrativeClient()
    write = client.write_scene
    repairs = []
    speech = "@アリス\n合成の台詞です。\n"

    def generate(plan, context, **kwargs):
        valid = write(plan, context, **kwargs)
        if plan.scene_number == 1:
            return f"{invalid_heading}\n\n{speech}" if invalid_heading else speech
        return valid

    def repair(plan, context, initial_scene, issues, story_plan, **kwargs):
        repairs.append((initial_scene, issues[0], context, kwargs))
        return speech if repair_succeeds else initial_scene

    client.write_scene = generate
    client.revise_scene = repair
    service = NarrativeAdaptationService(client, _make_test_config())
    with caplog.at_level(logging.INFO):
        if repair_succeeds:
            result = service.adapt_text("合成小説")
            assert result.revision_count[1] == 1
            assert result.scene_fountains[1] == f"{result.planned_scenes[0].heading}\n\n{speech}"
        else:
            with pytest.raises(NarrativeAdaptationError) as caught:
                service.adapt_text("合成小説")
            assert caught.value.context["reason"] == reason
            assert caught.value.context["revision_count"] == caught.value.context["max_retries"] == 1
            assert not client.verified_scenes

    assert client.write_counts[1] == 1
    assert len(repairs) == 1
    initial, issue, context, _ = repairs[0]
    assert speech in initial and context.scene_number == 1
    assert issue.issue_type == "fountain_invalid" and reason in issue.description
    assert issue.source_anchors or issue.event_ids
    assert f"reason={reason}" in caplog.text
    assert speech.strip() not in caplog.text


def test_matching_scene_heading_number_is_corrected_without_a_provider_retry():
    client = FakeNarrativeClient()
    write = client.write_scene
    speech = "@アリス\n合成の台詞です。\n"

    def generate(plan, context, **kwargs):
        text = write(plan, context, **kwargs)
        if plan.scene_number == 1:
            return f"{plan.heading.removesuffix('#1#')}#99#\r\n\r\n{speech}"
        return text

    client.write_scene = generate
    result = NarrativeAdaptationService(client, _make_test_config()).adapt_text("合成小説")
    assert client.write_counts[1] == 1
    assert result.revision_count[1] == 0
    assert result.scene_fountains[1] == f"{result.planned_scenes[0].heading}\r\n\r\n{speech}"


@pytest.mark.parametrize("fenced", [False, True])
def test_body_only_generation_gets_planned_heading_without_retry(fenced):
    client = FakeNarrativeClient()
    write = client.write_scene
    speech = "@アリス\n合成の台詞です。"

    def generate(plan, context, **kwargs):
        original = write(plan, context, **kwargs)
        if plan.scene_number != 1:
            return original
        return f"```fountain\n{speech}\n```" if fenced else speech

    client.write_scene = generate
    config = _make_test_config().model_copy(update={"scene_regeneration_max_attempts": 1})
    result = NarrativeAdaptationService(client, config).adapt_text("合成小説")
    assert client.write_counts[1] == 1 and result.revision_count[1] == 0
    assert result.scene_fountains[1] == f"{result.planned_scenes[0].heading}\n\n{speech}"


@pytest.mark.parametrize("recovery", [False, True])
def test_scene_response_format_errors_use_existing_repair_budget(recovery, caplog):
    client = FakeNarrativeClient()
    write = client.write_scene
    repairs = []

    def generate(plan, context, **kwargs):
        if plan.scene_number == 1:
            raise GeneratedSceneStructureError("scene_response_invalid")
        return write(plan, context, **kwargs)

    def revise(plan, context, initial, issues, story_plan, **kwargs):
        repairs.append((initial, issues[0]))
        if not recovery:
            raise GeneratedSceneStructureError("scene_body_empty")
        return f"{plan.heading}\n\n@アリス\n合成の台詞です。"

    client.write_scene = generate
    client.revise_scene = revise
    service = NarrativeAdaptationService(client, _make_test_config())
    if recovery:
        assert service.adapt_text("合成小説").revision_count[1] == 1
    else:
        with pytest.raises(NarrativeAdaptationError) as caught:
            service.adapt_text("合成小説")
        assert caught.value.context["reason"] == "scene_body_empty"
        assert caught.value.context["revision_count"] == caught.value.context["max_retries"] == 1
        assert "reason=scene_body_empty" in caplog.text
    assert len(repairs) == 1
    assert repairs[0][0] == "" and "fountain_body" in repairs[0][1].revision_direction


def test_scene_generation_rejects_unlisted_implicit_speaker():
    client = FakeNarrativeClient()
    client.write_scene = lambda plan, *_args, **_kwargs: f"{plan.heading}\n\nALICE\nA synthetic line."
    config = _make_test_config().model_copy(update={"scene_regeneration_max_attempts": 1})
    with pytest.raises(GeneratedFountainCueError, match="unknown_character_cue"):
        NarrativeAdaptationService(client, config).adapt_text("合成小説")
    assert not client.verified_scenes


def test_cancel_wins_when_the_last_scene_response_is_invalid():
    client = FakeNarrativeClient()
    cancelled = False

    def generate(*_args, **_kwargs):
        nonlocal cancelled
        cancelled = True
        raise GeneratedSceneStructureError("scene_response_invalid")

    def ensure_not_cancelled():
        if cancelled:
            raise RuntimeError("synthetic cancellation")

    client.write_scene = generate
    config = _make_test_config().model_copy(update={"scene_regeneration_max_attempts": 1})
    with pytest.raises(RuntimeError, match="synthetic cancellation"):
        NarrativeAdaptationService(client, config).adapt_text("合成小説", ensure_not_cancelled=ensure_not_cancelled)
    assert not client.revision_requests


@pytest.mark.parametrize(
    ("response", "expected_count"),
    [
        ("Synthetic preamble with no scene.", 0),
        ("@アリス\n合成の台詞。\n\nINT. EXTRA - DAY #99#\n\n@アリス\n別の台詞。", 2),
    ],
)
def test_terminal_scene_structure_error_records_parsed_count_without_logging_text(response, expected_count, caplog):
    client = FakeNarrativeClient()
    client.write_scene = lambda *args, **kwargs: response
    config = _make_test_config().model_copy(update={"scene_regeneration_max_attempts": 1})
    with pytest.raises(NarrativeAdaptationError) as caught:
        NarrativeAdaptationService(client, config).adapt_text("合成小説")
    assert caught.value.context["reason"] == "scene_count_mismatch"
    assert caught.value.context["parsed_scene_count"] == expected_count
    assert f"parsed_scene_count={expected_count}" in caplog.text
    assert response.splitlines()[-1] not in caplog.text


@pytest.mark.parametrize(
    ("first_repair", "reason"),
    [
        ("Synthetic preamble\n\n{speech}", "scene_count_mismatch"),
        ("{heading}\n\n@UNKNOWN\n合成の台詞です。\n", "unknown_character_cue"),
    ],
)
def test_second_structure_repair_uses_latest_rejected_scene_and_reason(first_repair, reason):
    client = FakeNarrativeClient()
    write = client.write_scene
    speech = "@アリス\n合成の台詞です。\n"
    wrong_heading = f"INT. WRONG ROOM - DAY #1#\n\n{speech}"
    repairs = []
    rejected_repairs = []

    def generate(plan, context, **kwargs):
        text = write(plan, context, **kwargs)
        return wrong_heading if plan.scene_number == 1 else text

    def repair(plan, context, scene, issues, story_plan, **kwargs):
        repairs.append((scene, issues[0]))
        if len(repairs) == 1:
            rejected = first_repair.format(heading=plan.heading, speech=speech)
            rejected_repairs.append(rejected)
            return rejected
        return f"{plan.heading}\n\n{speech}"

    client.write_scene = generate
    client.revise_scene = repair
    config = _make_test_config().model_copy(update={"scene_regeneration_max_attempts": 3})
    result = NarrativeAdaptationService(client, config).adapt_text("合成小説")
    assert [scene for scene, _ in repairs] == [wrong_heading, *rejected_repairs]
    assert "scene_heading_mismatch" in repairs[0][1].description
    assert reason in repairs[1][1].description
    assert "Rebuild" in repairs[1][1].revision_direction
    assert client.write_counts[1] == 1
    assert result.revision_count[1] == 2


def test_invalid_planned_heading_stops_before_writing() -> None:
    client = FakeNarrativeClient()
    original_plan = client.plan_scenes

    def plan_without_number(*args, **kwargs):
        plan = original_plan(*args, **kwargs)
        plan.planned_scenes[0].heading = "INT. 合成の部屋 - 夜"
        return plan

    client.plan_scenes = plan_without_number
    with pytest.raises(NarrativeAdaptationError) as caught:
        NarrativeAdaptationService(client, _make_test_config()).adapt_text("合成小説")
    assert caught.value.context == {"reason": "plan_scene_sequence", "phase": "planning", "scene_number": 1}
    assert not client.write_counts


def test_tag_only_scene_is_repaired_with_original_and_failure_reason_in_shared_budget() -> None:
    client = FakeNarrativeClient()
    write = client.write_scene
    repairs = []

    def generate(plan, context, **kwargs):
        valid = write(plan, context, **kwargs)
        if plan.scene_number == 1:
            return f"{plan.heading}\n\n@ナレーター\n<breath>\n"
        return valid

    def repair(plan, context, initial_scene, issues, story_plan, **_kwargs):
        repairs.append((context, initial_scene, issues, story_plan))
        return f"{plan.heading}\n\n@ナレーター\n合成の語りです。\n"

    client.write_scene = generate
    client.revise_scene = repair
    result = NarrativeAdaptationService(client, _make_test_config()).adapt_text("合成小説")

    assert client.write_counts[1] == 1
    assert len(repairs) == 1
    context, initial_scene, issues, story_plan = repairs[0]
    assert "<breath>" in initial_scene
    assert context.source_material
    assert story_plan is result.story_plan
    assert issues[0].issue_type == "fountain_invalid"
    assert "missing_speech" in issues[0].description
    assert issues[0].event_ids or issues[0].source_anchors
    assert result.revision_count[1] == 1
    assert "合成の語りです。" in result.scene_fountains[1]


@pytest.mark.parametrize("invalid_tag", ["<applause>", "</whispering>", "<sighing>"])
def test_unknown_scene_tag_is_locally_repaired_with_failure_location(invalid_tag, caplog) -> None:
    caplog.set_level(logging.INFO, logger="narravant.services.narrative_adaptation")
    client = FakeNarrativeClient()
    write = client.write_scene
    repairs = []
    speech = "合成の秘密の台詞です。<breath>出発しましょう。"

    def generate(plan, context, **kwargs):
        valid = write(plan, context, **kwargs)
        if plan.scene_number == 2:
            return f"{plan.heading}\n\n@アリス\n{speech}{invalid_tag}\n"
        return valid

    def repair(plan, context, initial_scene, issues, story_plan, **kwargs):
        repairs.append((context, initial_scene, issues, story_plan, kwargs))
        return initial_scene.replace(invalid_tag, "")

    client.write_scene = generate
    client.revise_scene = repair
    service = NarrativeAdaptationService(client, _make_test_config())
    result = _verify_adaptation(
        service, service.adapt_text("合成小説", deadline=123.0, source_language="ja")
    )

    assert dict(client.write_counts) == {1: 1, 2: 1, 3: 1}
    assert len(repairs) == 1
    context, initial_scene, issues, story_plan, kwargs = repairs[0]
    assert invalid_tag in initial_scene
    assert context.source_material
    assert context.related_previous_scenes == ((1, result.scene_fountains[1]),)
    assert story_plan is result.story_plan
    assert kwargs == {"deadline": 123.0, "source_language": "ja"}
    assert len(issues) == 1
    assert issues[0].issue_type == "fountain_invalid"
    assert issues[0].severity == "major"
    assert "unknown_tag" in issues[0].description
    assert "line_number=4" in issues[0].description
    assert f"offset={len(speech)}" in issues[0].description
    assert issues[0].event_ids or issues[0].source_anchors
    assert "inline tag catalogue" in issues[0].revision_direction
    assert result.revision_count == {1: 0, 2: 1, 3: 0}
    assert speech in result.scene_fountains[2]
    assert invalid_tag not in result.fountain
    assert client.verified_scenes == [1, 2, 3]
    assert "reason=unknown_tag" in caplog.text
    assert all(record.levelno == logging.INFO for record in caplog.records)
    assert invalid_tag not in caplog.text
    assert "合成の秘密" not in caplog.text


@pytest.mark.parametrize("max_attempts", [1, 2, 3])
def test_unknown_scene_tag_limit_strips_only_unknown_tags_and_continues(max_attempts, caplog) -> None:
    caplog.set_level(logging.INFO, logger="narravant.services.narrative_adaptation")
    client = FakeNarrativeClient()
    write = client.write_scene
    repairs = []
    speech = "合成の秘密です。<breath>出発しましょう。\nここで<short pause>待ちます。"
    invalid_speech = speech.replace("出発", "<unregistered>出発") + "</whispering>"
    originals = {}

    def generate(plan, context, **kwargs):
        valid = write(plan, context, **kwargs)
        if plan.scene_number == 2:
            valid = f"{plan.heading}\n\n@アリス\n{invalid_speech}\n"
        originals[plan.scene_number] = valid
        return valid

    def repair(plan, context, initial_scene, issues, story_plan, **kwargs):
        repairs.append(initial_scene)
        return initial_scene

    client.write_scene = generate
    client.revise_scene = repair
    config = _make_test_config().model_copy(update={"scene_regeneration_max_attempts": max_attempts})
    service = NarrativeAdaptationService(client, config)
    result = _verify_adaptation(service, service.adapt_text("合成小説"))

    assert dict(client.write_counts) == {1: 1, 2: 1, 3: 1}
    assert len(repairs) == max_attempts - 1
    assert result.scene_fountains[2] == f"{result.planned_scenes[1].heading}\n\n@アリス\n{speech}\n"
    assert result.scene_fountains[1] == originals[1]
    assert result.scene_fountains[3] == originals[3]
    assert result.revision_count == {1: 0, 2: max_attempts - 1, 3: 0}
    assert client.verified_scenes == [1, 2, 3]
    retries = [record for record in caplog.records if "regenerating" in record.message]
    assert len(retries) == max_attempts - 1
    assert all(record.levelno == logging.INFO for record in retries)
    warnings = [record for record in caplog.records if record.levelno >= logging.WARNING]
    assert len(warnings) == 1
    assert warnings[0].levelno == logging.WARNING
    assert "reason=unknown_tag" in warnings[0].message
    assert "scene_number=2" in warnings[0].message
    assert "removed_tag_count=2" in warnings[0].message
    assert f"attempt_count={max_attempts} max_attempts={max_attempts}" in warnings[0].message
    assert "unregistered" not in caplog.text
    assert "whispering" not in caplog.text
    assert "合成の秘密" not in caplog.text


@pytest.mark.parametrize(
    ("body", "error_type", "reason"),
    [
        ("@アリス\n<unregistered>", GeneratedFountainCueError, "missing_speech"),
        ("<unregistered>", GeneratedFountainCueError, "missing_speech"),
        ("@UNKNOWN\n合成の台詞。<unregistered>", GeneratedFountainCueError, "unknown_character_cue"),
        ("@アリス\n合成の台詞。<unregistered>\n<unfinished", GeneratedFountainCueError, "unclosed_tag"),
        ("@アリス\n合成の台詞。<unregistered> |返答|", GeneratedFountainCueError, "pipe_requires_listener"),
    ],
)
def test_unknown_scene_tag_fallback_preserves_other_validation_failures(body, error_type, reason) -> None:
    client = FakeNarrativeClient()
    client.write_scene = lambda plan, context, **kwargs: f"{plan.heading}\n\n{body}\n"
    config = _make_test_config().model_copy(update={"scene_regeneration_max_attempts": 1})
    with pytest.raises(error_type, match=f"^{reason}$"):
        NarrativeAdaptationService(client, config).adapt_text("合成小説")
    assert client.verified_scenes == []
    assert client.revision_requests == []


def test_unknown_scene_tag_fallback_rechecks_planned_heading() -> None:
    client = FakeNarrativeClient()
    client.write_scene = lambda plan, context, **kwargs: (
        f"INT. WRONG ROOM - DAY #{plan.scene_number}#\n\n@アリス\n合成の台詞。<unregistered>\n"
    )
    config = _make_test_config().model_copy(update={"scene_regeneration_max_attempts": 1})
    with pytest.raises(NarrativeAdaptationError) as caught:
        NarrativeAdaptationService(client, config).adapt_text("合成小説")
    assert caught.value.context["reason"] == "scene_heading_mismatch"
    assert client.verified_scenes == []


@pytest.mark.parametrize(
    "empty_utterance",
    ["<unregistered>", "@アリス\n<unregistered>", "@アリス\n<unregistered>HELLO"],
)
def test_unknown_scene_tag_fallback_rejects_losing_one_of_multiple_utterances(empty_utterance, caplog) -> None:
    client = FakeNarrativeClient()
    client.write_scene = lambda plan, context, **kwargs: (
        f"{plan.heading}\n\n{empty_utterance}\n\n@ナレーター\n合成の正常な語りです。\n"
    )
    config = _make_test_config().model_copy(update={"scene_regeneration_max_attempts": 1})
    with pytest.raises(GeneratedFountainCueError) as caught:
        NarrativeAdaptationService(client, config).adapt_text("合成小説")
    assert caught.value.scene_number == 1
    assert client.verified_scenes == []
    assert "cleanup rejected" in caplog.text
    assert "unregistered" not in caplog.text


@pytest.mark.parametrize("remaining_major", [False, True])
def test_unknown_scene_tag_at_last_content_revision_is_stripped_then_verified(remaining_major, caplog) -> None:
    client = FakeNarrativeClient()
    service = NarrativeAdaptationService(client, _make_test_config())
    adapted = service.adapt_text("合成小説")
    client.verify_results[2] = [(False, "合成の初回指摘"), (not remaining_major, "合成の重大指摘")]
    revisions = []
    verified_texts = []
    verify = client.verify_scene

    def repair(plan, context, initial_scene, issues, story_plan, **kwargs):
        revisions.append(initial_scene)
        return f"{plan.heading}\n\n@アリス\n合成の秘密です。<breath><unregistered>\n"

    def verify_clean_scene(plan, text, **kwargs):
        verified_texts.append((plan.scene_number, text))
        assert "<unregistered>" not in text
        return verify(plan, text, **kwargs)

    client.revise_scene = repair
    client.verify_scene = verify_clean_scene
    if remaining_major:
        with pytest.raises(NarrativeAdaptationError) as caught:
            _verify_adaptation(service, adapted)
        assert caught.value.context["reason"] == "major_issues_after_revision"
    else:
        result = _verify_adaptation(service, adapted)
        assert "合成の秘密です。<breath>" in result.scene_fountains[2]
        assert result.revision_count[2] == 1
        assert client.verified_scenes.count(3) == 2
    assert len(revisions) == 1
    assert sum(number == 2 for number, _text in verified_texts) == 2
    assert "removed_tag_count=1" in caplog.text
    assert "unregistered" not in caplog.text
    assert "合成の秘密" not in caplog.text


def test_cancellation_before_unknown_tag_fallback_stops_without_cleanup(caplog) -> None:
    client = FakeNarrativeClient()
    generated = False

    def generate(plan, context, **kwargs):
        nonlocal generated
        generated = True
        return f"{plan.heading}\n\n@アリス\n合成の台詞。<unregistered>\n"

    def ensure_not_cancelled():
        if generated:
            raise RuntimeError("synthetic cancellation")

    client.write_scene = generate
    config = _make_test_config().model_copy(update={"scene_regeneration_max_attempts": 1})
    with pytest.raises(RuntimeError, match="synthetic cancellation"):
        NarrativeAdaptationService(client, config).adapt_text(
            "合成小説", ensure_not_cancelled=ensure_not_cancelled
        )
    assert "removed_tag_count" not in caplog.text
    assert client.verified_scenes == []


def test_unknown_scene_tag_repair_consumes_the_semantic_revision_budget() -> None:
    client = FakeNarrativeClient()
    write = client.write_scene
    repairs = []

    def generate(plan, context, **kwargs):
        valid = write(plan, context, **kwargs)
        if plan.scene_number == 2:
            return f"{plan.heading}\n\n@アリス\n合成の台詞です。<applause>\n"
        return valid

    def repair(plan, context, initial_scene, issues, story_plan, **kwargs):
        repairs.append(initial_scene)
        return initial_scene.replace("<applause>", "")

    client.write_scene = generate
    client.revise_scene = repair
    client.verify_results[2] = [(False, "合成の重大指摘")]
    service = NarrativeAdaptationService(client, _make_test_config())
    adapted = service.adapt_text("合成小説")
    with pytest.raises(NarrativeAdaptationError) as caught:
        _verify_adaptation(service, adapted)

    assert caught.value.context["reason"] == "revision_budget_exhausted"
    assert caught.value.context["scene_number"] == 2
    assert len(repairs) == 1
    assert dict(client.write_counts) == {1: 1, 2: 1, 3: 1}


@pytest.mark.parametrize("remains_invalid", [False, True])
def test_combined_cue_repair_uses_one_shared_revision_before_analysis(remains_invalid):
    client = FakeNarrativeClient()
    write = client.write_scene
    repairs = []

    def generate(plan, context, **kwargs):
        text = write(plan, context, **kwargs)
        if plan.scene_number == 1:
            return f"{plan.heading}\n\n@アリスとウサギ\n合成の返答。\n"
        return text

    def repair(plan, context, text, **kwargs):
        repairs.append((plan.scene_number, context, kwargs))
        return text if remains_invalid else text.replace("@アリスとウサギ", "@ナレーター")

    client.write_scene = generate
    client.repair_combined_speaker_cues = repair
    service = NarrativeAdaptationService(client, _make_test_config())
    if remains_invalid:
        with pytest.raises(NarrativeAdaptationError):
            service.adapt_text("合成小説", deadline=123.0)
    else:
        result = service.adapt_text("合成小説", deadline=123.0)
        assert result.revision_count[1] == 1
        assert "@アリスとウサギ" not in result.fountain
        client.verify_results[1] = [(False, "合成の追加指摘")]
        with pytest.raises(NarrativeAdaptationError):
            _verify_adaptation(service, result)
        assert client.revision_requests == []
    assert len(repairs) == 1
    assert repairs[0][1].source_material
    assert repairs[0][2]["deadline"] == 123.0
    assert client.write_counts[1] == 1


def test_invalid_combined_speaker_repair_uses_remaining_revision_with_concrete_feedback():
    client = FakeNarrativeClient()
    write = client.write_scene
    revisions = []

    def generate(plan, context, **kwargs):
        text = write(plan, context, **kwargs)
        return f"{plan.heading}\n\n@アリスとウサギ\n合成の返答。\n" if plan.scene_number == 1 else text

    def reject_repair(*_args, **_kwargs):
        raise ValueError("Invalid speaker passage repair")

    def revise(plan, context, scene, issues, story_plan, **kwargs):
        revisions.append(issues[0])
        return scene.replace("@アリスとウサギ", "@ナレーター")

    client.write_scene = generate
    client.repair_combined_speaker_cues = reject_repair
    client.revise_scene = revise
    config = _make_test_config().model_copy(update={"scene_regeneration_max_attempts": 3})
    result = NarrativeAdaptationService(client, config).adapt_text("合成小説")
    assert len(revisions) == 1 and "combined_speaker_cue" in revisions[0].description
    assert result.revision_count[1] == 2
    assert "合成の返答。" in result.scene_fountains[1]
    assert "@アリスとウサギ" not in result.scene_fountains[1]


def test_empty_cue_is_regenerated_before_verify_with_same_context(caplog) -> None:
    caplog.set_level(logging.INFO, logger="narravant.services.narrative_adaptation")
    client = FakeNarrativeClient()
    write = client.write_scene
    requests = []

    def generate(plan, context, **kwargs):
        requests.append((plan.scene_number, context, kwargs))
        valid = write(plan, context, **kwargs)
        if plan.scene_number == 2 and client.write_counts[2] == 1:
            return f"{plan.heading}\n\n@アリス\n(quietly)"
        return valid

    client.write_scene = generate
    service = NarrativeAdaptationService(client, _make_test_config())
    result = _verify_adaptation(
        service,
        service.adapt_text("合成小説", deadline=1234567890.0, source_language="ja"),
    )
    assert client.write_counts[2] == 2
    assert client.verified_scenes.count(2) == 1
    scene_requests = [r for r in requests if r[0] == 2]
    assert scene_requests[0][1:] == scene_requests[1][1:]
    assert scene_requests[1][2] == {"deadline": 1234567890.0, "source_language": "ja"}
    assert "(quietly)" not in result.fountain
    assert "scene_number=2" in caplog.text
    assert "line_number=3" in caplog.text
    assert "cue_without_speech" in caplog.text
    assert "アリス" not in caplog.text


@pytest.mark.parametrize("remaining_tag", [False, True])
def test_scene_four_empty_cue_uses_local_repair_then_safe_tag_cleanup(remaining_tag, caplog) -> None:
    caplog.set_level(logging.INFO, logger="narravant.services.narrative_adaptation")
    client = FakeNarrativeClient()
    original_plan = client.plan_scenes
    write = client.write_scene
    repairs = []
    initial_scenes = {}

    def plan(*args, **kwargs):
        result = original_plan(*args, **kwargs)
        fourth = result.planned_scenes[-1].model_copy(update={
            "scene_number": 4, "heading": "INT. SYNTHETIC ROOM - DAY #4#", "dependency_scene_numbers": [3],
        })
        result.planned_scenes.append(fourth)
        return result

    def generate(plan, context, **kwargs):
        valid = write(plan, context, **kwargs)
        if plan.scene_number != 4:
            return valid
        if client.write_counts[4] > 1:
            # 旧経路の再生成で、不明タグを残して構造比較へ進むログの並びを再現する。
            return f"{plan.heading}\n\n@アリス\n合成の既存の台詞です。\n<unregistered>"
        initial = "\n".join([
            plan.heading, "", "@ナレーター", "合成の語りです。", "",
            "@アリス", "合成の既存の台詞です。", "", "[[合成の注記]]", "", "", "",
            "@アリス", "(静かに)",
        ])
        assert initial.splitlines()[12] == "@アリス"
        initial_scenes[4] = initial
        return initial

    def repair(plan, context, initial, issues, story_plan, **kwargs):
        repairs.append((plan, context, initial, issues, story_plan, kwargs))
        repaired = initial.replace("\n@アリス\n(静かに)", "")
        if remaining_tag:
            repaired = repaired.replace("合成の既存の台詞です。", "合成の既存の台詞です。\n<unregistered>")
        return repaired

    client.plan_scenes = plan
    client.write_scene = generate
    client.revise_scene = repair
    service = NarrativeAdaptationService(client, _make_test_config())
    result = _verify_adaptation(
        service, service.adapt_text("合成小説", deadline=123.0, source_language="ja"),
    )
    assert dict(client.write_counts) == {1: 1, 2: 1, 3: 1, 4: 1}
    assert len(repairs) == 1
    scene, context, initial, issues, story_plan, kwargs = repairs[0]
    assert scene.scene_number == 4 and initial == initial_scenes[4]
    assert context.source_material and context.related_previous_scenes
    assert story_plan is result.story_plan
    assert kwargs == {"deadline": 123.0, "source_language": "ja"}
    assert len(issues) == 1
    assert issues[0].issue_type == "fountain_invalid" and issues[0].severity == "major"
    assert "cue_without_speech" in issues[0].description and "line_number=13" in issues[0].description
    assert issues[0].event_ids or issues[0].source_anchors
    assert "Do not invent dialogue" in issues[0].revision_direction
    assert result.revision_count == {1: 0, 2: 0, 3: 0, 4: 1}
    assert client.verified_scenes == [1, 2, 3, 4]
    assert "合成の既存の台詞です。" in result.scene_fountains[4]
    assert "<unregistered>" not in result.fountain
    assert "合成の既存" not in caplog.text and "(静かに)" not in caplog.text
    assert "unregistered" not in caplog.text
    assert "reason=cue_without_speech" in caplog.text
    assert bool("stripping unsupported tags" in caplog.text) is remaining_tag


def test_empty_cue_local_repair_exhaustion_never_verifies_or_requests_again() -> None:
    client = FakeNarrativeClient()
    writes = []
    repairs = []

    def generate(plan, context, **kwargs):
        writes.append(plan.scene_number)
        return f"{plan.heading}\n\n@アリス\n(静かに)"

    def repair(plan, context, initial, issues, story_plan, **kwargs):
        repairs.append((plan.scene_number, initial, issues))
        return initial

    client.write_scene = generate
    client.revise_scene = repair
    with pytest.raises(GeneratedFountainCueError, match="^cue_without_speech$"):
        NarrativeAdaptationService(client, _make_test_config()).adapt_text("合成小説")
    assert writes == [1] and len(repairs) == 1
    assert client.verified_scenes == []


@pytest.mark.parametrize("stage", ["initial", "cue_repair", "after_analysis"])
def test_heading_only_scene_is_rejected_before_or_after_local_repair(stage) -> None:
    client = FakeNarrativeClient()
    write = client.write_scene
    revisions = []

    def generate(plan, context, **kwargs):
        valid = write(plan, context, **kwargs)
        if plan.scene_number == 2 and stage != "after_analysis":
            return plan.heading + ("\n\n@アリス" if stage == "cue_repair" else "")
        return valid

    def repair(plan, context, initial, issues, story_plan, **kwargs):
        revisions.append(plan.scene_number)
        return plan.heading

    client.write_scene = generate
    client.revise_scene = repair
    config = _make_test_config().model_copy(update={
        "scene_regeneration_max_attempts": 1 if stage == "initial" else 2,
    })
    service = NarrativeAdaptationService(client, config)
    if stage == "after_analysis":
        adapted = service.adapt_text("合成小説")
        client.verify_results[2] = [(False, "合成の品質指摘")]
        with pytest.raises(GeneratedFountainCueError, match="^missing_speech$"):
            _verify_adaptation(service, adapted)
        assert client.verified_scenes.count(2) == 1
    else:
        with pytest.raises(GeneratedFountainCueError, match="^missing_speech$"):
            service.adapt_text("合成小説")
        assert 2 not in client.verified_scenes
    assert revisions == ([] if stage == "initial" else [2])
    assert client.write_counts[2] == 1


def test_planning_progress_observes_cancellation_before_scene_writing() -> None:
    client = FakeNarrativeClient()
    original_plan = client.plan_scenes
    cancelled = False
    received = []

    def plan(*args, on_progress=None, **kwargs):
        nonlocal cancelled
        assert on_progress is not None
        on_progress(1)
        cancelled = True
        on_progress(2)
        return original_plan(*args, **kwargs)

    def ensure_not_cancelled():
        if cancelled:
            raise RuntimeError("synthetic planning cancellation")

    client.plan_scenes = plan
    with pytest.raises(RuntimeError, match="synthetic planning cancellation"):
        NarrativeAdaptationService(client, _make_test_config()).adapt_text(
            "合成小説", on_progress=lambda phase, count: received.append((phase, count)),
            ensure_not_cancelled=ensure_not_cancelled,
        )
    assert ("planning", 1) in received and ("planning", 2) not in received
    assert not client.write_counts


def test_empty_cue_exhaustion_is_bounded_and_never_verified(caplog) -> None:
    client = FakeNarrativeClient()
    write = client.write_scene

    def generate(plan, context, **kwargs):
        write(plan, context, **kwargs)
        return f"{plan.heading}\n\n@アリス"

    client.write_scene = generate
    with pytest.raises(GeneratedFountainCueError, match="^cue_without_speech$"):
        NarrativeAdaptationService(client, _make_test_config()).adapt_text("合成小説")
    assert client.write_counts[1] == 2
    assert client.verified_scenes == []
    assert "exhausted" in caplog.text


def test_cue_and_semantic_verification_share_regeneration_budget() -> None:
    client = FakeNarrativeClient()
    write = client.write_scene

    def generate(plan, context, **kwargs):
        valid = write(plan, context, **kwargs)
        if plan.scene_number == 1 and client.write_counts[1] == 1:
            return f"{plan.heading}\n\n@アリス"
        return valid

    client.write_scene = generate
    client.verify_results[1] = [(False, "synthetic verification failure")]
    service = NarrativeAdaptationService(client, _make_test_config())
    with pytest.raises(NarrativeAdaptationError, match="ADAPTATION_VERIFICATION_FAILED"):
        _verify_adaptation(service, service.adapt_text("合成小説"))
    assert client.write_counts[1] == 2


@pytest.mark.parametrize("max_attempts", [2, 3])
def test_cue_failure_during_verification_regeneration_uses_remaining_budget(max_attempts) -> None:
    client = FakeNarrativeClient()
    write = client.write_scene

    def generate(plan, context, **kwargs):
        valid = write(plan, context, **kwargs)
        if plan.scene_number == 2 and client.write_counts[2] == 2:
            return f"{plan.heading}\n\n@アリス"
        return valid

    client.write_scene = generate
    client.verify_results[2] = [(False, "synthetic verification failure"), (True, None)]
    config = _make_test_config().model_copy(update={"scene_regeneration_max_attempts": max_attempts})
    service = NarrativeAdaptationService(client, config)
    adapted = service.adapt_text("合成小説")
    if max_attempts == 2:
        with pytest.raises(GeneratedFountainCueError, match="^cue_without_speech$"):
            _verify_adaptation(service, adapted)
        assert client.write_counts[2] == 2
        assert client.verified_scenes.count(2) == 1
    else:
        result = _verify_adaptation(service, adapted)
        assert "@アリス" not in result.fountain
        assert client.write_counts[2] == 3
        assert client.verified_scenes.count(2) == 2
        assert client.verified_scenes.count(3) == 2


@pytest.mark.parametrize("speech", ["", "\n合成の台詞です。<unregistered>"])
def test_cancel_between_cue_failure_and_regeneration_prevents_next_write(speech) -> None:
    client = FakeNarrativeClient()
    write = client.write_scene

    def generate(plan, context, **kwargs):
        write(plan, context, **kwargs)
        return f"{plan.heading}\n\n@アリス{speech}"

    def ensure_not_cancelled():
        if client.write_counts[1]:
            raise RuntimeError("synthetic cancellation")

    client.write_scene = generate
    with pytest.raises(RuntimeError, match="synthetic cancellation"):
        NarrativeAdaptationService(client, _make_test_config()).adapt_text(
            "合成小説", ensure_not_cancelled=ensure_not_cancelled
        )
    assert client.write_counts[1] == 1
    assert client.revision_requests == []
    assert client.verified_scenes == []


@pytest.mark.parametrize("operation", ["import", "shorten"])
def test_generation_policy_reaches_planning_writing_and_verification(operation):
    from narravant.domain.import_duration import GenerationPolicy
    from narravant.services.import_duration import make_duration_limit, make_duration_profile

    profile = make_duration_profile(scene_pause_ms=3000, speaker_change_pause_ms=0, narrator_sentence_pause_ms=0)
    policy = GenerationPolicy(operation, make_duration_limit(10, profile), "Keep the chase. Omit idle travel.")
    client = FakeNarrativeClient()
    client.verify_results = {1: [(False, "Synthetic omission"), (True, None)]}
    service = NarrativeAdaptationService(client, _make_test_config())
    result = service.adapt_text("鐘が鳴り、二人が走った。" * 25, generation_policy=policy)
    assert result.generation_policy == policy
    assert client.plan_policies == [policy]
    assert all(context.generation_policy == policy for context in result.scene_contexts.values())
    assert sum(context.duration_budget.max_seconds for context in result.scene_contexts.values()) == 600
    service.verify_after_analysis(result, {})
    assert client.verification_policies and all(p == policy for p in client.verification_policies)
    assert client.revision_policies == [policy]


def _duration_policy(minutes=1, instructions=""):
    from narravant.domain.import_duration import GenerationPolicy
    from narravant.services.import_duration import make_duration_limit, make_duration_profile

    profile = make_duration_profile(scene_pause_ms=3000, speaker_change_pause_ms=0, narrator_sentence_pause_ms=0)
    return GenerationPolicy("shorten", make_duration_limit(minutes, profile), instructions)


def _overlong_generated_draft(client):
    def write(plan, context, **kwargs):
        return f"{plan.heading}\n\n@アリス\n" + "扉まで走った。" * (150 if plan.scene_number == 1 else 10)

    client.write_scene = write
    service = NarrativeAdaptationService(client, _make_test_config())
    result = service.adapt_text("鐘が鳴り、二人が走った。" * 25, generation_policy=_duration_policy())
    result = service.verify_after_analysis(result, {})
    client.verified_scenes.clear()
    return service, result


@pytest.mark.parametrize("rejection", [None, "unchanged", "structure", "response_schema", "major", "minor"])
def test_one_local_duration_revision_uses_shared_budget_and_verifies_dependents(rejection):
    client = FakeNarrativeClient()
    service, baseline = _overlong_generated_draft(client)
    calls = []

    def revise(plan, _, text, issues, story_plan, **kwargs):
        calls.append(kwargs["duration_feedback"])
        assert plan.scene_number == 1
        assert issues == []
        if rejection == "structure":
            return "not a screenplay"
        if rejection == "response_schema":
            raise GeneratedSceneStructureError("scene_response_invalid")
        if rejection == "unchanged":
            return text
        return f"{plan.heading}\n\n@アリス\n扉まで走った。"

    if rejection in {"major", "minor"}:
        client.verify_results[3] = [(False, "Synthetic omission")]
    if rejection == "minor":
        verify = client.verify_scene

        def verify_with_minor(*args, **kwargs):
            return [issue.model_copy(update={"severity": "minor"}) for issue in verify(*args, **kwargs)]

        client.verify_scene = verify_with_minor
    client.revise_scene = revise
    result = service.adjust_duration_after_verification(baseline, {})
    assert result.revision_count == {1: 1, 2: 0, 3: 0}
    assert baseline.revision_count == {1: 0, 2: 0, 3: 0}
    assert result.duration_revision_attempted
    if rejection in {"unchanged", "structure", "response_schema", "major"}:
        assert result.fountain == baseline.fountain
        assert result.duration_reason_codes == ("no_safe_improvement",)
    else:
        assert len(result.fountain) < len(baseline.fountain)
        assert result.scene_fountains[2] == baseline.scene_fountains[2]
        assert result.scene_fountains[3] == baseline.scene_fountains[3]
        assert result.duration_reason_codes == ()
    assert client.verified_scenes == ([] if rejection in {"unchanged", "structure", "response_schema"} else [1, 2, 3])
    assert service.adjust_duration_after_verification(result, {}) is result
    assert len(calls) == 1


def test_duration_revision_stops_on_verification_reference_error():
    client = FakeNarrativeClient()
    service, baseline = _overlong_generated_draft(client)
    client.revise_scene = lambda plan, *args, **kw: f"{plan.heading}\n\n@アリス\n扉まで走った。"
    client.invalid_verification_reference = True
    client.verify_results[1] = [(False, "Synthetic omission")]
    with pytest.raises(NarrativeAdaptationError) as error:
        service.adjust_duration_after_verification(baseline, {})
    assert error.value.context["reason"] == "invalid_verification_reference"


def test_duration_revision_checks_deadline_at_candidate_and_never_spends_exhausted_budget(monkeypatch):
    from dataclasses import replace

    from narravant.services import narrative_adaptation

    client = FakeNarrativeClient()
    service, baseline = _overlong_generated_draft(client)
    now = 99.0

    def revise(*args, **kwargs):
        nonlocal now
        now = 100.0
        return "invalid candidate"

    monkeypatch.setattr(narrative_adaptation, "monotonic", lambda: now)
    client.revise_scene = revise
    exhausted = replace(baseline, revision_count={1: 1, 2: 1, 3: 1})
    result = service.adjust_duration_after_verification(exhausted, {}, deadline=100.0)
    assert result.duration_reason_codes == ("revision_budget_unavailable",)
    assert not result.duration_revision_attempted
    assert now == 99.0
    with pytest.raises(narrative_adaptation.NarrativeAdaptationTimeout):
        service.adjust_duration_after_verification(baseline, {}, deadline=100.0)


def test_fountain_reader_windows_cover_large_blocks_without_exceeding_request_budget():
    from math import ceil

    from narravant.services.narrative_adaptation import _text_reader_ranges

    source = "INT. ROOM #1#\n\n@Speaker\nBrief text.\n\n@Speaker\n" + "x" * 1000000
    ranges = _text_reader_ranges(source, 24000, 3000, "fountain")
    assert ranges[0][0] == 0 and ranges[-1][1] == len(source)
    assert len(ranges) <= 1 + ceil((len(source) - 24000) / 21000) == 48
    assert len(ranges) * 2 <= 96
    assert all(end - start <= 24000 for start, end in ranges)
    assert all(
        start + 21000 <= following <= end for (start, end), (following, _) in zip(ranges, ranges[1:], strict=False)
    )


def test_shortening_reader_receives_fountain_and_source_offsets():
    client = FakeNarrativeClient()
    service = NarrativeAdaptationService(client, _make_test_config())
    source = "EXT. 庭 #1#\n\n@アリス\n誰かが走った。\n\n@ウサギ\n門を閉めた。\n"
    result = service.adapt_script(source, generation_policy=_duration_policy(150))
    assert client.read_windows == [(source, SourceAnchor.text(0, len(source)), "fountain")]
    assert result.source_context.source_text == source
    assert all(context.duration_budget.ja_characters_hint is None for context in result.scene_contexts.values())


@pytest.mark.parametrize(
    ("stage", "failure_reason", "analysis_calls"),
    [
        ("validate", "invalid_structure", 0),
        ("validate", "cue", 0),
        ("validate", "language", 0),
        ("analyze", "analysis", 1),
        ("verify", "major", 1),
        ("verify", "reference", 1),
        ("verify", "connection", 1),
        ("verify", "deadline", 1),
        ("verify", "cancel", 1),
    ],
)
def test_candidate_final_verification_reverts_only_output_failures(monkeypatch, stage, failure_reason, analysis_calls):
    from narravant.core.fountain import FountainParser
    from narravant.services import ingestion, narrative_adaptation
    from narravant.services.vertex_analysis import CanonicalAnalysis, VertexAnalysisValidationError

    client = FakeNarrativeClient()
    service, baseline = _overlong_generated_draft(client)
    client.revise_scene = lambda plan, *args, **kwargs: f"{plan.heading}\n\n@アリス\n扉まで走った。"

    analysis = CanonicalAnalysis({"title": "Baseline"}, {}, [], [])
    candidate_analysis = CanonicalAnalysis({"title": "Candidate"}, {}, [], [])
    parsed = FountainParser.parse(baseline.fountain)
    calls = []
    now = 99.0
    cancelled = False
    errors = {
        "invalid_structure": ingestion.ImportValidationError("INVALID_SCRIPT_STRUCTURE", "invalid"),
        "cue": GeneratedFountainCueError("missing_speech"),
        "language": ContentLanguageMismatch(),
        "analysis": VertexAnalysisValidationError("invalid_title", 1, 1, 3),
        "major": NarrativeAdaptationError(
            "ADAPTATION_VERIFICATION_FAILED", context={"reason": "major_issues_in_final_verification"}
        ),
        "reference": NarrativeAdaptationError(
            "ADAPTATION_VERIFICATION_FAILED", context={"reason": "invalid_verification_reference"}
        ),
        "connection": ConnectionError(),
        "deadline": NarrativeAdaptationError(
            "ADAPTATION_VERIFICATION_FAILED", context={"reason": "major_issues_in_final_verification"}
        ),
        "cancel": NarrativeAdaptationError(
            "ADAPTATION_VERIFICATION_FAILED", context={"reason": "major_issues_in_final_verification"}
        ),
    }

    def fail_at(point):
        nonlocal now, cancelled
        if stage == point:
            if failure_reason == "deadline":
                now = 100.0
            if failure_reason == "cancel":
                cancelled = True
            raise errors[failure_reason]

    def validate(fountain):
        fail_at("validate")
        return FountainParser.parse(fountain)

    def analyze(candidate):
        calls.append(candidate.fountain)
        fail_at("analyze")
        return candidate_analysis

    def verify(adaptation, analysis_context, **kwargs):
        assert kwargs["allow_revision"] is False
        assert analysis_context["metadata"]["title"] == "Candidate"
        fail_at("verify")
        return adaptation

    class Cancelled(Exception):
        pass

    def ensure_active():
        if cancelled:
            raise Cancelled

    monkeypatch.setattr(ingestion, "monotonic", lambda: now)
    monkeypatch.setattr(narrative_adaptation, "monotonic", lambda: now)
    service.verify_after_analysis = verify

    def adjust():
        return ingestion._adjust_verified_generation_duration(
            service,
            baseline,
            analysis,
            parsed,
            validate_candidate=validate,
            analyze_candidate=analyze,
            ensure_not_cancelled=ensure_active,
            deadline=100.0,
        )

    if failure_reason in {"reference", "connection", "deadline", "cancel"}:
        expected = {
            "reference": NarrativeAdaptationError,
            "connection": ConnectionError,
            "deadline": narrative_adaptation.NarrativeAdaptationTimeout,
            "cancel": Cancelled,
        }
        with pytest.raises(expected[failure_reason]):
            adjust()
    else:
        result, chosen_analysis, chosen_parsed = adjust()
        assert result.duration_revision_attempted and result.revision_count[1] == 1
        assert result.fountain == baseline.fountain
        assert chosen_analysis is analysis and chosen_parsed is parsed
        assert result.duration_reason_codes == ("no_safe_improvement",)
    assert len(calls) == analysis_calls


def _duration_case_fixture():
    import json
    from pathlib import Path

    return json.loads((Path(__file__).parent / "fixtures/import_duration_cases.json").read_text(encoding="utf-8"))


@pytest.mark.parametrize(
    ("case_id", "notes"),
    [
        ("ja-cause", []),
        ("en-quiet", ["The conflicting requests were resolved by preserving the scene's outcome."]),
        ("en-short", []),
    ],
)
def test_policy_allows_planned_omissions_and_excludes_cards_for_omitted_speakers(case_id, notes):
    case = next(case for case in _duration_case_fixture() if case["id"] == case_id)
    client = FakeNarrativeClient()
    original_plan = client.plan_scenes

    def plan(dag, *args, **kwargs):
        result = original_plan(dag, *args, **kwargs)
        retained, omitted = dag.events
        result.story_plan.important_event_ids = [retained.event_id]
        scene = result.planned_scenes[0]
        scene.omitted_event_ids = [omitted.event_id]
        scene.omitted_event_reasons = {omitted.event_id: "The concise edition follows the first thread."}
        result.planned_scenes = [scene]
        result.generation_notes = notes
        return result

    def write(scene, context, **kwargs):
        return f"{scene.heading}\n\n@アリス\n{case['passages'][0]}"

    client.plan_scenes = plan
    client.write_scene = write
    source = "\n\n".join(case["passages"])
    policy = _duration_policy(case["minutes"], case["instructions"])
    service = NarrativeAdaptationService(client, _make_test_config())
    result = service.adapt_text(source, generation_policy=policy, source_language=case["language"])
    verified = service.verify_after_analysis(result, {})
    assert client.verified_scenes == [1]
    assert client.revision_requests == []
    assert verified.story_plan.important_event_ids == ["ev_0001"]
    assert verified.planned_scenes[0].omitted_event_ids == ["ev_0002"]
    assert [c.character_name for c in verified.source_character_cards] == ["アリス"]
    assert verified.generation_notes == tuple(notes)


def test_fountain_windows_end_at_empty_lines_when_the_boundary_fits():
    from narravant.services.narrative_adaptation import _text_reader_ranges

    assert _text_reader_ranges("abc\n\n@A\nspeech.\n\nrest", 10, 5, "fountain") == [
        (0, 5),
        (5, 15),
        (10, 17),
        (17, 21),
    ]


@pytest.mark.parametrize(
    ("minutes", "lengths", "has_hint"),
    [(150, (600, 600, 550), False), (10, (2000, 2000, 2000), True)],
)
def test_generated_scene_hints_reflect_ceiling_only_when_source_would_exceed_it(minutes, lengths, has_hint):
    client = FakeNarrativeClient()

    def read(text, anchor, **kwargs):
        return [
            ReaderCandidateEvent(
                summary=f"合成場面 {n}",
                source_anchor=SourceAnchor.text(start, start + size),
                character_states={"アリス": "立っている", "ウサギ": "待っている"},
            )
            for n, (start, size) in enumerate(zip((0, lengths[0], sum(lengths[:2])), lengths, strict=True))
        ]

    original_plan = client.plan_scenes

    def plan(dag, *args, **kwargs):
        result = original_plan(dag, *args, **kwargs)
        for index, scene in enumerate(result.planned_scenes):
            scene.retained_event_ids = [dag.events[index].event_id]
        return result

    client.read_text_window = read
    client.plan_scenes = plan
    config = _make_test_config().model_copy(update={"text_reader_source_unit_max_characters": 9000})
    service = NarrativeAdaptationService(client, config)
    result = service.adapt_text("あ" * sum(lengths), source_language="ja", generation_policy=_duration_policy(minutes))
    hints = [context.duration_budget.ja_characters_hint for context in result.scene_contexts.values()]
    assert all((hint is not None) == has_hint for hint in hints)


def test_giant_fountain_block_keeps_reader_offsets_and_collapses_overlap():
    client = FakeNarrativeClient()
    read = client.read_text_window
    captured = []

    def read_overlap(text, anchor, **kwargs):
        captured.append((text, anchor, kwargs["source_format"]))
        if len(captured) == 1:
            events = read(text, anchor, **kwargs)
            duplicates.append(events[1])
            return events
        if len(captured) == 2:
            return [
                duplicates[0].model_copy(update={"source_anchor": SourceAnchor.text(anchor.start, anchor.start + 1)})
            ]
        return None

    duplicates = []
    client.read_text_window = read_overlap
    config = _make_test_config().model_copy(
        update={
            "text_reader_source_unit_max_characters": 200,
            "text_reader_source_unit_overlap_characters": 50,
        }
    )
    service = NarrativeAdaptationService(client, config)
    source = "INT. 倉庫 #1#\n\n@アリス\n" + "扉を調べていました。" * 100
    result = service.adapt_script(source, generation_policy=_duration_policy(10))
    assert len(result.story_events) == 2
    assert all(text == source[anchor.start : anchor.end] and fmt == "fountain" for text, anchor, fmt in captured)
    assert captured[-1][1].end == len(source)
    assert result.story_events[1].source_anchor == duplicates[0].source_anchor


def test_fountain_budget_counts_only_complete_spoken_turns_within_the_anchor():
    from narravant.core.fountain import FountainParser
    from narravant.domain.import_duration import SceneSourceSize
    from narravant.services.narrative_adaptation import _scene_source_size

    text = "Title: Ignore me\n\nINT. ROOM #1#\n\n@ALICE\n(quietly)\nHello there.\n\n[[silent notes]]\n"
    parsed = FountainParser.parse(text)
    source = SourceContext.from_text(text, ())

    def context(start, end):
        event = StoryEvent(event_id="a", summary="Greeting", source_anchor=SourceAnchor.text(start, end))
        return SceneContext(1, (), (event,), ())

    assert _scene_source_size(context(0, len(text)), source, parsed) == SceneSourceSize(1, 0, 2)
    assert _scene_source_size(context(text.index("there"), len(text)), source, parsed) == SceneSourceSize(1, None, None)


def test_duration_candidate_uses_at_most_eight_top_level_calls_for_three_scenes():
    from time import monotonic

    from narravant.core.fountain import FountainParser
    from narravant.services.ingestion import _adjust_verified_generation_duration
    from narravant.services.vertex_analysis import CanonicalAnalysis

    client = FakeNarrativeClient()
    service, baseline = _overlong_generated_draft(client)
    calls = []
    candidate_analysis = CanonicalAnalysis({"title": "Candidate"}, {}, [], [])
    verify_scene = client.verify_scene

    def verify(*args, **kwargs):
        calls.append("verify")
        return verify_scene(*args, **kwargs)

    def revise(plan, *args, **kwargs):
        calls.append("revise")
        return f"{plan.heading}\n\n@アリス\n扉まで走った。"

    def analyze(_):
        calls.append("analyze")
        return candidate_analysis

    client.verify_scene = verify
    client.revise_scene = revise
    candidate, analysis, parsed = _adjust_verified_generation_duration(
        service,
        baseline,
        CanonicalAnalysis({"title": "Baseline"}, {}, [], []),
        FountainParser.parse(baseline.fountain),
        validate_candidate=FountainParser.parse,
        analyze_candidate=analyze,
        ensure_not_cancelled=lambda: None,
        deadline=monotonic() + 10,
    )
    assert len(candidate.fountain) < len(baseline.fountain)
    assert candidate.duration_revision_attempted and candidate.revision_count[1] == 1
    assert candidate.duration_reason_codes == ()
    assert analysis is candidate_analysis and parsed.source_fountain == candidate.fountain.strip()
    assert calls == ["revise", "verify", "verify", "verify", "analyze", "verify", "verify", "verify"]


@pytest.mark.parametrize("codes, expected", [(("ja", "en"), "und"), (("und", "en"), "en"), (("und", "und"), "und")])
def test_pdf_language_uses_only_model_decisions_for_story_pages(codes, expected):
    client = FakeNarrativeClient()
    windows = iter([
        (PdfWindowKind.NO_STORY_CONTENT, "ja"),
        (PdfWindowKind.NARRATIVE_PROSE, codes[0]),
        (PdfWindowKind.NARRATIVE_PROSE, codes[1]),
    ])

    def classify(window, **kwargs):
        kind, language = next(windows)
        return PdfWindowClassification(window=window, kind=kind, source_language=language)

    client.classify_pdf_window = classify
    config = _make_test_config().model_copy(update={"pdf_classifier_page_window": 1})
    classified = NarrativeAdaptationService(client, config).classify_pdf(_create_synthetic_pdf(page_count=3))
    assert classified.source_language == expected
