"""Narrative adaptation domain models, PDF page windowing, and causal plot DAG."""

from __future__ import annotations

import logging
import re
import unicodedata
from bisect import bisect_left, bisect_right
from collections import defaultdict, deque
from collections.abc import Callable, Iterator, Sequence
from concurrent.futures import FIRST_EXCEPTION, CancelledError, ThreadPoolExecutor, wait
from dataclasses import dataclass, field, replace
from enum import StrEnum
from io import BytesIO
from itertools import batched
from threading import Event, Lock
from time import monotonic
from typing import Annotated, Literal, Protocol

from pydantic import BaseModel, ConfigDict, Field, model_validator
from pypdf import PdfReader, PdfWriter

from narravant.core.content_language import (
    ContentLanguageMismatch,
    SourceLanguage,
    infer_audible_source_language,
    infer_source_language,
    validate_text_language,
)
from narravant.core.fountain import FountainParser, ParsedScript, normalize_speaker_name
from narravant.core.generated_fountain import (
    GeneratedFountainCueError,
    combined_speaker_passages,
    strip_unknown_generated_fountain_tags,
    validate_generated_fountain_cues,
)
from narravant.core.speech_notation import SpeechNotationError, parse_speech_notation, spoken_turns
from narravant.domain.import_duration import (
    GenerationPolicy,
    GenerationReason,
    SceneDurationBudget,
    SceneDurationFeedback,
    SceneSourceSize,
)
from narravant.services.import_duration import build_scene_duration_budgets, count_source_units, estimate_duration

logger = logging.getLogger(__name__)


PLAN_FAILURE_REASONS = frozenset({
    "plan_schema", "plan_scene_sequence", "plan_characters", "plan_event_reference",
    "plan_presentation_order", "plan_event_coverage", "plan_source_coverage", "plan_dependency",
})


class NarrativeAdaptationTimeout(TimeoutError):
    """The shared processing deadline elapsed during adaptation."""


GenerationNote = Annotated[str, Field(min_length=1, max_length=200)]
SourceFormat = Literal["prose", "fountain"]


class NarrativeAdaptationError(RuntimeError):
    """Raised when narrative adaptation fails or classification is inconclusive."""

    def __init__(
        self, code: str, message: str | None = None, *, context: dict[str, object] | None = None,
    ) -> None:
        super().__init__(message or code)
        self.code = code
        self.message = message or code
        self.context = context

    @classmethod
    def scene_failure(
        cls, reason: str, scene_number: int, revision_count: int, max_retries: int,
        issues: Sequence[QualityIssue] = (),
    ) -> NarrativeAdaptationError:
        """Return a displayable stop reason without source text or free-form descriptions."""
        return cls(
            "ADAPTATION_VERIFICATION_FAILED",
            context={
                "reason": reason,
                "scene_number": scene_number,
                "revision_count": revision_count,
                "max_retries": max_retries,
                "issue_types": sorted({issue.issue_type for issue in issues}),
            },
        )


    @classmethod
    def plan_failure(cls, reason: str, scene_number: int | None = None) -> NarrativeAdaptationError:
        """原稿・ID・人物名を含まない計画検証の停止理由を返す。"""
        context: dict[str, object] = {
            "reason": reason if reason in PLAN_FAILURE_REASONS else "plan_schema",
            "phase": "planning",
        }
        if scene_number is not None:
            context["scene_number"] = scene_number
        return cls("ADAPTATION_VERIFICATION_FAILED", context=context)


class SourceKind(StrEnum):
    SCREENPLAY = "SCREENPLAY"
    NARRATIVE_PROSE = "NARRATIVE_PROSE"


class TextSourceClassification(BaseModel):
    model_config = ConfigDict(extra="forbid")
    source_type: SourceKind
    source_title: str | None = None
    source_author: str | None = None


class PdfWindowKind(StrEnum):
    SCREENPLAY_EVIDENCE = "screenplay_evidence"
    NARRATIVE_PROSE = "narrative_prose"
    NO_STORY_CONTENT = "no_story_content"
    INCONCLUSIVE = "inconclusive"


class SourceAnchor(BaseModel):
    """Text offset or PDF page range locating content in the source document."""

    model_config = ConfigDict(extra="forbid")
    kind: Literal["text", "pdf"]
    start_offset: int | None = None
    end_offset: int | None = None
    start_page: int | None = None
    end_page: int | None = None

    @classmethod
    def text(cls, start: int, end: int) -> SourceAnchor:
        return cls(kind="text", start_offset=start, end_offset=end)

    @classmethod
    def pdf(cls, start_page: int, end_page: int) -> SourceAnchor:
        return cls(kind="pdf", start_page=start_page, end_page=end_page)

    @property
    def start(self) -> int:
        if self.kind == "text":
            return self.start_offset if self.start_offset is not None else 0
        return self.start_page if self.start_page is not None else 1

    @property
    def end(self) -> int:
        if self.kind == "text":
            return self.end_offset if self.end_offset is not None else 0
        return self.end_page if self.end_page is not None else 1


class SourceUnit(BaseModel):
    """A bounded segment of source material assigned a stable server-managed ID."""

    model_config = ConfigDict(extra="forbid")
    unit_id: str = Field(min_length=1)
    source_anchor: SourceAnchor


class ReaderCandidateEvent(BaseModel):
    """Raw event returned from a Reader window prior to deduplication and ID assignment."""

    model_config = ConfigDict(extra="forbid")
    summary: str = Field(min_length=1)
    source_anchor: SourceAnchor
    character_states: dict[str, str] = Field(default_factory=dict)
    character_traits: dict[str, str] = Field(default_factory=dict)
    knowledge_changes: dict[str, str] = Field(default_factory=dict)
    relationship_changes: dict[str, str] = Field(default_factory=dict)
    location_time: str | None = None
    foreshadowing_candidates: list[str] = Field(default_factory=list)


class StoryEvent(BaseModel):
    """Deduplicated narrative event with deterministic server-assigned ID."""

    model_config = ConfigDict(extra="forbid")
    event_id: str = Field(min_length=1)
    summary: str = Field(min_length=1)
    source_anchor: SourceAnchor
    character_states: dict[str, str] = Field(default_factory=dict)
    character_traits: dict[str, str] = Field(default_factory=dict)
    knowledge_changes: dict[str, str] = Field(default_factory=dict)
    relationship_changes: dict[str, str] = Field(default_factory=dict)
    location_time: str | None = None
    foreshadowing_candidates: list[str] = Field(default_factory=list)


class PdfPageWindow(BaseModel):
    """A bounded in-memory PDF slice for classification or reading."""

    model_config = ConfigDict(extra="forbid")
    start_page: int = Field(ge=1)
    end_page: int = Field(ge=1)
    pdf_bytes: bytes


class PdfWindowClassification(BaseModel):
    """Classification result for a single PDF page window."""

    model_config = ConfigDict(extra="forbid")
    window: PdfPageWindow
    kind: PdfWindowKind


class ReaderWindowResult(BaseModel):
    """Reader structured output for a single PDF window."""

    model_config = ConfigDict(extra="forbid")
    window: PdfPageWindow
    candidate_events: list[ReaderCandidateEvent]
    candidate_source_units: list[SourceUnit] = Field(default_factory=list)


class MergedPdfReaderData(BaseModel):
    """Deduplicated events and source units across all Reader windows."""

    model_config = ConfigDict(extra="forbid")
    events: list[StoryEvent]
    source_units: list[SourceUnit]


CausalStrength = Literal["high", "medium", "low"]
STRENGTH_RANK: dict[CausalStrength, int] = {"high": 3, "medium": 2, "low": 1}


class CausalEdge(BaseModel):
    """Directed causal relationship between two narrative events."""

    model_config = ConfigDict(extra="forbid")
    from_node_id: str = Field(min_length=1)
    to_node_id: str = Field(min_length=1)
    strength: CausalStrength = "medium"


class CausalPlotGraph(BaseModel):
    """A directed acyclic graph (DAG) of story events and causal connections."""

    model_config = ConfigDict(extra="forbid")
    events: list[StoryEvent]
    edges: list[CausalEdge]

    def breadth_first_event_ids(self) -> list[str]:
        """Linearize events level-by-level using Kahn's algorithm."""
        event_map = {event.event_id: event for event in self.events}
        in_degree: dict[str, int] = {event.event_id: 0 for event in self.events}
        adjacency: dict[str, list[str]] = defaultdict(list)

        for edge in self.edges:
            if edge.from_node_id in in_degree and edge.to_node_id in in_degree:
                adjacency[edge.from_node_id].append(edge.to_node_id)
                in_degree[edge.to_node_id] += 1

        ordered_event_ids: list[str] = []
        current_layer = [event_id for event_id, degree in in_degree.items() if degree == 0]
        # Sort initial layer by (source position, event_id)
        current_layer.sort(key=lambda eid: (event_map[eid].source_anchor.start, eid))

        while current_layer:
            ordered_event_ids.extend(current_layer)
            next_layer: list[str] = []
            for u in current_layer:
                for v in adjacency[u]:
                    in_degree[v] -= 1
                    if in_degree[v] == 0:
                        next_layer.append(v)
            next_layer.sort(key=lambda eid: (event_map[eid].source_anchor.start, eid))
            current_layer = next_layer

        # If any disconnected components or cycles remain, append unvisited nodes deterministically
        visited = set(ordered_event_ids)
        unvisited = [event.event_id for event in self.events if event.event_id not in visited]
        unvisited.sort(key=lambda eid: (event_map[eid].source_anchor.start, eid))
        ordered_event_ids.extend(unvisited)

        return ordered_event_ids


class PlannedScene(BaseModel):
    """Outline representation of a single adapted scene."""

    model_config = ConfigDict(extra="forbid")
    scene_number: int = Field(ge=1)
    heading: str = Field(min_length=1)
    source_unit_ids: list[str] = Field(min_length=1)
    retained_event_ids: list[str] = Field(min_length=1)
    omitted_event_ids: list[str] = Field(default_factory=list)
    omitted_event_reasons: dict[str, str] = Field(default_factory=dict)
    purpose: str = Field(min_length=1)
    characters: list[str] = Field(min_length=1)
    causal_notes: str = Field(min_length=1)
    dependency_scene_numbers: list[int] = Field(default_factory=list)

    @model_validator(mode="after")
    def omitted_events_have_reasons(self) -> PlannedScene:
        if set(self.omitted_event_reasons) != set(self.omitted_event_ids):
            raise ValueError("omitted_event_reasons_must_match_omitted_event_ids")
        if any(not reason.strip() for reason in self.omitted_event_reasons.values()):
            raise ValueError("omitted_event_reason_required")
        return self


SOURCE_TURNING_POINT_LABELS = {
    1: "Opportunity",
    2: "Change of Plans",
    3: "Point of No Return",
    4: "Major Setback",
    5: "Climax",
}


class SourceTurningPoint(BaseModel):
    """原作上の転換点。完成稿の scene 番号付き分析とは別の内部計画。"""

    model_config = ConfigDict(extra="forbid")
    tp_number: int = Field(ge=1, le=5)
    label: str = Field(min_length=1)
    availability: Literal["identified", "not_applicable"]
    event_ids: list[str] = Field(default_factory=list)
    evidence: list[SourceAnchor] = Field(default_factory=list)
    change: str | None = None
    reason: str | None = None

    @model_validator(mode="after")
    def validate_evidence(self) -> SourceTurningPoint:
        if self.label != SOURCE_TURNING_POINT_LABELS[self.tp_number]:
            raise ValueError("source_turning_point_label_mismatch")
        if len(set(self.event_ids)) != len(self.event_ids):
            raise ValueError("duplicate_source_turning_point_event_id")
        if self.availability == "identified":
            if not self.event_ids or not self.evidence or not self.change or self.reason is not None:
                raise ValueError("identified_source_turning_point_requires_evidence")
        elif self.event_ids or self.evidence or self.change or not (self.reason and self.reason.strip()):
            raise ValueError("not_applicable_source_turning_point_requires_reason")
        return self


class CharacterKnowledge(BaseModel):
    """原作由来の恒常的特徴と、イベント単位の知識・関係・状態を分けて保持する。"""

    model_config = ConfigDict(extra="forbid")
    character_name: str = Field(min_length=1)
    evidence_event_ids: list[str] = Field(min_length=1)
    defining_traits: list[str] = Field(default_factory=list)
    state_by_event: dict[str, str] = Field(default_factory=dict)
    knowledge_by_event: dict[str, str] = Field(default_factory=dict)
    relationship_by_event: dict[str, str] = Field(default_factory=dict)

    @model_validator(mode="after")
    def validate_event_evidence(self) -> CharacterKnowledge:
        if (
            len(set(self.evidence_event_ids)) != len(self.evidence_event_ids)
            or not set(self.state_by_event) <= set(self.evidence_event_ids)
            or not set(self.knowledge_by_event) <= set(self.evidence_event_ids)
            or not set(self.relationship_by_event) <= set(self.evidence_event_ids)
        ):
            raise ValueError("character_knowledge_event_evidence_mismatch")
        return self


@dataclass(frozen=True)
class SourceCharacterCard:
    """声の特徴に使う、原作で裏付けられた恒常的な人物情報だけを保持する。"""

    character_name: str
    defining_traits: tuple[str, ...]


class QualityIssue(BaseModel):
    """原文・保持条件に紐づく、場面内で修正可能な品質指摘。"""

    model_config = ConfigDict(extra="forbid")
    scene_number: int = Field(ge=1)
    issue_type: Literal[
        "event_omission",
        "motivation_change",
        "knowledge_boundary",
        "speaker_attribution",
        "ending_change",
        "foreshadowing_mismatch",
        "source_contradiction",
        "fountain_invalid",
    ]
    severity: Literal["major", "minor"]
    event_ids: list[str] = Field(default_factory=list)
    source_anchors: list[SourceAnchor] = Field(default_factory=list)
    preservation_condition: str = Field(min_length=1)
    description: str = Field(min_length=1)
    revision_direction: str = Field(min_length=1)

    @model_validator(mode="after")
    def validate_grounding(self) -> QualityIssue:
        if not self.event_ids and not self.source_anchors:
            raise ValueError("quality_issue_requires_source_evidence")
        if any(not event_id.strip() for event_id in self.event_ids):
            raise ValueError("quality_issue_event_ids_must_be_non_empty")
        if len(set(self.event_ids)) != len(self.event_ids):
            raise ValueError("quality_issue_event_ids_must_be_unique")
        if len({anchor.model_dump_json() for anchor in self.source_anchors}) != len(self.source_anchors):
            raise ValueError("quality_issue_source_anchors_must_be_unique")
        return self


class ForeshadowingPlan(BaseModel):
    model_config = ConfigDict(extra="forbid")
    setup_event_id: str = Field(min_length=1)
    payoff_event_id: str | None = None
    description: str = Field(min_length=1)


class StoryPlan(BaseModel):
    """原作の出来事・転換点・動機・主題・結末と提示順を持つ一時計画。"""

    model_config = ConfigDict(extra="forbid")
    turning_points: list[SourceTurningPoint] = Field(min_length=5, max_length=5)
    important_event_ids: list[str] = Field(min_length=1)
    character_motivations: dict[str, str] = Field(default_factory=dict)
    central_theme: str = Field(min_length=1)
    intended_outcome: str = Field(min_length=1)
    foreshadowings: list[ForeshadowingPlan] = Field(default_factory=list)
    presentation_order_event_ids: list[str] = Field(min_length=1)

    @model_validator(mode="after")
    def validate_turning_point_order(self) -> StoryPlan:
        if [point.tp_number for point in self.turning_points] != [1, 2, 3, 4, 5]:
            raise ValueError("source_turning_points_must_be_ordered_1_to_5")
        if len(set(self.important_event_ids)) != len(self.important_event_ids):
            raise ValueError("duplicate_important_event_id")
        if len(set(self.presentation_order_event_ids)) != len(self.presentation_order_event_ids):
            raise ValueError("duplicate_presentation_order_event_id")
        return self


class NarrativePlan(BaseModel):
    model_config = ConfigDict(arbitrary_types_allowed=True)
    story_plan: StoryPlan
    character_knowledge: list[CharacterKnowledge]
    planned_scenes: list[PlannedScene]
    generation_notes: list[GenerationNote] = Field(default_factory=list, max_length=8, repr=False)


@dataclass(frozen=True)
class ResolvedSourceMaterial:
    """An exact in-memory text span or PDF page range resolved from the original source."""

    source_anchor: SourceAnchor
    content: str | bytes = field(repr=False)


@dataclass(frozen=True)
class SceneContext:
    """原文、恒常的な人物カード、場面までの状態、継続に必要な先行場面を保持する。"""

    scene_number: int
    source_unit_ids: tuple[str, ...]
    retained_events: tuple[StoryEvent, ...]
    source_material: tuple[ResolvedSourceMaterial, ...] = field(repr=False)
    character_knowledge: tuple[CharacterKnowledge, ...] = field(default=(), repr=False)
    unresolved_foreshadowings: tuple[ForeshadowingPlan, ...] = field(default=(), repr=False)
    related_previous_scenes: tuple[tuple[int, str], ...] = field(default=(), repr=False)
    generation_policy: GenerationPolicy | None = None
    duration_budget: SceneDurationBudget | None = None


@dataclass(frozen=True)
class SourceContext:
    """In-memory original source and its server-managed source-unit index."""

    source_text: str | None = field(repr=False)
    source_pdf: bytes | None = field(repr=False)
    source_units: tuple[SourceUnit, ...]
    page_count: int | None = None

    def __post_init__(self) -> None:
        if (self.source_text is None) == (self.source_pdf is None):
            raise NarrativeAdaptationError("ADAPTATION_VERIFICATION_FAILED")

        if self.source_text is not None:
            if self.page_count is not None:
                raise NarrativeAdaptationError("ADAPTATION_VERIFICATION_FAILED")
        else:
            try:
                actual_page_count = len(PdfReader(BytesIO(self.source_pdf or b""), strict=True).pages)
            except Exception as exc:
                raise NarrativeAdaptationError("ADAPTATION_VERIFICATION_FAILED") from exc
            if actual_page_count < 1 or self.page_count not in (None, actual_page_count):
                raise NarrativeAdaptationError("ADAPTATION_VERIFICATION_FAILED")
            object.__setattr__(self, "page_count", actual_page_count)

        unit_ids: set[str] = set()
        for unit in self.source_units:
            if not unit.unit_id.strip() or unit.unit_id in unit_ids:
                raise NarrativeAdaptationError("ADAPTATION_VERIFICATION_FAILED")
            unit_ids.add(unit.unit_id)
            self._validate_anchor(unit.source_anchor)

    @classmethod
    def from_text(cls, source_text: str, source_units: Sequence[SourceUnit]) -> SourceContext:
        return cls(source_text=source_text, source_pdf=None, source_units=tuple(source_units))

    @classmethod
    def from_pdf(cls, source_pdf: bytes, source_units: Sequence[SourceUnit]) -> SourceContext:
        return cls(source_text=None, source_pdf=source_pdf, source_units=tuple(source_units))

    def _validate_anchor(self, anchor: SourceAnchor) -> None:
        if anchor.kind == "text":
            if (
                self.source_text is None
                or anchor.start_offset is None
                or anchor.end_offset is None
                or anchor.start_page is not None
                or anchor.end_page is not None
                or anchor.start_offset < 0
                or anchor.end_offset <= anchor.start_offset
                or anchor.end_offset > len(self.source_text)
            ):
                raise NarrativeAdaptationError("ADAPTATION_VERIFICATION_FAILED")
            return

        if (
            self.source_pdf is None
            or self.page_count is None
            or anchor.start_page is None
            or anchor.end_page is None
            or anchor.start_offset is not None
            or anchor.end_offset is not None
            or anchor.start_page < 1
            or anchor.end_page < anchor.start_page
            or anchor.end_page > self.page_count
        ):
            raise NarrativeAdaptationError("ADAPTATION_VERIFICATION_FAILED")

    @staticmethod
    def _contains(outer: SourceAnchor, inner: SourceAnchor) -> bool:
        return outer.kind == inner.kind and outer.start <= inner.start and inner.end <= outer.end

    @staticmethod
    def _merge_anchors(anchors: Sequence[SourceAnchor]) -> tuple[SourceAnchor, ...]:
        ordered = sorted(anchors, key=lambda anchor: (anchor.start, anchor.end))
        merged: list[SourceAnchor] = []
        for anchor in ordered:
            if merged and anchor.start <= merged[-1].end:
                current = merged[-1]
                end = max(current.end, anchor.end)
                merged[-1] = (
                    SourceAnchor.text(current.start, end)
                    if current.kind == "text"
                    else SourceAnchor.pdf(current.start, end)
                )
            else:
                merged.append(anchor)
        return tuple(merged)

    def resolve_anchor(self, anchor: SourceAnchor) -> str | bytes:
        self._validate_anchor(anchor)
        if anchor.kind == "text":
            assert self.source_text is not None
            assert anchor.start_offset is not None and anchor.end_offset is not None
            return self.source_text[anchor.start_offset : anchor.end_offset]

        assert self.source_pdf is not None
        assert anchor.start_page is not None and anchor.end_page is not None
        reader = PdfReader(BytesIO(self.source_pdf), strict=True)
        writer = PdfWriter()
        for page_number in range(anchor.start_page - 1, anchor.end_page):
            writer.add_page(reader.pages[page_number])
        buffer = BytesIO()
        writer.write(buffer)
        return buffer.getvalue()

    def resolve_scene(self, plan: PlannedScene, story_events: Sequence[StoryEvent]) -> SceneContext:
        units_by_id = {unit.unit_id: unit for unit in self.source_units}
        events_by_id: dict[str, StoryEvent] = {}
        all_units = tuple(self.source_units)

        for event in story_events:
            if not event.event_id or event.event_id in events_by_id:
                raise NarrativeAdaptationError("ADAPTATION_VERIFICATION_FAILED")
            self._validate_anchor(event.source_anchor)
            if not any(self._contains(unit.source_anchor, event.source_anchor) for unit in all_units):
                raise NarrativeAdaptationError("ADAPTATION_VERIFICATION_FAILED")
            events_by_id[event.event_id] = event

        if len(set(plan.source_unit_ids)) != len(plan.source_unit_ids):
            raise NarrativeAdaptationError("ADAPTATION_VERIFICATION_FAILED")
        try:
            selected_units = tuple(units_by_id[unit_id] for unit_id in plan.source_unit_ids)
        except KeyError as exc:
            raise NarrativeAdaptationError("ADAPTATION_VERIFICATION_FAILED") from exc

        referenced_event_ids = (*plan.retained_event_ids, *plan.omitted_event_ids)
        if len(set(referenced_event_ids)) != len(referenced_event_ids) or any(
            event_id not in events_by_id for event_id in referenced_event_ids
        ):
            raise NarrativeAdaptationError("ADAPTATION_VERIFICATION_FAILED")

        retained_events = tuple(events_by_id[event_id] for event_id in plan.retained_event_ids)
        if any(
            not any(self._contains(unit.source_anchor, event.source_anchor) for unit in selected_units)
            for event in retained_events
        ):
            raise NarrativeAdaptationError("ADAPTATION_VERIFICATION_FAILED")

        materials = tuple(
            ResolvedSourceMaterial(anchor, self.resolve_anchor(anchor))
            for anchor in self._merge_anchors([unit.source_anchor for unit in selected_units])
        )
        return SceneContext(
            scene_number=plan.scene_number,
            source_unit_ids=tuple(plan.source_unit_ids),
            retained_events=retained_events,
            source_material=materials,
        )


@dataclass(frozen=True)
class AdaptationResult:
    """Transient result retained only while the current Import is being processed."""

    fountain: str
    source_context: SourceContext
    story_plan: StoryPlan | None = field(default=None, repr=False)
    story_events: tuple[StoryEvent, ...] = field(default=(), repr=False)
    character_knowledge: tuple[CharacterKnowledge, ...] = field(default=(), repr=False)
    planned_scenes: tuple[PlannedScene, ...] = ()
    scene_contexts: dict[int, SceneContext] = field(default_factory=dict, repr=False)
    scene_fountains: dict[int, str] = field(default_factory=dict)
    revision_count: dict[int, int] = field(default_factory=dict)
    source_language: SourceLanguage = "und"
    generation_policy: GenerationPolicy | None = None
    duration_revision_attempted: bool = False
    duration_reason_codes: tuple[GenerationReason, ...] = ()
    generation_notes: tuple[str, ...] = field(default=(), repr=False)

    @property
    def source_character_cards(self) -> tuple[SourceCharacterCard, ...]:
        """場面固有の状態を除き、原作にある恒常的な人物情報だけを返す。"""
        speakers = None
        if self.generation_policy is not None:
            speakers = {
                normalize_speaker_name(name) for name in FountainParser.parse(self.fountain).dialogue_character_names()
            }
        return tuple(
            SourceCharacterCard(
                character_name=card.character_name,
                defining_traits=tuple(card.defining_traits),
            )
            for card in self.character_knowledge
            if speakers is None or normalize_speaker_name(card.character_name) in speakers
        )


def _build_character_knowledge(events: Sequence[StoryEvent]) -> list[CharacterKnowledge]:
    evidence_event_ids: defaultdict[str, list[str]] = defaultdict(list)
    defining_traits: defaultdict[str, list[str]] = defaultdict(list)
    state_by_event: defaultdict[str, dict[str, str]] = defaultdict(dict)
    knowledge_by_event: defaultdict[str, dict[str, str]] = defaultdict(dict)
    relationship_by_event: defaultdict[str, dict[str, str]] = defaultdict(dict)

    for event in events:
        character_names = (
            set(event.character_traits)
            | set(event.character_states)
            | set(event.knowledge_changes)
            | set(event.relationship_changes)
        )
        for character_name in character_names:
            if event.event_id not in evidence_event_ids[character_name]:
                evidence_event_ids[character_name].append(event.event_id)
        for character_name, value in event.character_traits.items():
            if value and value not in defining_traits[character_name]:
                defining_traits[character_name].append(value)
        for character_name, value in event.character_states.items():
            if value:
                state_by_event[character_name][event.event_id] = value
        for character_name, value in event.knowledge_changes.items():
            if value:
                knowledge_by_event[character_name][event.event_id] = value
        for character_name, value in event.relationship_changes.items():
            if value:
                relationship_by_event[character_name][event.event_id] = value

    return [
        CharacterKnowledge(
            character_name=character_name,
            evidence_event_ids=evidence_event_ids[character_name],
            defining_traits=defining_traits[character_name],
            state_by_event=state_by_event[character_name],
            knowledge_by_event=knowledge_by_event[character_name],
            relationship_by_event=relationship_by_event[character_name],
        )
        for character_name in sorted(evidence_event_ids)
    ]


def _validate_narrative_plan(
    plan: NarrativePlan,
    source_context: SourceContext,
    events: Sequence[StoryEvent],
    source_character_knowledge: Sequence[CharacterKnowledge],
) -> None:
    event_map = {event.event_id: event for event in events}
    unit_map = {unit.unit_id: unit for unit in source_context.source_units}
    scene_numbers = [scene.scene_number for scene in plan.planned_scenes]
    if not plan.planned_scenes or scene_numbers != list(range(1, len(scene_numbers) + 1)):
        raise NarrativeAdaptationError.plan_failure("plan_scene_sequence")

    source_character_names = {item.character_name for item in source_character_knowledge}
    planned_character_names = {item.character_name for item in plan.character_knowledge}
    if (
        planned_character_names != source_character_names
        or len(plan.character_knowledge) != len(source_character_names)
    ):
        raise NarrativeAdaptationError.plan_failure("plan_characters")
    for knowledge in plan.character_knowledge:
        evidence_ids = set(knowledge.evidence_event_ids)
        if (
            not evidence_ids <= event_map.keys()
            or not set(knowledge.state_by_event) <= evidence_ids
            or not set(knowledge.knowledge_by_event) <= evidence_ids
            or not set(knowledge.relationship_by_event) <= evidence_ids
        ):
            raise NarrativeAdaptationError.plan_failure("plan_event_reference")

    story_plan = plan.story_plan
    all_event_ids = set(event_map)
    if set(story_plan.important_event_ids) - all_event_ids:
        raise NarrativeAdaptationError.plan_failure("plan_event_reference")
    if story_plan.presentation_order_event_ids != [event.event_id for event in events]:
        raise NarrativeAdaptationError.plan_failure("plan_presentation_order")
    if set(story_plan.character_motivations) - source_character_names:
        raise NarrativeAdaptationError.plan_failure("plan_characters")
    for turning_point in story_plan.turning_points:
        if not set(turning_point.event_ids) <= all_event_ids:
            raise NarrativeAdaptationError.plan_failure("plan_event_reference")
        expected_evidence = [event_map[event_id].source_anchor for event_id in turning_point.event_ids]
        if turning_point.evidence != expected_evidence:
            raise NarrativeAdaptationError.plan_failure("plan_event_reference")
    for foreshadowing in story_plan.foreshadowings:
        if foreshadowing.setup_event_id not in all_event_ids or (
            foreshadowing.payoff_event_id is not None and foreshadowing.payoff_event_id not in all_event_ids
        ):
            raise NarrativeAdaptationError.plan_failure("plan_event_reference")

    retained_event_ids: set[str] = set()
    omitted_event_ids: set[str] = set()
    omitted_event_counts: dict[str, int] = defaultdict(int)
    for scene in plan.planned_scenes:
        heading = scene.heading.strip()
        heading_valid, heading_number, heading_text = FountainParser.parse_scene_heading(heading)
        if (
            len(heading.splitlines()) != 1
            or not heading_valid
            or heading_number != scene.scene_number
            or not heading_text
            or not heading.endswith(f"#{scene.scene_number}#")
        ):
            raise NarrativeAdaptationError.plan_failure("plan_scene_sequence", scene.scene_number)
        if (
            len(set(scene.source_unit_ids)) != len(scene.source_unit_ids)
            or not set(scene.source_unit_ids) <= unit_map.keys()
        ):
            raise NarrativeAdaptationError.plan_failure("plan_source_coverage", scene.scene_number)
        if (
            len(set(scene.retained_event_ids)) != len(scene.retained_event_ids)
            or len(set(scene.omitted_event_ids)) != len(scene.omitted_event_ids)
            or not set(scene.retained_event_ids + scene.omitted_event_ids) <= all_event_ids
        ):
            raise NarrativeAdaptationError.plan_failure("plan_event_reference", scene.scene_number)
        if not set(scene.characters) <= source_character_names:
            raise NarrativeAdaptationError.plan_failure("plan_characters", scene.scene_number)
        if (
            any(dependency >= scene.scene_number or dependency < 1 for dependency in scene.dependency_scene_numbers)
            or len(set(scene.dependency_scene_numbers)) != len(scene.dependency_scene_numbers)
        ):
            raise NarrativeAdaptationError.plan_failure("plan_dependency", scene.scene_number)
        # resolve_sceneで初めて落ちる対応不正も、場面執筆前の計画修正へ返す。
        selected_units = [unit_map[unit_id] for unit_id in scene.source_unit_ids]
        if any(
            not any(source_context._contains(unit.source_anchor, event_map[event_id].source_anchor)
                    for unit in selected_units)
            for event_id in scene.retained_event_ids
        ):
            raise NarrativeAdaptationError.plan_failure("plan_source_coverage", scene.scene_number)
        retained_event_ids.update(scene.retained_event_ids)
        for event_id in scene.omitted_event_ids:
            omitted_event_ids.add(event_id)
            omitted_event_counts[event_id] += 1
    if (
        retained_event_ids & omitted_event_ids
        or any(count != 1 for count in omitted_event_counts.values())
        or not all_event_ids <= retained_event_ids | omitted_event_ids
        or not set(story_plan.important_event_ids) <= retained_event_ids
    ):
        raise NarrativeAdaptationError.plan_failure("plan_event_coverage")


class NarrativeAdaptationConfig(BaseModel):
    """Runtime configuration for the NarrativeAdaptationService."""

    model_config = ConfigDict(extra="forbid")
    text_reader_source_unit_max_characters: int = Field(ge=1)
    text_reader_source_unit_overlap_characters: int = Field(ge=0)
    pdf_classifier_page_window: int = Field(ge=1)
    pdf_reader_page_window: int = Field(ge=1)
    pdf_reader_page_overlap: int = Field(ge=0)
    reader_refinement_max_attempts: int = Field(ge=1)
    scene_regeneration_max_attempts: int = Field(ge=1)
    classification_max_output_tokens: int = Field(ge=1)
    reader_max_output_tokens: int = Field(ge=1)
    planning_max_output_tokens: int = Field(ge=1)
    scene_writing_max_output_tokens: int = Field(ge=1)
    verification_max_output_tokens: int = Field(ge=1)
    parallel_verification_scenes: int = Field(default=1, ge=1)

    @property
    def scene_regeneration_max_retries(self) -> int:
        """Convert the total attempt limit into the number of additional revisions."""
        return self.scene_regeneration_max_attempts - 1


def split_pdf_windows(source_pdf: bytes, page_window: int, overlap: int) -> list[PdfPageWindow]:
    """Slice a PDF into in-memory page windows without invoking text extraction."""
    reader = PdfReader(BytesIO(source_pdf), strict=True)
    total_pages = len(reader.pages)
    step = page_window - overlap
    if step <= 0:
        raise ValueError("overlap must be less than page_window")

    windows: list[PdfPageWindow] = []
    start_idx = 0
    while start_idx < total_pages:
        end_idx = min(start_idx + page_window, total_pages)
        writer = PdfWriter()
        for p in range(start_idx, end_idx):
            writer.add_page(reader.pages[p])
        buffer = BytesIO()
        writer.write(buffer)
        windows.append(
            PdfPageWindow(
                start_page=start_idx + 1,
                end_page=end_idx,
                pdf_bytes=buffer.getvalue(),
            )
        )
        if end_idx >= total_pages:
            break
        start_idx += step

    return windows


def aggregate_pdf_classifications(
    results: Sequence[PdfWindowClassification],
) -> SourceKind:
    """Screenplay-First aggregation of window classifications."""
    if not results:
        raise NarrativeAdaptationError("SOURCE_CLASSIFICATION_INCONCLUSIVE")

    if any(r.kind == PdfWindowKind.SCREENPLAY_EVIDENCE for r in results):
        return SourceKind.SCREENPLAY

    has_narrative = any(r.kind == PdfWindowKind.NARRATIVE_PROSE for r in results)
    all_allowed = all(r.kind in (PdfWindowKind.NARRATIVE_PROSE, PdfWindowKind.NO_STORY_CONTENT) for r in results)

    if has_narrative and all_allowed:
        return SourceKind.NARRATIVE_PROSE

    raise NarrativeAdaptationError("SOURCE_CLASSIFICATION_INCONCLUSIVE")


def normalize_event_summary_key(summary: str) -> str:
    """Derive a normalized comparison key: Unicode NFKC -> casefold -> collapse whitespace."""
    nfkc = unicodedata.normalize("NFKC", summary).casefold()
    return " ".join(nfkc.split())


def merge_pdf_reader_candidates(
    results: Sequence[ReaderWindowResult],
) -> MergedPdfReaderData:
    """Merge reader windows while retaining distinct same-summary events with different evidence."""
    all_windows = [result.window for result in results]
    retained_events_by_window: list[tuple[PdfPageWindow, ReaderCandidateEvent]] = []
    retained_units_by_window: list[tuple[PdfPageWindow, SourceUnit]] = []

    for result in results:
        window = result.window
        for candidate_unit in result.candidate_source_units:
            anchor = candidate_unit.source_anchor
            if anchor.start_page is None or anchor.end_page is None:
                continue
            first_containing = next(
                (
                    candidate_window
                    for candidate_window in all_windows
                    if candidate_window.start_page <= anchor.start_page and anchor.end_page <= candidate_window.end_page
                ),
                None,
            )
            if first_containing == window:
                retained_units_by_window.append((window, candidate_unit))

        for candidate_event in result.candidate_events:
            anchor = candidate_event.source_anchor
            if (
                anchor.start_page is not None
                and anchor.end_page is not None
                and window.start_page <= anchor.start_page
                and anchor.end_page <= window.end_page
            ):
                # Keep all in-window candidates. Exact duplicate events from overlap windows are
                # removed below, after comparing their source-grounded character evidence too.
                retained_events_by_window.append((window, candidate_event))

    event_sort_tuples: list[tuple[int, int, int, str, str, ReaderCandidateEvent]] = []
    for window, candidate in retained_events_by_window:
        anchor = candidate.source_anchor
        semantic_fingerprint = repr(
            (
                tuple(sorted(candidate.character_traits.items())),
                tuple(sorted(candidate.character_states.items())),
                tuple(sorted(candidate.knowledge_changes.items())),
                tuple(sorted(candidate.relationship_changes.items())),
                candidate.location_time,
                tuple(candidate.foreshadowing_candidates),
            )
        )
        event_sort_tuples.append(
            (
                window.start_page,
                anchor.start,
                anchor.end,
                normalize_event_summary_key(candidate.summary),
                semantic_fingerprint,
                candidate,
            )
        )
    event_sort_tuples.sort(key=lambda item: item[:5])

    seen_event_keys: set[tuple[int, int, str, str]] = set()
    deduped_events: list[StoryEvent] = []
    for _window_start, anchor_start, anchor_end, summary_key, fingerprint, candidate in event_sort_tuples:
        dedup_key = (anchor_start, anchor_end, summary_key, fingerprint)
        if dedup_key in seen_event_keys:
            continue
        seen_event_keys.add(dedup_key)
        deduped_events.append(
            StoryEvent(
                event_id=f"ev_{len(deduped_events) + 1:04d}",
                summary=candidate.summary,
                source_anchor=candidate.source_anchor,
                character_states=candidate.character_states,
                character_traits=candidate.character_traits,
                knowledge_changes=candidate.knowledge_changes,
                relationship_changes=candidate.relationship_changes,
                location_time=candidate.location_time,
                foreshadowing_candidates=candidate.foreshadowing_candidates,
            )
        )

    seen_unit_anchors: set[tuple[int, int]] = set()
    deduped_units: list[SourceUnit] = []
    for _window, unit in retained_units_by_window:
        unit_key = (unit.source_anchor.start, unit.source_anchor.end)
        if unit_key in seen_unit_anchors:
            continue
        seen_unit_anchors.add(unit_key)
        deduped_units.append(
            SourceUnit(
                unit_id=f"su_{len(deduped_units) + 1:04d}",
                source_anchor=unit.source_anchor,
            )
        )

    return MergedPdfReaderData(events=deduped_events, source_units=deduped_units)


def build_causal_dag(events: Sequence[StoryEvent], candidate_edges: Sequence[CausalEdge]) -> CausalPlotGraph:
    """Construct a cycle-free CausalPlotGraph deterministically."""
    event_map = {event.event_id: event for event in events}
    event_ids = set(event_map.keys())

    # 1. Filter valid edges referencing known nodes without self-loops
    valid_candidates: list[CausalEdge] = []
    seen_edge_pairs: dict[tuple[str, str], CausalEdge] = {}
    for edge in candidate_edges:
        if edge.from_node_id in event_ids and edge.to_node_id in event_ids and edge.from_node_id != edge.to_node_id:
            pair = (edge.from_node_id, edge.to_node_id)
            if pair in seen_edge_pairs:
                # Keep higher strength if duplicated
                if STRENGTH_RANK[edge.strength] > STRENGTH_RANK[seen_edge_pairs[pair].strength]:
                    seen_edge_pairs[pair] = edge
            else:
                seen_edge_pairs[pair] = edge
    valid_candidates = list(seen_edge_pairs.values())

    # 2. Compute fixed initial_degree (in + out) for each node before cycle breaking
    initial_degree: dict[str, int] = defaultdict(int)
    for edge in valid_candidates:
        initial_degree[edge.from_node_id] += 1
        initial_degree[edge.to_node_id] += 1

    # 3. Sort candidate edges deterministically:
    # (-strength_rank, initial_degree[from] + initial_degree[to], from.source_anchor.start, from_id, to_id)
    sorted_edges = sorted(
        valid_candidates,
        key=lambda e: (
            -STRENGTH_RANK[e.strength],
            initial_degree[e.from_node_id] + initial_degree[e.to_node_id],
            event_map[e.from_node_id].source_anchor.start,
            e.from_node_id,
            e.to_node_id,
        ),
    )

    # 4. Cycle-breaking using reachability check
    accepted_edges: list[CausalEdge] = []
    adjacency: dict[str, set[str]] = defaultdict(set)

    def is_reachable(source: str, target: str) -> bool:
        if source == target:
            return True
        visited = set()
        queue = deque([source])
        while queue:
            node = queue.popleft()
            if node == target:
                return True
            for nxt in adjacency[node]:
                if nxt not in visited:
                    visited.add(nxt)
                    queue.append(nxt)
        return False

    for edge in sorted_edges:
        # If to_node_id can already reach from_node_id, adding from -> to creates a cycle!
        if not is_reachable(edge.to_node_id, edge.from_node_id):
            accepted_edges.append(edge)
            adjacency[edge.from_node_id].add(edge.to_node_id)

    return CausalPlotGraph(events=list(events), edges=accepted_edges)


def _validate_quality_issue_references(
    adaptation: AdaptationResult,
    plan: PlannedScene,
    context: SceneContext,
    issues: list[QualityIssue],
) -> list[QualityIssue]:
    allowed_event_ids = set(plan.retained_event_ids) | set(plan.omitted_event_ids)
    available_anchors = {
        event.source_anchor.model_dump_json()
        for event in adaptation.story_events
        if event.event_id in allowed_event_ids
    }
    available_anchors.update(material.source_anchor.model_dump_json() for material in context.source_material)
    for turning_point in adaptation.story_plan.turning_points:
        if set(turning_point.event_ids) & allowed_event_ids:
            available_anchors.update(anchor.model_dump_json() for anchor in turning_point.evidence)
    for issue in issues:
        if (
            issue.scene_number != plan.scene_number
            or not set(issue.event_ids) <= allowed_event_ids
            or not {anchor.model_dump_json() for anchor in issue.source_anchors} <= available_anchors
        ):
            raise NarrativeAdaptationError(
                "ADAPTATION_VERIFICATION_FAILED",
                context={"reason": "invalid_verification_reference", "scene_number": plan.scene_number},
            )
    return issues


class GeneratedSceneStructureError(NarrativeAdaptationError):
    def __init__(self, reason: str, *, parsed_scene_count: int | None = None) -> None:
        context = {"parsed_scene_count": parsed_scene_count} if parsed_scene_count is not None else None
        super().__init__("ADAPTATION_VERIFICATION_FAILED", context=context)
        self.reason = reason


_SCENE_RESPONSE_FAILURES = {"scene_response_invalid", "scene_body_empty"}


def _scene_structure_failure(
    error: GeneratedSceneStructureError, scene_number: int, revision_count: int, max_retries: int,
) -> NarrativeAdaptationError:
    failure = NarrativeAdaptationError.scene_failure(error.reason, scene_number, revision_count, max_retries)
    if failure.context is not None and error.context:
        failure.context.update(error.context)
    return failure


def _restore_scene_heading_number(piece: str, plan: PlannedScene) -> str:
    """Restore the planned number only when the single generated heading already matches."""
    lines = piece.splitlines(keepends=True)
    for index, line in enumerate(lines):
        if not line.strip():
            continue
        is_heading, number, heading = FountainParser.parse_scene_heading(line)
        _, _, planned_heading = FountainParser.parse_scene_heading(plan.heading)
        if not is_heading or heading != planned_heading or number == plan.scene_number:
            return piece
        try:
            if FountainParser.parse(piece).scene_count() != 1:
                return piece
        except SpeechNotationError:
            return piece
        newline = line[len(line.rstrip("\r\n")):]
        lines[index] = plan.heading.strip() + newline
        return "".join(lines)
    return piece


_SCENE_FOUNTAIN_FENCE = re.compile(r"```(?:fountain)?[ \t]*\r?\n(.*?)\r?\n```", re.IGNORECASE | re.DOTALL)


def _assemble_generated_scene(piece: str, plan: PlannedScene, *, body_only: bool = False) -> str:
    """Supply the planned heading to a structured body or a legacy response that starts with a cue."""
    fence = _SCENE_FOUNTAIN_FENCE.fullmatch(piece.strip())
    if fence and not any(line.lstrip().startswith("```") for line in fence[1].splitlines()):
        piece = fence[1]
    body = piece.lstrip()
    if body_only and not body:
        raise GeneratedSceneStructureError("scene_body_empty")
    if body_only and (
        re.match(r"(?i)(?:title|題名)\s*[:：]", body)
        or any(line.lstrip().startswith("```") for line in body.splitlines())
    ):
        raise GeneratedSceneStructureError("scene_response_invalid")
    if body_only or body.startswith("@"):
        return f"{plan.heading.strip()}\n\n{body}"
    return _restore_scene_heading_number(piece, plan)


def _validate_adapted_scene(piece: str, plan: PlannedScene, source_language: SourceLanguage) -> None:
    if combined_speaker_passages(piece, plan.characters):
        raise GeneratedSceneStructureError("combined_speaker_cue")
    validate_generated_fountain_cues(
        piece,
        known_source_speakers=plan.characters,
        strict_speaker_names=True,
    )
    parsed = FountainParser.parse(piece)
    heading_valid, planned_number, clean_heading = FountainParser.parse_scene_heading(plan.heading)
    if not heading_valid or planned_number != plan.scene_number or not clean_heading:
        raise NarrativeAdaptationError.plan_failure("plan_scene_sequence", plan.scene_number)
    if parsed.scene_count() != 1:
        raise GeneratedSceneStructureError("scene_count_mismatch", parsed_scene_count=parsed.scene_count())
    if parsed.scenes[0].scene_number != plan.scene_number:
        raise GeneratedSceneStructureError("scene_number_mismatch")
    if parsed.scenes[0].heading != clean_heading:
        raise GeneratedSceneStructureError("scene_heading_mismatch")
    known_speakers = {normalize_speaker_name(name) for name in plan.characters}
    if any(normalize_speaker_name(name) not in known_speakers for name in parsed.dialogue_character_names()):
        raise GeneratedFountainCueError("unknown_character_cue", scene_number=plan.scene_number)
    utterance_text = "\n".join(item.text for item in parsed.all_utterances())
    validate_text_language(utterance_text, source_language)


_BLANK_LINE = re.compile(r"(?<=\n)[ \t\r]*\n")


def _text_reader_ranges(text: str, max_chars: int, overlap: int, source_format: SourceFormat) -> list[tuple[int, int]]:
    step = max_chars - overlap
    if not 0 <= overlap < max_chars:
        raise ValueError("invalid_text_reader_window")
    boundaries = [match.end() for match in _BLANK_LINE.finditer(text)] if source_format == "fountain" else []
    ranges = []
    start = 0
    while start < len(text):
        end = min(start + max_chars, len(text))
        minimum = start + step
        if end == len(text):
            ranges.append((start, end))
            break
        first = bisect_left(boundaries, minimum)
        after_last = bisect_right(boundaries, end)
        next_start = minimum
        if first < after_last:
            end = boundaries[after_last - 1]
            next_start = boundaries[first]
        ranges.append((start, end))
        start = next_start
    return ranges


def _scene_source_size(
    scene: SceneContext, source_context: SourceContext, parsed_source: ParsedScript | None
) -> SceneSourceSize:
    if source_context.source_text is None:
        return SceneSourceSize(scene.scene_number, None, None)
    anchors = source_context._merge_anchors([event.source_anchor for event in scene.retained_events])
    if parsed_source is None:
        counts = count_source_units(" ".join(str(source_context.resolve_anchor(anchor)) for anchor in anchors))
    else:
        # Use complete audible turns whose source lines can be attributed to the event spans.
        # A fragment cutting through speech can bisect an inline reading or omit its context.
        parts = []
        for utterance in parsed_source.all_utterances():
            if not utterance.source_spans:
                continue
            start = utterance.source_spans[0].source_start
            end = utterance.source_spans[-1].source_end
            if any(anchor.start <= start and end <= anchor.end for anchor in anchors):
                notation = utterance.speech_notation or parse_speech_notation(utterance.text, utterance.listener)
                parts.extend(text for _, text in spoken_turns(utterance.speaker, notation))
            elif any(anchor.start < end and start < anchor.end for anchor in anchors):
                return SceneSourceSize(scene.scene_number, None, None)
        counts = count_source_units(" ".join(parts))
    return SceneSourceSize(scene.scene_number, *(counts if counts is not None else (None, None)))


def _check_adaptation_active(ensure_not_cancelled: Callable[[], None] | None, deadline: float | None) -> None:
    if ensure_not_cancelled:
        ensure_not_cancelled()
    if deadline is not None and monotonic() >= deadline:
        raise NarrativeAdaptationTimeout("adaptation_processing_timeout")


class NarrativeGenerationClient(Protocol):
    """Protocol defining model generation stages for narrative adaptation."""

    def classify_text_source(
        self,
        text: str,
        *,
        on_progress: Callable[[int], None] | None = None,
        deadline: float | None = None,
    ) -> TextSourceClassification: ...

    def classify_pdf_window(
        self,
        window: PdfPageWindow,
        *,
        on_progress: Callable[[int], None] | None = None,
        deadline: float | None = None,
    ) -> PdfWindowClassification: ...

    def read_text_window(
        self,
        text_window: str,
        source_anchor: SourceAnchor,
        *,
        on_progress: Callable[[int], None] | None = None,
        deadline: float | None = None,
        source_language: SourceLanguage = "und",
        source_format: SourceFormat = "prose",
    ) -> list[ReaderCandidateEvent] | None:
        """None は非本文と明示判定した窓。理由のない空一覧とは区別する。"""
        ...

    def read_pdf_window(
        self,
        window: PdfPageWindow,
        *,
        on_progress: Callable[[int], None] | None = None,
        deadline: float | None = None,
    ) -> ReaderWindowResult: ...

    def build_causal_edges(
        self,
        events: Sequence[StoryEvent],
        *,
        on_progress: Callable[[int], None] | None = None,
        deadline: float | None = None,
    ) -> list[CausalEdge]: ...

    def plan_scenes(
        self,
        dag: CausalPlotGraph,
        source_context: SourceContext,
        character_knowledge: Sequence[CharacterKnowledge],
        *,
        on_progress: Callable[[int], None] | None = None,
        deadline: float | None = None,
        source_language: SourceLanguage = "und",
        generation_policy: GenerationPolicy | None = None,
    ) -> NarrativePlan: ...

    def write_scene(
        self,
        scene_plan: PlannedScene,
        scene_context: SceneContext,
        *,
        on_progress: Callable[[int], None] | None = None,
        deadline: float | None = None,
        source_language: SourceLanguage = "und",
    ) -> str: ...

    def verify_scene(
        self,
        scene_plan: PlannedScene,
        scene_text: str,
        *,
        scene_context: SceneContext,
        story_plan: StoryPlan,
        analysis_context: dict[str, object] | None = None,
        on_progress: Callable[[int], None] | None = None,
        deadline: float | None = None,
        generation_policy: GenerationPolicy | None = None,
    ) -> list[QualityIssue]: ...

    def revise_scene(
        self,
        scene_plan: PlannedScene,
        scene_context: SceneContext,
        scene_text: str,
        issues: Sequence[QualityIssue],
        story_plan: StoryPlan,
        *,
        analysis_context: dict[str, object] | None = None,
        on_progress: Callable[[int], None] | None = None,
        deadline: float | None = None,
        source_language: SourceLanguage = "und",
        generation_policy: GenerationPolicy | None = None,
        duration_feedback: SceneDurationFeedback | None = None,
    ) -> str: ...

    def repair_combined_speaker_cues(
        self,
        scene_plan: PlannedScene,
        scene_context: SceneContext,
        scene_text: str,
        *,
        deadline: float | None = None,
        source_language: SourceLanguage = "und",
    ) -> str: ...

    def normalize_screenplay_text(
        self,
        text: str,
        on_progress: Callable[[int], None] | None = None,
        *,
        deadline: float | None = None,
    ) -> str: ...

    def normalize_screenplay_pdf(
        self,
        source_pdf: bytes,
        on_progress: Callable[[int], None] | None = None,
        *,
        deadline: float | None = None,
    ) -> str: ...


class NarrativeAdaptationService:
    """Coordinates classification, Reading, DAG construction, Planning, Writing, and Verification."""

    def __init__(self, client: NarrativeGenerationClient, config: NarrativeAdaptationConfig) -> None:
        self.client = client
        self.config = config

    def classify_text(
        self,
        source_text: str,
        *,
        on_progress: Callable[[int], None] | None = None,
        ensure_not_cancelled: Callable[[], None] | None = None,
        deadline: float | None = None,
    ) -> TextSourceClassification:
        if ensure_not_cancelled:
            ensure_not_cancelled()
        return self.client.classify_text_source(
            source_text,
            on_progress=on_progress,
            deadline=deadline,
        )

    def classify_pdf(
        self,
        source_pdf: bytes,
        *,
        on_progress: Callable[[int], None] | None = None,
        ensure_not_cancelled: Callable[[], None] | None = None,
        deadline: float | None = None,
    ) -> SourceKind:
        if ensure_not_cancelled:
            ensure_not_cancelled()
        windows = split_pdf_windows(
            source_pdf,
            page_window=self.config.pdf_classifier_page_window,
            overlap=0,
        )
        classifications: list[PdfWindowClassification] = []
        for window in windows:
            if ensure_not_cancelled:
                ensure_not_cancelled()
            cls_result = self.client.classify_pdf_window(
                window,
                on_progress=on_progress,
                deadline=deadline,
            )
            classifications.append(cls_result)
        return aggregate_pdf_classifications(classifications)

    def adapt_text(
        self,
        source_text: str,
        *,
        on_progress: Callable[[str, int], None] | None = None,
        ensure_not_cancelled: Callable[[], None] | None = None,
        deadline: float | None = None,
        source_language: SourceLanguage = "und",
        generation_policy: GenerationPolicy | None = None,
    ) -> AdaptationResult:
        if source_language == "und":
            source_language = infer_source_language(source_text)
        return self._adapt_text_source(
            source_text, on_progress, ensure_not_cancelled, deadline, source_language, generation_policy
        )

    def adapt_script(
        self,
        source_fountain: str,
        *,
        generation_policy: GenerationPolicy,
        on_progress: Callable[[str, int], None] | None = None,
        ensure_not_cancelled: Callable[[], None] | None = None,
        deadline: float | None = None,
        source_language: SourceLanguage = "und",
    ) -> AdaptationResult:
        _check_adaptation_active(ensure_not_cancelled, deadline)
        try:
            parsed = FountainParser.parse(source_fountain)
        except SpeechNotationError:
            raise NarrativeAdaptationError("INVALID_SCRIPT_STRUCTURE") from None
        if parsed.scene_count() < 1 or parsed.utterance_count() < 1:
            raise NarrativeAdaptationError("INVALID_SCRIPT_STRUCTURE")
        if source_language == "und":
            source_language = infer_audible_source_language(parsed)
        return self._adapt_text_source(
            source_fountain,
            on_progress,
            ensure_not_cancelled,
            deadline,
            source_language,
            generation_policy,
            parsed_source=parsed,
        )

    def _adapt_text_source(
        self,
        source_text: str,
        on_progress: Callable[[str, int], None] | None,
        ensure_not_cancelled: Callable[[], None] | None,
        deadline: float | None,
        source_language: SourceLanguage,
        generation_policy: GenerationPolicy | None,
        *,
        parsed_source: ParsedScript | None = None,
    ) -> AdaptationResult:
        if ensure_not_cancelled:
            ensure_not_cancelled()
        if generation_policy is not None:
            _check_adaptation_active(None, deadline)
        if on_progress:
            on_progress("reading", 0)

        source_format: SourceFormat = "fountain" if parsed_source is not None else "prose"
        windows = _text_reader_ranges(
            source_text,
            self.config.text_reader_source_unit_max_characters,
            self.config.text_reader_source_unit_overlap_characters,
            source_format,
        )

        raw_events: list[ReaderCandidateEvent] = []
        source_units: list[SourceUnit] = []
        for i, (w_start, w_end) in enumerate(windows):
            if ensure_not_cancelled:
                ensure_not_cancelled()
            anchor = SourceAnchor.text(w_start, w_end)
            unit_id = f"su_{i + 1:04d}"
            source_units.append(SourceUnit(unit_id=unit_id, source_anchor=anchor))

            events = self._read_text_with_refinement(
                source_text[w_start:w_end],
                anchor,
                ensure_not_cancelled=ensure_not_cancelled,
                deadline=deadline,
                source_language=source_language,
                source_format=source_format,
            )
            raw_events.extend(events)

        if not raw_events:
            logger.warning("Text reader validation failed reason=no_events_in_document window_count=%d", len(windows))
            raise NarrativeAdaptationError("ADAPTATION_VERIFICATION_FAILED")

        events_by_key: dict[tuple[int, int, str, str], StoryEvent] = {}
        fountain_evidence: dict[tuple[str, str], list[SourceAnchor]] = defaultdict(list)
        for candidate in raw_events:
            evidence_fingerprint = repr(
                (
                    tuple(sorted(candidate.character_traits.items())),
                    tuple(sorted(candidate.character_states.items())),
                    tuple(sorted(candidate.knowledge_changes.items())),
                    tuple(sorted(candidate.relationship_changes.items())),
                    candidate.location_time,
                    tuple(candidate.foreshadowing_candidates),
                )
            )
            summary = normalize_event_summary_key(candidate.summary)
            anchor = candidate.source_anchor
            if source_format == "fountain":
                prior_anchors = fountain_evidence[summary, evidence_fingerprint]
                if any(prior.start < anchor.end and anchor.start < prior.end for prior in prior_anchors):
                    continue
                prior_anchors.append(anchor)
            key = (anchor.start, anchor.end, summary, evidence_fingerprint)
            if key not in events_by_key:
                event_id = f"ev_{len(events_by_key) + 1:04d}"
                events_by_key[key] = StoryEvent(
                    event_id=event_id,
                    summary=candidate.summary,
                    source_anchor=candidate.source_anchor,
                    character_states=candidate.character_states,
                    character_traits=candidate.character_traits,
                    knowledge_changes=candidate.knowledge_changes,
                    relationship_changes=candidate.relationship_changes,
                    location_time=candidate.location_time,
                    foreshadowing_candidates=candidate.foreshadowing_candidates,
                )
        story_events = list(events_by_key.values())
        source_context = SourceContext.from_text(source_text, source_units)
        return self._run_pipeline(
            story_events,
            source_context,
            on_progress,
            ensure_not_cancelled,
            deadline,
            source_language=source_language,
            generation_policy=generation_policy,
            parsed_source=parsed_source,
        )

    def adapt_pdf(
        self,
        source_pdf: bytes,
        *,
        on_progress: Callable[[str, int], None] | None = None,
        ensure_not_cancelled: Callable[[], None] | None = None,
        deadline: float | None = None,
        generation_policy: GenerationPolicy | None = None,
    ) -> AdaptationResult:
        if ensure_not_cancelled:
            ensure_not_cancelled()
        if on_progress:
            on_progress("reading", 0)

        windows = split_pdf_windows(
            source_pdf,
            page_window=self.config.pdf_reader_page_window,
            overlap=self.config.pdf_reader_page_overlap,
        )
        reader_results: list[ReaderWindowResult] = []
        for window in windows:
            if ensure_not_cancelled:
                ensure_not_cancelled()
            result = self.client.read_pdf_window(window, deadline=deadline)
            reader_results.append(result)

        expected_windows = {(window.start_page, window.end_page) for window in windows}
        for result in reader_results:
            window_key = (result.window.start_page, result.window.end_page)
            if window_key not in expected_windows:
                raise NarrativeAdaptationError("ADAPTATION_VERIFICATION_FAILED")
            for candidate in (*result.candidate_events, *result.candidate_source_units):
                anchor = candidate.source_anchor
                if (
                    anchor.kind != "pdf"
                    or anchor.start_page is None
                    or anchor.end_page is None
                    or anchor.start_page < result.window.start_page
                    or anchor.end_page > result.window.end_page
                    or anchor.end_page < anchor.start_page
                ):
                    raise NarrativeAdaptationError("ADAPTATION_VERIFICATION_FAILED")

        merged = merge_pdf_reader_candidates(reader_results)
        if not merged.events:
            raise NarrativeAdaptationError("ADAPTATION_VERIFICATION_FAILED")

        source_context = SourceContext.from_pdf(source_pdf, merged.source_units)
        return self._run_pipeline(
            merged.events,
            source_context,
            on_progress,
            ensure_not_cancelled,
            deadline,
            generation_policy=generation_policy,
        )

    def _validate_scene_with_tag_fallback(
        self,
        piece: str,
        plan: PlannedScene,
        validate: Callable[[str, PlannedScene], None],
        revision_count: int,
        ensure_not_cancelled: Callable[[], None] | None,
    ) -> str:
        """AIの改稿上限で残った未知タグのみ除去し、元と同じ検証を通す。"""
        try:
            validate(piece, plan)
            if not FountainParser.parse(piece).all_utterances():
                raise GeneratedFountainCueError("missing_speech", scene_number=plan.scene_number)
        except GeneratedFountainCueError as exc:
            if exc.reason != "unknown_tag" or revision_count < self.config.scene_regeneration_max_retries:
                raise
            if ensure_not_cancelled:
                ensure_not_cancelled()
            try:
                cleaned, removed_count = strip_unknown_generated_fountain_tags(piece)
            except GeneratedFountainCueError as cleanup_error:
                cleanup_error.scene_number = plan.scene_number
                logger.warning(
                    "Generated scene tag repair exhausted; cleanup rejected "
                    "scene_number=%d reason=%s attempt_count=%d max_attempts=%d",
                    plan.scene_number,
                    cleanup_error.reason,
                    revision_count + 1,
                    self.config.scene_regeneration_max_attempts,
                )
                raise
            logger.warning(
                "Generated scene tag repair exhausted; stripping unsupported tags "
                "scene_number=%d reason=unknown_tag removed_tag_count=%d attempt_count=%d max_attempts=%d",
                plan.scene_number,
                removed_count,
                revision_count + 1,
                self.config.scene_regeneration_max_attempts,
            )
            validate(cleaned, plan)
            if not FountainParser.parse(cleaned).all_utterances():
                raise GeneratedFountainCueError("missing_speech", scene_number=plan.scene_number) from exc
            if ensure_not_cancelled:
                ensure_not_cancelled()
            return cleaned
        return piece

    def verify_after_analysis(
        self,
        adaptation: AdaptationResult,
        analysis_context: dict[str, object],
        *,
        on_progress: Callable[[str, int], None] | None = None,
        ensure_not_cancelled: Callable[[], None] | None = None,
        deadline: float | None = None,
        allow_revision: bool = True,
    ) -> AdaptationResult:
        """初回分析を含む根拠付き照合を行い、必要な場面だけを上限内で改稿する。"""
        policy_kwargs = (
            {"generation_policy": adaptation.generation_policy} if adaptation.generation_policy is not None else {}
        )
        planned_scenes = sorted(adaptation.planned_scenes, key=lambda item: item.scene_number)
        if not planned_scenes:
            return adaptation
        if adaptation.story_plan is None or set(adaptation.scene_fountains) != {
            plan.scene_number for plan in planned_scenes
        }:
            raise NarrativeAdaptationError("ADAPTATION_VERIFICATION_FAILED")

        scene_fountains = dict(adaptation.scene_fountains)
        scene_contexts = dict(adaptation.scene_contexts)
        revision_count: defaultdict[int, int] = defaultdict(int, adaptation.revision_count)
        plans_by_number = {plan.scene_number: plan for plan in planned_scenes}
        dependency_graph: defaultdict[int, list[int]] = defaultdict(list)
        for plan in planned_scenes:
            for dependency in plan.dependency_scene_numbers:
                dependency_graph[dependency].append(plan.scene_number)

        def related_scene_numbers(plan: PlannedScene) -> list[int]:
            previous = [item for item in planned_scenes if item.scene_number < plan.scene_number]
            pending = list(plan.dependency_scene_numbers)
            if previous:
                pending.append(previous[-1].scene_number)
            related: set[int] = set()
            while pending:
                scene_number = pending.pop()
                if scene_number in related:
                    continue
                related.add(scene_number)
                source_plan = plans_by_number.get(scene_number)
                if source_plan is not None:
                    pending.extend(source_plan.dependency_scene_numbers)
            return sorted(related)

        def scene_context_for(plan: PlannedScene) -> SceneContext:
            context = replace(
                scene_contexts[plan.scene_number],
                related_previous_scenes=tuple(
                    (number, scene_fountains[number])
                    for number in related_scene_numbers(plan)
                    if number in scene_fountains
                ),
            )
            scene_contexts[plan.scene_number] = context
            return context

        def validate_scene_piece(piece: str, plan: PlannedScene) -> None:
            _validate_adapted_scene(piece, plan, adaptation.source_language)

        def request_verification(
            plan: PlannedScene, text: str, context: SceneContext, *,
            stream_progress: Callable[[int], None] | None = None,
        ) -> list[QualityIssue]:
            issues = self.client.verify_scene(
                plan,
                text,
                scene_context=context,
                story_plan=adaptation.story_plan,
                analysis_context=analysis_context,
                deadline=deadline,
                **policy_kwargs,
                **({"on_progress": stream_progress} if stream_progress is not None else {}),
            )
            return _validate_quality_issue_references(adaptation, plan, context, issues)

        def verify_scene(plan: PlannedScene, text: str) -> list[QualityIssue]:
            _check_adaptation_active(ensure_not_cancelled, deadline)
            return request_verification(plan, text, scene_context_for(plan))

        def verify_draft() -> Iterator[list[QualityIssue]]:
            workers = min(self.config.parallel_verification_scenes, len(planned_scenes))
            if workers == 1:
                for plan in planned_scenes:
                    yield verify_scene(plan, scene_fountains[plan.scene_number])
                return

            stopped = Event()
            cancellation_lock = Lock()

            def check_running() -> None:
                with cancellation_lock:
                    if stopped.is_set():
                        raise CancelledError()
                    _check_adaptation_active(ensure_not_cancelled, deadline)

            def verify_snapshot(plan: PlannedScene, text: str, context: SceneContext) -> list[QualityIssue]:
                check_running()
                issues = request_verification(plan, text, context, stream_progress=lambda _: check_running())
                check_running()
                return issues

            # Each request sees the same unrevised draft; only the caller builds contexts and applies results.
            with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="scene-verification") as pool:
                for batch in batched(planned_scenes, workers):
                    check_running()
                    snapshots = [(plan, scene_fountains[plan.scene_number], scene_context_for(plan)) for plan in batch]
                    futures = [pool.submit(verify_snapshot, *snapshot) for snapshot in snapshots]
                    done, _ = wait(futures, return_when=FIRST_EXCEPTION)
                    for future in futures:
                        if future in done and future.exception() is not None:
                            stopped.set()
                            future.result()
                    check_running()
                    yield from (future.result() for future in futures)

        def log_verification_decision(
            level: int, reason: str, scene_number: int, issues: Sequence[QualityIssue],
        ) -> None:
            # Log the stop reason and remaining budget without source text, free-form issues, or reference IDs.
            logger.log(
                level,
                "Adaptation verification decision reason=%s scene_number=%d issue_types=%s "
                "major_issue_count=%d minor_issue_count=%d attempt_count=%d max_attempts=%d revision_count=%d",
                reason,
                scene_number,
                ",".join(sorted({issue.issue_type for issue in issues})),
                sum(issue.severity == "major" for issue in issues),
                sum(issue.severity == "minor" for issue in issues),
                revision_count[scene_number] + 1,
                self.config.scene_regeneration_max_attempts,
                revision_count[scene_number],
            )

        initial_issues: dict[int, list[QualityIssue]] = {}
        for index, (plan, issues) in enumerate(zip(planned_scenes, verify_draft(), strict=True), start=1):
            if issues:
                initial_issues[plan.scene_number] = issues
            if on_progress:
                on_progress("verifying", int(index * 100 / len(planned_scenes)))

        if not allow_revision:
            for scene_number, issues in initial_issues.items():
                if any(issue.severity == "major" for issue in issues):
                    log_verification_decision(
                        logging.WARNING, "major_issues_in_final_verification", scene_number, issues,
                    )
                    raise NarrativeAdaptationError.scene_failure(
                        "major_issues_in_final_verification", scene_number, revision_count[scene_number],
                        self.config.scene_regeneration_max_retries, issues,
                    )
            return adaptation

        def reserve_revision(scene_number: int, issues: Sequence[QualityIssue]) -> None:
            if revision_count[scene_number] >= self.config.scene_regeneration_max_retries:
                log_verification_decision(
                    logging.WARNING, "revision_budget_exhausted", scene_number, issues,
                )
                raise NarrativeAdaptationError.scene_failure(
                    "revision_budget_exhausted", scene_number, revision_count[scene_number],
                    self.config.scene_regeneration_max_retries, issues,
                )
            revision_count[scene_number] += 1
            log_verification_decision(logging.INFO, "revising_scene", scene_number, issues)

        def revise_scene_with_budget(
            plan: PlannedScene,
            initial_text: str,
            issues: Sequence[QualityIssue],
        ) -> str:
            current_text = initial_text
            pending_issues = list(issues)
            while pending_issues:
                if ensure_not_cancelled:
                    ensure_not_cancelled()
                reserve_revision(plan.scene_number, pending_issues)
                context = scene_context_for(plan)
                revised_text = current_text
                try:
                    revised_text = self.client.revise_scene(
                        plan,
                        context,
                        current_text,
                        pending_issues,
                        adaptation.story_plan,
                        analysis_context=analysis_context,
                        deadline=deadline,
                        source_language=adaptation.source_language,
                        **policy_kwargs,
                    )
                    revised_text = _assemble_generated_scene(revised_text, plan)
                    revised_text = self._validate_scene_with_tag_fallback(
                        revised_text, plan, validate_scene_piece, revision_count[plan.scene_number],
                        ensure_not_cancelled,
                    )
                except (GeneratedFountainCueError, GeneratedSceneStructureError, ContentLanguageMismatch) as exc:
                    if ensure_not_cancelled:
                        ensure_not_cancelled()
                    if revision_count[plan.scene_number] >= self.config.scene_regeneration_max_retries:
                        if isinstance(exc, GeneratedSceneStructureError):
                            raise _scene_structure_failure(
                                exc, plan.scene_number, revision_count[plan.scene_number],
                                self.config.scene_regeneration_max_retries,
                            ) from exc
                        raise
                    if isinstance(exc, GeneratedSceneStructureError) and exc.reason in _SCENE_RESPONSE_FAILURES:
                        logger.info(
                            "Generated scene revision response invalid; scene_number=%d reason=%s revision_count=%d",
                            plan.scene_number, exc.reason, revision_count[plan.scene_number],
                        )
                        continue
                    event_ids = plan.retained_event_ids[:1]
                    source_anchors = [item.source_anchor for item in context.source_material[:1]]
                    if not event_ids and not source_anchors:
                        raise NarrativeAdaptationError("ADAPTATION_VERIFICATION_FAILED") from exc
                    current_text = revised_text
                    pending_issues = [
                        QualityIssue(
                            scene_number=plan.scene_number,
                            issue_type="fountain_invalid",
                            severity="major",
                            event_ids=event_ids,
                            source_anchors=source_anchors,
                            preservation_condition=(
                                "Maintain the planned scene heading and number, original language, "
                                "speaker identity, and non-empty dialogue."
                            ),
                            description="Scene structure or output language is invalid.",
                            revision_direction=(
                                "Repair the invalid scene heading, speaker cue, dialogue, or output language. "
                                "Preserve all valid source-grounded content."
                            ),
                        )
                    ]
                    continue

                remaining = verify_scene(plan, revised_text)
                if remaining and revision_count[plan.scene_number] < self.config.scene_regeneration_max_retries:
                    current_text = revised_text
                    pending_issues = remaining
                    continue
                if any(issue.severity == "major" for issue in remaining):
                    log_verification_decision(
                        logging.WARNING, "major_issues_after_revision", plan.scene_number, remaining,
                    )
                    raise NarrativeAdaptationError.scene_failure(
                        "major_issues_after_revision", plan.scene_number, revision_count[plan.scene_number],
                        self.config.scene_regeneration_max_retries, remaining,
                    )
                return revised_text
            return current_text

        def downstream_scenes(scene_number: int) -> list[int]:
            visited: set[int] = set()
            pending = deque([scene_number])
            result: list[int] = []
            while pending:
                current = pending.popleft()
                for dependent in dependency_graph[current]:
                    if dependent not in visited:
                        visited.add(dependent)
                        result.append(dependent)
                        pending.append(dependent)
            return sorted(result)

        verification_queue: deque[int] = deque(initial_issues)
        queued_scenes = set(verification_queue)
        reverify_scenes: set[int] = set()
        while verification_queue:
            if ensure_not_cancelled:
                ensure_not_cancelled()
            scene_number = verification_queue.popleft()
            queued_scenes.discard(scene_number)
            plan = plans_by_number[scene_number]
            current_text = scene_fountains[scene_number]
            if scene_number in reverify_scenes:
                reverify_scenes.discard(scene_number)
                issues = verify_scene(plan, current_text)
            else:
                issues = initial_issues.pop(scene_number, [])
            if not issues:
                continue
            if (
                revision_count[scene_number] >= self.config.scene_regeneration_max_retries
                and not any(issue.severity == "major" for issue in issues)
            ):
                log_verification_decision(
                    logging.INFO, "minor_issues_without_revision_budget", scene_number, issues,
                )
                continue

            revised_text = revise_scene_with_budget(plan, current_text, issues)
            scene_fountains[scene_number] = revised_text
            for dependent in downstream_scenes(scene_number):
                reverify_scenes.add(dependent)
                if dependent not in queued_scenes:
                    verification_queue.append(dependent)
                    queued_scenes.add(dependent)

        fountain = "\n".join(scene_fountains[plan.scene_number].strip() for plan in planned_scenes) + "\n"
        return replace(
            adaptation,
            fountain=fountain,
            scene_contexts=scene_contexts,
            scene_fountains=scene_fountains,
            revision_count=dict(revision_count),
        )

    def adjust_duration_after_verification(
        self,
        adaptation: AdaptationResult,
        analysis_context: dict[str, object],
        *,
        on_progress: Callable[[str, int], None] | None = None,
        ensure_not_cancelled: Callable[[], None] | None = None,
        deadline: float | None = None,
    ) -> AdaptationResult:
        """Try one local shortening against the verified draft and the shared revision budget."""
        _check_adaptation_active(ensure_not_cancelled, deadline)
        policy = adaptation.generation_policy
        if policy is None or adaptation.duration_revision_attempted or not adaptation.planned_scenes:
            return adaptation
        limit = policy.limit
        estimate = estimate_duration(adaptation.fountain, limit.profile)
        if estimate.total_ms is None or estimate.total_ms <= limit.max_seconds * 1000:
            return adaptation

        plans = {plan.scene_number: plan for plan in adaptation.planned_scenes}
        if adaptation.story_plan is None or plans.keys() != adaptation.scene_fountains.keys():
            raise NarrativeAdaptationError("ADAPTATION_VERIFICATION_FAILED")
        estimates = dict(estimate.scene_ms)
        budgets = {}
        for number in plans:
            budget = adaptation.scene_contexts[number].duration_budget
            if budget is None or number not in estimates:
                raise NarrativeAdaptationError("ADAPTATION_VERIFICATION_FAILED")
            budgets[number] = budget
        available = [
            number
            for number in plans
            if adaptation.revision_count.get(number, 0) < self.config.scene_regeneration_max_retries
        ]
        _check_adaptation_active(ensure_not_cancelled, deadline)
        if not available:
            return replace(adaptation, duration_reason_codes=("revision_budget_unavailable",))

        number = max(available, key=lambda n: (estimates[n] - budgets[n].max_seconds * 1000, -n))
        plan = plans[number]
        revision_count = dict(adaptation.revision_count)
        revision_count[number] = revision_count.get(number, 0) + 1
        attempted = replace(adaptation, revision_count=revision_count, duration_revision_attempted=True)
        fountains = dict(adaptation.scene_fountains)
        contexts = dict(adaptation.scene_contexts)
        if on_progress:
            on_progress("verifying", 0)
        _check_adaptation_active(ensure_not_cancelled, deadline)
        def reject_candidate() -> AdaptationResult:
            _check_adaptation_active(ensure_not_cancelled, deadline)
            return replace(attempted, duration_reason_codes=("no_safe_improvement",))

        try:
            candidate = self.client.revise_scene(
                plan,
                contexts[number],
                fountains[number],
                [],
                adaptation.story_plan,
                analysis_context=analysis_context,
                deadline=deadline,
                source_language=adaptation.source_language,
                generation_policy=policy,
                duration_feedback=SceneDurationFeedback(
                    number,
                    budgets[number].max_seconds,
                    (estimates[number] + 999) // 1000,
                    limit.max_seconds,
                    (estimate.total_ms + 999) // 1000,
                    "shorten",
                ),
            )
            candidate = _assemble_generated_scene(candidate, plan)
        except GeneratedSceneStructureError:
            return reject_candidate()

        _check_adaptation_active(ensure_not_cancelled, deadline)
        try:
            _validate_adapted_scene(candidate, plan, adaptation.source_language)
            if not FountainParser.parse(candidate).all_utterances():
                return reject_candidate()
        except (GeneratedFountainCueError, ContentLanguageMismatch, NarrativeAdaptationError):
            return reject_candidate()

        fountains[number] = candidate
        fountain = "\n".join(fountains[n].strip() for n in sorted(plans)) + "\n"
        candidate_estimate = estimate_duration(fountain, limit.profile)
        if candidate_estimate.total_ms is None or candidate_estimate.total_ms >= estimate.total_ms:
            return reject_candidate()

        affected = {number}
        for scene_number, scene_plan in sorted(plans.items()):
            if any(dependency in affected for dependency in scene_plan.dependency_scene_numbers):
                affected.add(scene_number)
            if scene_number not in affected:
                continue
            context = replace(
                contexts[scene_number],
                related_previous_scenes=tuple(
                    (previous, fountains[previous]) for previous, _ in contexts[scene_number].related_previous_scenes
                ),
            )
            contexts[scene_number] = context
            _check_adaptation_active(ensure_not_cancelled, deadline)
            issues = self.client.verify_scene(
                scene_plan,
                fountains[scene_number],
                scene_context=context,
                story_plan=adaptation.story_plan,
                analysis_context=analysis_context,
                deadline=deadline,
                generation_policy=policy,
            )
            _check_adaptation_active(ensure_not_cancelled, deadline)
            _validate_quality_issue_references(adaptation, scene_plan, context, issues)
            if any(issue.severity == "major" for issue in issues):
                return reject_candidate()
        return replace(attempted, fountain=fountain, scene_fountains=fountains, scene_contexts=contexts)

    def _read_text_with_refinement(
        self,
        text_window: str,
        source_anchor: SourceAnchor,
        *,
        ensure_not_cancelled: Callable[[], None] | None,
        deadline: float | None,
        source_language: SourceLanguage = "und",
        source_format: SourceFormat = "prose",
    ) -> list[ReaderCandidateEvent]:
        format_kwargs = {"source_format": source_format} if source_format != "prose" else {}
        for attempt in range(1, self.config.reader_refinement_max_attempts + 1):
            if ensure_not_cancelled:
                ensure_not_cancelled()
            events = self.client.read_text_window(
                text_window,
                source_anchor,
                deadline=deadline,
                source_language=source_language,
                **format_kwargs,
            )
            if events is None:
                logger.info(
                    "Text reader skipped non-story window start=%s end=%s",
                    source_anchor.start_offset,
                    source_anchor.end_offset,
                )
                return []
            valid = True
            for ev in events:
                anchor = ev.source_anchor
                if (
                    not ev.summary.strip()
                    or anchor.kind != "text"
                    or anchor.start_offset is None
                    or anchor.end_offset is None
                    or source_anchor.start_offset is None
                    or source_anchor.end_offset is None
                    or anchor.start_offset < source_anchor.start_offset
                    or anchor.end_offset > source_anchor.end_offset
                    or anchor.end_offset <= anchor.start_offset
                ):
                    valid = False
                    break
            if valid and events:
                return events
            logger.warning(
                "Text reader validation failed start=%s end=%s attempt=%d max_attempts=%d reason=%s event_count=%d",
                source_anchor.start_offset,
                source_anchor.end_offset,
                attempt,
                self.config.reader_refinement_max_attempts,
                "empty_events_without_non_story_confirmation" if not events else "invalid_event_anchor_or_summary",
                len(events),
            )
            if attempt >= self.config.reader_refinement_max_attempts:
                raise NarrativeAdaptationError("ADAPTATION_VERIFICATION_FAILED")
        return []

    def _run_pipeline(
        self,
        story_events: list[StoryEvent],
        source_context: SourceContext,
        on_progress: Callable[[str, int], None] | None,
        ensure_not_cancelled: Callable[[], None] | None,
        deadline: float | None,
        *,
        source_language: SourceLanguage = "und",
        generation_policy: GenerationPolicy | None = None,
        parsed_source: ParsedScript | None = None,
    ) -> AdaptationResult:
        # 2. Causal Plot Graph
        if ensure_not_cancelled:
            ensure_not_cancelled()
        if on_progress:
            on_progress("building_plot_graph", 0)

        candidate_edges = self.client.build_causal_edges(story_events, deadline=deadline)
        dag = build_causal_dag(story_events, candidate_edges)

        # 3. Planning
        if ensure_not_cancelled:
            ensure_not_cancelled()
        if on_progress:
            on_progress("planning", 0)

        source_character_knowledge = _build_character_knowledge(story_events)
        def report_plan_progress(received: int) -> None:
            if ensure_not_cancelled:
                ensure_not_cancelled()
            if on_progress:
                on_progress("planning", received)

        policy_kwargs = {"generation_policy": generation_policy} if generation_policy is not None else {}
        narrative_plan = self.client.plan_scenes(
            dag,
            source_context,
            source_character_knowledge,
            on_progress=report_plan_progress,
            deadline=deadline,
            source_language=source_language,
            **policy_kwargs,
        )
        _validate_narrative_plan(narrative_plan, source_context, story_events, source_character_knowledge)
        planned_scenes = sorted(narrative_plan.planned_scenes, key=lambda scene: scene.scene_number)
        scene_by_event: dict[str, int] = {}
        visible_event_ids: set[str] = set()
        scene_contexts: dict[int, SceneContext] = {}
        for plan in planned_scenes:
            visible_event_ids.update(plan.retained_event_ids)
            for event_id in plan.retained_event_ids:
                scene_by_event.setdefault(event_id, plan.scene_number)

            selected_knowledge: list[CharacterKnowledge] = []
            for knowledge in narrative_plan.character_knowledge:
                if knowledge.character_name not in plan.characters:
                    continue
                available_event_ids = set(knowledge.evidence_event_ids) & visible_event_ids
                if not available_event_ids:
                    continue
                selected_knowledge.append(
                    knowledge.model_copy(
                        update={
                            "evidence_event_ids": [
                                event_id for event_id in knowledge.evidence_event_ids if event_id in available_event_ids
                            ],
                            "state_by_event": {
                                event_id: value
                                for event_id, value in knowledge.state_by_event.items()
                                if event_id in available_event_ids
                            },
                            "knowledge_by_event": {
                                event_id: value
                                for event_id, value in knowledge.knowledge_by_event.items()
                                if event_id in available_event_ids
                            },
                            "relationship_by_event": {
                                event_id: value
                                for event_id, value in knowledge.relationship_by_event.items()
                                if event_id in available_event_ids
                            },
                        }
                    )
                )

            unresolved_foreshadowings = tuple(
                item
                for item in narrative_plan.story_plan.foreshadowings
                if (setup_scene := scene_by_event.get(item.setup_event_id)) is not None
                and setup_scene <= plan.scene_number
                and (
                    item.payoff_event_id is None
                    or (payoff_scene := scene_by_event.get(item.payoff_event_id)) is None
                    or payoff_scene > plan.scene_number
                )
            )
            base_context = source_context.resolve_scene(plan, story_events)
            scene_contexts[plan.scene_number] = replace(
                base_context,
                character_knowledge=tuple(selected_knowledge),
                unresolved_foreshadowings=unresolved_foreshadowings,
            )

        if generation_policy is not None:
            budgets = build_scene_duration_budgets(
                planned_scenes,
                generation_policy.limit,
                source_language,
                source_sizes=[
                    _scene_source_size(context, source_context, parsed_source) for context in scene_contexts.values()
                ],
            )
            for budget in budgets:
                scene_contexts[budget.scene_number] = replace(
                    scene_contexts[budget.scene_number], generation_policy=generation_policy, duration_budget=budget
                )

        # 4. Writing
        if ensure_not_cancelled:
            ensure_not_cancelled()
        if on_progress:
            on_progress("writing", 0)

        def _validate_scene_piece(piece: str, plan: PlannedScene) -> None:
            _validate_adapted_scene(piece, plan, source_language)

        regeneration_attempts: defaultdict[int, int] = defaultdict(int)
        scene_plan_by_number = {plan.scene_number: plan for plan in planned_scenes}
        scene_fountains: dict[int, str] = {}

        def _reserve_regeneration(scene_number: int) -> None:
            if regeneration_attempts[scene_number] >= self.config.scene_regeneration_max_retries:
                raise NarrativeAdaptationError.scene_failure(
                    "revision_budget_exhausted", scene_number, regeneration_attempts[scene_number],
                    self.config.scene_regeneration_max_retries,
                )
            regeneration_attempts[scene_number] += 1

        def _related_scene_numbers(plan: PlannedScene) -> list[int]:
            prior_plans = [item for item in planned_scenes if item.scene_number < plan.scene_number]
            pending = list(plan.dependency_scene_numbers)
            if prior_plans:
                pending.append(prior_plans[-1].scene_number)
            related: set[int] = set()
            while pending:
                scene_number = pending.pop()
                if scene_number in related:
                    continue
                related.add(scene_number)
                prior_plan = scene_plan_by_number.get(scene_number)
                if prior_plan is not None:
                    pending.extend(prior_plan.dependency_scene_numbers)
            return sorted(related)

        def _scene_context_for(plan: PlannedScene) -> SceneContext:
            context = replace(
                scene_contexts[plan.scene_number],
                related_previous_scenes=tuple(
                    (number, scene_fountains[number])
                    for number in _related_scene_numbers(plan)
                    if number in scene_fountains
                ),
            )
            scene_contexts[plan.scene_number] = context
            return context

        def _write_valid_scene(plan: PlannedScene) -> str:
            repair_issues: list[QualityIssue] = []
            piece = ""
            while True:
                if ensure_not_cancelled:
                    ensure_not_cancelled()
                context = _scene_context_for(plan)
                try:
                    if repair_issues:
                        piece = self.client.revise_scene(
                            plan,
                            context,
                            piece,
                            repair_issues,
                            narrative_plan.story_plan,
                            deadline=deadline,
                            source_language=source_language,
                            **policy_kwargs,
                        )
                    else:
                        piece = self.client.write_scene(
                            plan,
                            context,
                            deadline=deadline,
                            source_language=source_language,
                        )
                    piece = _assemble_generated_scene(piece, plan)
                    if not repair_issues and combined_speaker_passages(piece, plan.characters):
                        if ensure_not_cancelled:
                            ensure_not_cancelled()
                        _reserve_regeneration(plan.scene_number)
                        try:
                            piece = self.client.repair_combined_speaker_cues(
                                plan, context, piece, deadline=deadline, source_language=source_language,
                            )
                        except ValueError:
                            logger.info("Generated speaker passage repair invalid; scene_number=%d", plan.scene_number)
                    return self._validate_scene_with_tag_fallback(
                        piece, plan, _validate_scene_piece, regeneration_attempts[plan.scene_number],
                        ensure_not_cancelled,
                    )
                except GeneratedFountainCueError as exc:
                    exhausted = regeneration_attempts[plan.scene_number] >= self.config.scene_regeneration_max_retries
                    logger.log(
                        logging.WARNING if exhausted else logging.INFO,
                        "Generated scene cue invalid; %s scene_number=%d line_number=%s reason=%s "
                        "attempt_count=%d max_attempts=%d",
                        "attempts exhausted" if exhausted else "regenerating",
                        plan.scene_number,
                        exc.line_number,
                        exc.reason,
                        regeneration_attempts[plan.scene_number] + 1,
                        self.config.scene_regeneration_max_attempts,
                    )
                    if exhausted:
                        raise
                    _reserve_regeneration(plan.scene_number)
                    if (
                        exc.reason in ("missing_speech", "unknown_tag", "cue_without_speech")
                        or regeneration_attempts[plan.scene_number] > 1
                    ):
                        event_ids = plan.retained_event_ids[:1]
                        source_anchors = [material.source_anchor for material in context.source_material[:1]]
                        if not event_ids and not source_anchors:
                            raise NarrativeAdaptationError("ADAPTATION_VERIFICATION_FAILED") from exc
                        # 不明タグ・空の話者cueも失敗位置と元の場面を渡して局所修復する。
                        if exc.reason == "unknown_tag":
                            description = (
                                "Generated Fountain contains unknown_tag at "
                                f"line_number={exc.line_number}, utterance_offset={exc.offset}."
                            )
                            revision_direction = (
                                "Repair only unsupported inline notation in the supplied scene. "
                                "Use only the documented inline tag catalogue with exact spelling and no closing tags. "
                                "Preserve the source meaning of unsupported directions or sounds with a brief "
                                "parenthetical or narration when appropriate. Do not invent dialogue or delete "
                                "spoken content. Keep valid inline tags and all other dialogue unchanged."
                            )
                        elif exc.reason == "cue_without_speech":
                            description = (
                                "Generated Fountain contains cue_without_speech at "
                                f"line_number={exc.line_number}: a speaker cue without spoken text."
                            )
                            revision_direction = (
                                "Repair only the empty speaker cue at the reported line. "
                                "Every retained cue must have source-grounded spoken text after any parentheticals. "
                                "Do not invent dialogue to fill an empty cue. Remove a stray or duplicate empty "
                                "cue when it has no speech; narrate source-grounded nonverbal behavior when needed. "
                                "Preserve all existing valid dialogue, speaker identities, approved inline tags, "
                                "listener reactions, and their order. The repaired scene must retain at least one "
                                "source-grounded spoken or narrated utterance; never return a heading-only scene."
                            )
                        elif exc.reason == "missing_speech":
                            description = (
                                "Generated Fountain contains missing_speech: missing text or a tag-only utterance."
                            )
                            revision_direction = (
                                "Repair only the invalid utterance. Keep all valid dialogue. "
                                "Narrate nonverbal behavior or attach a vocal tag to an existing spoken turn; "
                                "every retained cue must have source-grounded spoken text."
                            )
                        else:
                            description = (
                                f"Generated Fountain contains {exc.reason} at line_number={exc.line_number}."
                            )
                            revision_direction = (
                                "Repair the reported speaker or speech notation at its location. Use only standalone "
                                "cues for listed speakers or the permitted narrator. Keep valid dialogue, speaker "
                                "identities, and their order. Rebuild the affected passage from source evidence "
                                "wherever the latest rejected scene cannot be repaired in place."
                            )
                        repair_issues = [
                            QualityIssue(
                                scene_number=plan.scene_number,
                                issue_type="fountain_invalid",
                                severity="major",
                                event_ids=event_ids,
                                source_anchors=source_anchors,
                                preservation_condition=(
                                    "Preserve source events, dialogue meaning, and character identity."
                                ),
                                description=description,
                                revision_direction=revision_direction,
                            )
                        ]
                except (GeneratedSceneStructureError, ContentLanguageMismatch) as exc:
                    if ensure_not_cancelled:
                        ensure_not_cancelled()
                    exhausted = regeneration_attempts[plan.scene_number] >= self.config.scene_regeneration_max_retries
                    reason = exc.reason if isinstance(exc, GeneratedSceneStructureError) else type(exc).__name__
                    parsed_scene_count = (
                        (exc.context or {}).get("parsed_scene_count")
                        if isinstance(exc, GeneratedSceneStructureError) else None
                    )
                    logger.log(
                        logging.WARNING if exhausted else logging.INFO,
                        "Generated scene validation failed; %s scene_number=%d reason=%s "
                        "attempt_count=%d max_attempts=%d parsed_scene_count=%s",
                        "attempts exhausted" if exhausted else "regenerating",
                        plan.scene_number,
                        reason,
                        regeneration_attempts[plan.scene_number] + 1,
                        self.config.scene_regeneration_max_attempts,
                        parsed_scene_count,
                    )
                    if exhausted:
                        if isinstance(exc, GeneratedSceneStructureError):
                            raise _scene_structure_failure(
                                exc, plan.scene_number, regeneration_attempts[plan.scene_number],
                                self.config.scene_regeneration_max_retries,
                            ) from exc
                        raise
                    _reserve_regeneration(plan.scene_number)
                    if isinstance(exc, GeneratedSceneStructureError):
                        description = f"Generated Fountain failed structural validation: {reason}."
                        if parsed_scene_count is not None:
                            description += f" Parsed scene count: {parsed_scene_count}."
                        direction = (
                            "Return only the Fountain body belonging to planned_scene. Start with a standalone "
                            "@speaker cue and omit all scene headings and numbers. Keep source-grounded dialogue "
                            "and narration belonging to this scene in their original order."
                        )
                        if reason == "combined_speaker_cue":
                            direction += (
                                " Use one listed character per cue. Separate merged turns using source "
                                "evidence. For shared speech, use source-grounded narrator attribution."
                            )
                        if reason in _SCENE_RESPONSE_FAILURES:
                            piece = ""
                            direction += (
                                " The previous response had no usable Fountain body. Rebuild from the adopted "
                                "scene plan and source evidence, and fill the fountain_body JSON field."
                            )
                        if regeneration_attempts[plan.scene_number] > 1:
                            direction += (
                                " The earlier repair failed. Rebuild the scene from its adopted plan and source "
                                "evidence wherever the latest rejected scene cannot be repaired in place."
                            )
                        repair_issues = [
                            QualityIssue(
                                scene_number=plan.scene_number,
                                issue_type="fountain_invalid",
                                severity="major",
                                event_ids=plan.retained_event_ids[:1],
                                source_anchors=[material.source_anchor for material in context.source_material[:1]],
                                preservation_condition=(
                                    "Keep source-grounded events and valid speech for the planned scene."
                                ),
                                description=description,
                                revision_direction=direction,
                            )
                        ]

        for plan in planned_scenes:
            if ensure_not_cancelled:
                ensure_not_cancelled()
            scene_fountains[plan.scene_number] = _write_valid_scene(plan)

        full_fountain = "\n".join(scene_fountains[plan.scene_number].strip() for plan in planned_scenes) + "\n"
        return AdaptationResult(
            fountain=full_fountain,
            source_context=source_context,
            story_plan=narrative_plan.story_plan,
            story_events=tuple(story_events),
            character_knowledge=tuple(narrative_plan.character_knowledge),
            planned_scenes=tuple(planned_scenes),
            scene_contexts=scene_contexts,
            scene_fountains=dict(scene_fountains),
            revision_count={plan.scene_number: regeneration_attempts[plan.scene_number] for plan in planned_scenes},
            source_language=source_language,
            generation_policy=generation_policy,
            generation_notes=tuple(narrative_plan.generation_notes),
        )
