"""Synthetic validation tests for the restructured Vertex analysis contract."""

import json
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml
from pydantic import ValidationError

from narravant.core.fountain import FountainParser
from narravant.core.settings import Settings
from narravant.core.valence_vector import default_valence_vectorizer
from narravant.services.narrative_adaptation import (
    CausalEdge,
    CausalPlotGraph,
    CharacterKnowledge,
    SourceAnchor,
    SourceContext,
    SourceUnit,
    StoryEvent,
)
from narravant.services.vertex_analysis import (
    TURNING_POINT_LABELS,
    GeneratedAnalysis,
    IdentifiedSourceTurningPointResult,
    NotApplicableSourceTurningPointResult,
    PlannedSceneResult,
    PlannedScenesResult,
    PlannedStoryPlanResult,
    VertexDocumentAnalyzer,
    generated_analysis_json_schema,
)


def make_valid_generated(scene_count: int = 3) -> dict:
    return {
        "metadata": {
            "title": "テスト作品",
            "logline": "あらすじ",
            "synopsis": "概要",
            "theme_setting": "自己受容。根拠は第1、2シーン",
        },
        "valence": [4, 2, 7][:scene_count],
        "tension": [0, 3, -3][:scene_count],
        "characters": [
            {
                "name": "主人公",
                "external_goal": "救出",
                "internal_need": "自立",
                "fear_or_cost": "喪失",
                "obstacle": "敵対者",
                "choice": "退路を断つ",
                "agency": "主体的に選ぶ",
                "goal_to_outcome": "救出願望→共闘の達成",
                "related_turning_points": [3, 5],
                "emotion_arc": [0, 4, 7][:scene_count],
                "voice_traits": "落ち着いた主人公の声",
                "voice_cast": "若い女性",
            }
        ],
        "narrator": {"voice_traits": "落ち着いた語り手の声", "voice_cast": "年配の男性"},
        "turning_points": [
            {
                "tp_number": tp_number,
                "availability": "identified",
                "scene_number": 1,
                "change": f"物語の変化{tp_number}",
                "involved_characters": [
                    {
                        "name": "主人公",
                        "goal": "救出",
                        "conflict": "包囲",
                        "choice": "突入",
                        "action": "突入した",
                        "change": "覚悟が固まった",
                    }
                ],
                "reason": None,
            }
            for tp_number in range(1, 6)
        ],
    }


def parse_generated(payload: dict) -> GeneratedAnalysis:
    return GeneratedAnalysis.model_validate_json(json.dumps(payload, ensure_ascii=False))


def _parsed_stub():
    fountain = (
        "Title: テスト作品\n\nINT. ROOM - DAY #1#\n\n真理は窓を見る。\n\n"
        "INT. HALL - NIGHT #2#\n\nAction.\n\nINT. ROOM - DAY #3#\n\nAction."
    )
    return FountainParser.parse(fountain)


def test_valid_payload_canonicalizes_with_server_labels():
    generated = parse_generated(make_valid_generated())
    canonical = VertexDocumentAnalyzer._canonicalize(_parsed_stub(), generated, max_points=36)

    assert canonical.turning_points[0]["label"] == TURNING_POINT_LABELS[1]
    assert canonical.turning_points[4]["label"] == TURNING_POINT_LABELS[5]
    assert canonical.emotion_arc["valence_vector"] == default_valence_vectorizer.vectorize(
        canonical.emotion_arc["valence"]
    )
    assert canonical.emotion_arc["characters"] == {"主人公": [0, 4, 7]}
    assert canonical.emotion_arc["scene_mapping"] == [
        {
            "point_number": 1,
            "start_scene_number": 1,
            "end_scene_number": 1,
            "representative_scene_number": 1,
        },
        {
            "point_number": 2,
            "start_scene_number": 2,
            "end_scene_number": 2,
            "representative_scene_number": 2,
        },
        {
            "point_number": 3,
            "start_scene_number": 3,
            "end_scene_number": 3,
            "representative_scene_number": 3,
        },
    ]


def test_canonicalize_adds_spoken_character_omitted_from_main_profiles():
    source = """Title: 全話者

INT. 森 - 昼 #1#

@主人公
進むぞ。

@専門の猟師
ここは危険だ。

INT. 森 - 夜 #2#

地面が暗く沈んだ。

INT. 山 - 朝 #3#

風が吹いた。
"""
    generated = parse_generated(make_valid_generated())

    canonical = VertexDocumentAnalyzer._canonicalize(
        FountainParser.parse(source), generated, max_points=36
    )

    assert [profile["name"] for profile in canonical.characters] == ["主人公", "専門の猟師"]
    omitted = canonical.characters[1]
    assert omitted["voice_traits"] == ""
    assert omitted["external_goal"] is None
    assert canonical.emotion_arc["characters"]["専門の猟師"] == [0, 0, 0]


def test_turning_points_availability_variants_normalized():
    payload = make_valid_generated()
    # Simulate Gemini returning 'available' instead of 'identified'
    for tp in payload["turning_points"]:
        tp["availability"] = "available"
    generated = parse_generated(payload)
    for tp in generated.turning_points:
        assert tp.availability == "identified"


@pytest.mark.parametrize(
    "field, value",
    [
        ("valence", [0, 4, 4]),
        ("valence", [4, 4, 8]),
        ("valence", [4, 4.5, 4]),
        ("tension", [-4, 0, 0]),
        ("tension", [0, 0, 4]),
        ("tension", [0, 0.5, 0]),
    ],
)
def test_out_of_range_scales_are_rejected(field, value):
    payload = make_valid_generated()
    payload[field] = value
    with pytest.raises((ValueError, ValidationError)):
        VertexDocumentAnalyzer._validate_generated(parse_generated(payload), scene_count=3, max_main_characters=6)


def test_character_arc_length_must_match_and_zero_means_absence():
    payload = make_valid_generated()
    payload["characters"][0]["emotion_arc"] = [0, 4]
    with pytest.raises((ValueError, ValidationError)):
        VertexDocumentAnalyzer._validate_generated(parse_generated(payload), scene_count=3, max_main_characters=6)

    payload = make_valid_generated()
    payload["characters"][0]["emotion_arc"] = [0, 4, 99]
    with pytest.raises(ValueError, match="character emotion arc scale"):
        VertexDocumentAnalyzer._validate_generated(parse_generated(payload), scene_count=3, max_main_characters=6)


def test_character_count_must_not_exceed_the_configured_cap():
    """Removing the configured cap from post-parse validation must fail."""
    payload = make_valid_generated()
    payload["characters"].append({**payload["characters"][0], "name": "相棒"})

    with pytest.raises(ValueError, match="character count"):
        VertexDocumentAnalyzer._validate_generated(parse_generated(payload), scene_count=3, max_main_characters=1)


def test_generated_response_schema_uses_the_runtime_character_cap():
    """Returning an unconstrained characters array in Gemini's schema must fail."""
    schema = generated_analysis_json_schema(max_main_characters=2)

    assert schema["properties"]["characters"]["maxItems"] == 2
    for profile in ("MainCharacterProfile", "NarratorProfile"):
        section = schema["$defs"][profile]
        assert "voice_cast" in section["required"]
        label = section["properties"]["voice_cast"]
        assert label["type"] == "string"
        assert "enum" not in label


def test_analysis_prompt_names_the_runtime_character_cap():
    """Dropping the configured cap from Gemini instructions must fail."""
    prompt = VertexDocumentAnalyzer._analysis_prompt(_parsed_stub(), max_main_characters=2)

    assert "up to 2 retained speaking characters" in prompt


def test_analysis_prompt_uses_only_stable_source_character_traits_for_voice_profile():
    from narravant.services.narrative_adaptation import CharacterKnowledge

    source_card = CharacterKnowledge(
        character_name="NOBU",
        evidence_event_ids=["event1"],
        defining_traits=["年齢が明記された老職人。低くかすれた声。"],
        state_by_event={"event1": "この場面では怒っている"},
        knowledge_by_event={"event1": "秘密を知った"},
    )

    prompt = VertexDocumentAnalyzer._analysis_prompt(
        _parsed_stub(),
        expected_characters=["NOBU"],
        max_main_characters=6,
        source_character_cards=[source_card],
    )
    unrelated_prompt = VertexDocumentAnalyzer._analysis_prompt(
        _parsed_stub(),
        expected_characters=["MAYA"],
        max_main_characters=6,
        source_character_cards=[source_card],
    )

    assert "年齢が明記された老職人" in prompt
    assert "この場面では怒っている" not in prompt
    assert "秘密を知った" not in prompt
    assert "Do not assert a concrete age unless it is supported by the source character information" in prompt
    assert "年齢が明記された老職人" not in unrelated_prompt


def test_validation_requires_every_retained_speaking_character_profile():
    payload = make_valid_generated()
    with pytest.raises(ValueError, match="character profiles missing"):
        VertexDocumentAnalyzer._validate_generated(
            parse_generated(payload),
            scene_count=3,
            max_main_characters=6,
            required_character_names=["主人公", "専門の猟師"],
        )


def test_validation_requires_non_empty_voice_traits():
    payload = make_valid_generated()
    payload["characters"][0]["voice_traits"] = ""
    with pytest.raises(ValueError, match="character voice traits"):
        VertexDocumentAnalyzer._validate_generated(
            parse_generated(payload), scene_count=3, max_main_characters=6
        )


def test_analysis_prompt_requires_profiles_for_retained_cues():
    parsed = FountainParser.parse(
        "Title: 話者\n\nINT. 森 - 昼 #1#\n\n@専門の猟師\nここは危険だ。"
    )
    prompt = VertexDocumentAnalyzer._analysis_prompt(
        parsed, expected_characters=["専門の猟師"], max_main_characters=6
    )
    assert "専門の猟師" in prompt
    assert "complete profile" in prompt
    assert "Compare the narrator with each principal speaking character" in prompt
    assert "Every non-narrator @cue" in prompt


def test_vertex_usage_audit_combines_candidate_and_thought_tokens_only():
    """A total token count includes prompt tokens and cannot enforce the output budget."""
    assert VertexDocumentAnalyzer._combined_output_tokens(20, 4) == 24
    assert VertexDocumentAnalyzer._combined_output_tokens(20, None) is None


def test_source_plan_requires_five_ordered_turning_point_dispositions() -> None:
    with pytest.raises(ValidationError):
        NotApplicableSourceTurningPointResult(
            tp_number=2,
            label=TURNING_POINT_LABELS[2],
        )

    turning_points = [
        IdentifiedSourceTurningPointResult(
            tp_number=1,
            label=TURNING_POINT_LABELS[1],
            availability="identified",
            event_ids=["ev_1"],
            change="主人公が冒険に踏み出す。",
        ),
        *[
            NotApplicableSourceTurningPointResult(
                tp_number=tp_number,
                label=TURNING_POINT_LABELS[tp_number],
                availability="not_applicable",
                reason="この短い原作には独立した該当イベントがない。",
            )
            for tp_number in range(2, 6)
        ],
    ]
    base = {
        "turning_points": turning_points,
        "important_event_ids": ["ev_1"],
        "central_theme": "好奇心",
        "intended_outcome": "主人公が旅を始める。",
        "presentation_order_event_ids": ["ev_1"],
    }
    assert len(PlannedStoryPlanResult(**base).turning_points) == 5
    with pytest.raises(ValidationError):
        PlannedStoryPlanResult(**{**base, "turning_points": list(reversed(turning_points))})


def test_source_plan_normalizes_known_turning_point_availability_aliases() -> None:
    turning_points = [
        {
            "tp_number": 1,
            "label": TURNING_POINT_LABELS[1],
            "availability": "available",
            "event_ids": ["ev_1"],
            "change": "主人公が行動を起こす。",
        },
        *[
            {
                "tp_number": tp_number,
                "label": TURNING_POINT_LABELS[tp_number],
                "availability": "not_available",
                "reason": "原作に独立した該当イベントがない。",
            }
            for tp_number in range(2, 6)
        ],
    ]

    result = PlannedStoryPlanResult(
        turning_points=turning_points,
        important_event_ids=["ev_1"],
        central_theme="自立",
        intended_outcome="主人公が行動を続ける。",
        presentation_order_event_ids=["ev_1"],
    )

    assert [point.availability for point in result.turning_points] == ["identified"] + [
        "not_applicable"
    ] * 4


def test_plan_schema_requires_evidence_for_identified_turning_points() -> None:
    schema = PlannedScenesResult.model_json_schema()
    turning_point = schema["$defs"]["PlannedStoryPlanResult"]["properties"]["turning_points"]["items"]

    def resolve(reference: dict) -> dict:
        while "$ref" in reference:
            definition_name = reference["$ref"].rsplit("/", 1)[-1]
            reference = schema["$defs"][definition_name]
        return reference

    variants = turning_point.get("oneOf") or turning_point.get("anyOf")
    assert variants is not None
    identified = next(
        resolve(variant)
        for variant in variants
        if resolve(variant)["properties"]["availability"].get("const") == "identified"
        or "identified" in resolve(variant)["properties"]["availability"].get("enum", [])
    )
    not_applicable = next(
        resolve(variant)
        for variant in variants
        if resolve(variant)["properties"]["availability"].get("const") == "not_applicable"
        or "not_applicable" in resolve(variant)["properties"]["availability"].get("enum", [])
    )

    assert {"event_ids", "change"} <= set(identified["required"])
    assert identified["properties"]["event_ids"].get("minItems", 0) >= 1
    assert identified["properties"]["change"].get("minLength", 0) >= 1
    assert "reason" in not_applicable["required"]
    assert not_applicable["properties"]["event_ids"].get("maxItems") == 0


def test_plan_scenes_prompt_receives_source_maps_and_keeps_reader_order() -> None:
    source_context = SourceContext.from_text(
        "abcdefghijkl",
        [SourceUnit(unit_id="su_1", source_anchor=SourceAnchor.text(0, 12))],
    )
    first = StoryEvent(
        event_id="ev_1",
        summary="主人公が扉を見る",
        source_anchor=SourceAnchor.text(0, 3),
        character_states={"主人公": "立ち止まる"},
    )
    second = StoryEvent(
        event_id="ev_2",
        summary="主人公が扉を開ける",
        source_anchor=SourceAnchor.text(7, 10),
        knowledge_changes={"主人公": "奥に人がいると知る"},
    )
    dag = CausalPlotGraph(
        events=[first, second],
        edges=[CausalEdge(from_node_id="ev_2", to_node_id="ev_1", strength="high")],
    )
    character = CharacterKnowledge(
        character_name="主人公",
        evidence_event_ids=["ev_1", "ev_2"],
        state_by_event={"ev_1": "立ち止まる"},
        knowledge_by_event={"ev_2": "奥に人がいると知る"},
    )
    turning_points = [
        {
            "tp_number": 1,
            "label": TURNING_POINT_LABELS[1],
            "availability": "identified",
            "event_ids": ["ev_1"],
            "change": "主人公が進む機会を得る。",
        },
        *[
            {
                "tp_number": tp_number,
                "label": TURNING_POINT_LABELS[tp_number],
                "availability": "not_applicable",
                "reason": "この短い原作には独立した該当イベントがない。",
            }
            for tp_number in range(2, 6)
        ],
    ]
    response = PlannedScenesResult(
        story_plan={
            "turning_points": turning_points,
            "important_event_ids": ["ev_1", "ev_2"],
            "character_motivations": {"主人公": "扉の向こうを知りたい"},
            "central_theme": "好奇心",
            "intended_outcome": "主人公が真実を知る。",
            "presentation_order_event_ids": ["ev_1", "ev_2"],
        },
        character_knowledge=[character],
        scenes=[
            PlannedSceneResult(
                scene_number=1,
                heading="INT. ROOM - DAY #1#",
                source_unit_ids=["su_1"],
                retained_event_ids=["ev_1"],
                purpose="扉に気づく",
                characters=["主人公"],
                causal_notes="主人公は扉を見つける。",
            ),
            PlannedSceneResult(
                scene_number=2,
                heading="INT. ROOM - DAY #2#",
                source_unit_ids=["su_1"],
                retained_event_ids=["ev_2"],
                purpose="扉を開く",
                characters=["主人公"],
                causal_notes="先の場面の後に扉を開く。",
                dependency_scene_numbers=[1],
            ),
        ],
    )
    captured: list[str] = []
    analyzer = object.__new__(VertexDocumentAnalyzer)
    analyzer.planning_max_output_tokens = 1024
    analyzer.planning_max_attempts = 2
    analyzer.processing_timeout_seconds = 60
    analyzer.retry_backoff_seconds = 0

    def collect(*, contents, **_kwargs):
        captured.append(contents)
        return SimpleNamespace(text=response.model_dump_json(), received_characters=len(response.model_dump_json()))

    analyzer._collect_stream_text = collect
    result = VertexDocumentAnalyzer.plan_scenes(
        analyzer,
        dag,
        source_context,
        [character],
        source_language="ja",
    )

    assert result.story_plan.presentation_order_event_ids == ["ev_1", "ev_2"]
    assert '"unit_id": "su_1"' in captured[0]
    assert '"character_name": "主人公"' in captured[0]
    assert 'CHARACTER NAME LITERALS:\n["主人公"]' in captured[0]
    assert '"knowledge_by_event": {"ev_2": "奥に人がいると知る"}' in captured[0]
    assert '"from_event_id": "ev_2", "to_event_id": "ev_1"' in captured[0]
    assert 'EXPECTED PRESENTATION ORDER EVENT IDS:\n["ev_1", "ev_2"]' in captured[0]
    assert captured[0].index('"event_id": "ev_1"') < captured[0].index('"event_id": "ev_2"')
    required_plan_literals = [
        *[
            f'"tp_number": {number}, "label": "{label}"'
            for number, label in TURNING_POINT_LABELS.items()
        ],
        "#<scene_number>#",
    ]
    missing_plan_literals = [value for value in required_plan_literals if value not in captured[0]]
    assert missing_plan_literals == []


def test_reader_keeps_individual_speaker_identities_for_shared_events() -> None:
    """共同動作・会話の組合せを新しい人物名へ昇格させない。"""
    analyzer = object.__new__(VertexDocumentAnalyzer)
    analyzer.reader_max_output_tokens = 1024
    requests = []

    def collect(**kwargs):
        requests.append(kwargs)
        return SimpleNamespace(text='{"events": []}')

    analyzer._collect_stream_text = collect
    source = "アヤは旅人に尋ねた。旅人が答え、後でアヤとレンは一緒に礼を言った。"
    analyzer.read_text_window(source, SourceAnchor.text(0, len(source)), source_language="ja")

    prompt = requests[0]["contents"]
    assert "Use one individual character per mapping key" in prompt
    assert "Do not turn a relationship pair or jointly acting people into a character name" in prompt
    assert "Keep unnamed speakers identifiable by their source role" in prompt
    assert "For relationship_changes, key by the individual" in prompt

def test_turning_points_must_be_exactly_five_in_order():
    payload = make_valid_generated()
    payload["turning_points"] = payload["turning_points"][:4]
    with pytest.raises(ValueError, match="turning points must be exactly five"):
        VertexDocumentAnalyzer._validate_generated(parse_generated(payload), scene_count=3, max_main_characters=6)


def test_turning_point_scene_number_must_exist():
    payload = make_valid_generated()
    payload["turning_points"][2]["scene_number"] = 99
    with pytest.raises(ValueError, match="turning point scene number"):
        VertexDocumentAnalyzer._validate_generated(parse_generated(payload), scene_count=3, max_main_characters=6)


def test_related_turning_points_must_reference_existing_tp():
    payload = make_valid_generated()
    payload["characters"][0]["related_turning_points"] = [6]
    with pytest.raises(ValueError, match="related turning points"):
        VertexDocumentAnalyzer._validate_generated(parse_generated(payload), scene_count=3, max_main_characters=6)


def test_theme_setting_requires_in_range_scene_citation():
    payload = make_valid_generated()
    payload["metadata"]["theme_setting"] = "自己受容。"
    with pytest.raises(ValueError, match="theme setting must cite scene numbers"):
        VertexDocumentAnalyzer._validate_generated(parse_generated(payload), scene_count=3, max_main_characters=6)

    payload = make_valid_generated()
    payload["metadata"]["theme_setting"] = "自己受容。根拠は第99シーン"
    with pytest.raises(ValueError, match="existing scene numbers"):
        VertexDocumentAnalyzer._validate_generated(parse_generated(payload), scene_count=3, max_main_characters=6)


def test_correction_reason_covers_new_rules():
    assert VertexDocumentAnalyzer._correction_reason(ValueError("overall valence length")) == "valence_length"
    assert VertexDocumentAnalyzer._correction_reason(ValueError("overall valence scale")) == "valence_scale"
    assert VertexDocumentAnalyzer._correction_reason(ValueError("tension length")) == "tension_length"
    assert VertexDocumentAnalyzer._correction_reason(ValueError("tension scale")) == "tension_scale"
    assert VertexDocumentAnalyzer._correction_reason(ValueError("turning points must be exactly five in order")) == (
        "turning_points"
    )
    assert VertexDocumentAnalyzer._correction_reason(ValueError("related turning points")) == "related_turning_points"
    assert VertexDocumentAnalyzer._correction_reason(ValueError("theme setting must cite scene numbers")) == (
        "theme_citation"
    )


def test_valid_payload_with_not_applicable_tp_and_empty_characters():
    payload = make_valid_generated()
    payload["characters"] = []
    payload["turning_points"][1] = {
        "tp_number": 2,
        "availability": "not_applicable",
        "scene_number": None,
        "change": None,
        "involved_characters": [],
        "reason": "原作内に該当する転換は確認できない。",
    }
    # Scene 1 has TP 1
    payload["turning_points"][0]["availability"] = "identified"
    payload["turning_points"][0]["reason"] = None
    for i in range(2, 5):
        payload["turning_points"][i]["availability"] = "identified"
        payload["turning_points"][i]["reason"] = None

    generated = parse_generated(payload)
    canonical = VertexDocumentAnalyzer._canonicalize(_parsed_stub(), generated, max_points=36)

    assert canonical.characters == []
    assert canonical.turning_points[1]["availability"] == "not_applicable"
    assert canonical.turning_points[1]["label"] == TURNING_POINT_LABELS[2]
    assert canonical.turning_points[1]["scene_number"] is None
    assert canonical.turning_points[1]["change"] is None
    assert canonical.turning_points[1]["involved_characters"] == []
    assert canonical.turning_points[1]["reason"] == "原作内に該当する転換は確認できない。"


sample_char = [
    {
        "name": "A",
        "goal": "g",
        "conflict": "c",
        "choice": "q",
        "action": "a",
        "change": "d",
    }
]


@pytest.mark.parametrize(
    "invalid_tp",
    [
        {
            "tp_number": 2,
            "availability": "not_applicable",
            "scene_number": 1,
            "change": None,
            "involved_characters": [],
            "reason": "理由",
        },
        {
            "tp_number": 2,
            "availability": "not_applicable",
            "scene_number": None,
            "change": "変化",
            "involved_characters": [],
            "reason": "理由",
        },
        {
            "tp_number": 2,
            "availability": "not_applicable",
            "scene_number": None,
            "change": None,
            "involved_characters": sample_char,
            "reason": "理由",
        },
        {
            "tp_number": 2,
            "availability": "not_applicable",
            "scene_number": None,
            "change": None,
            "involved_characters": [],
            "reason": "",
        },
        {
            "tp_number": 2,
            "availability": "identified",
            "scene_number": None,
            "change": "変化",
            "involved_characters": sample_char,
            "reason": None,
        },
        {
            "tp_number": 2,
            "availability": "identified",
            "scene_number": 1,
            "change": "変化",
            "involved_characters": [],
            "reason": None,
        },
        {
            "tp_number": 2,
            "availability": "identified",
            "scene_number": 1,
            "change": "変化",
            "involved_characters": sample_char,
            "reason": "余計な理由",
        },
    ],
)
def test_invalid_turning_point_variants_are_rejected(invalid_tp: dict):
    payload = make_valid_generated()
    for i in range(5):
        payload["turning_points"][i]["availability"] = "identified"
        payload["turning_points"][i]["reason"] = None
    payload["turning_points"][1] = invalid_tp
    with pytest.raises((ValueError, ValidationError)):
        parse_generated(payload)


@pytest.mark.parametrize("missing", ["character", "narrator"])
def test_analysis_retries_missing_cast_instead_of_guessing_a_label(monkeypatch, missing):
    incomplete = _language_payload(EN)
    profile = incomplete["characters"][0] if missing == "character" else incomplete["narrator"]
    profile.pop("voice_cast", None)
    analyzer, calls = _fake_analysis_analyzer(monkeypatch, [incomplete, _language_payload(EN)])
    result = analyzer.analyze(_recovery_source(), lambda _: None, source_language="en")
    assert len(calls) == 2
    assert result.narrator["voice_cast"] == "Older Man"
    assert result.characters[0]["voice_cast"] == "Lively Young Woman"


@pytest.mark.parametrize("label", [
    "若い声", "高齢の声", "老人", "中性的な声", "Young Voice", "Androgynous", "older_male",
    "とても落ち着いた年配の女性", "Very Calm Young Woman", "A\nMan", "女・声", " ", "A\u202eMan",
])
def test_generated_cast_rejects_vague_or_invalid_labels(label):
    payload = make_valid_generated()
    payload["narrator"]["voice_cast"] = label
    with pytest.raises(ValidationError):
        parse_generated(payload)


def test_voice_traits_in_generated_and_canonical_analysis():
    payload = make_valid_generated()
    payload["narrator"] = {"voice_traits": "落ち着いた中低音のナレーション"}
    payload["characters"][0]["voice_traits"] = "力強い熱血漢の声"

    payload["narrator"]["voice_cast"] = "年配の男性"
    payload["characters"][0]["voice_cast"] = "若い女性"
    generated = parse_generated(payload)
    assert generated.narrator.voice_traits == "落ち着いた中低音のナレーション"
    assert generated.characters[0].voice_traits == "力強い熱血漢の声"

    canonical = VertexDocumentAnalyzer._canonicalize(_parsed_stub(), generated, max_points=36)
    assert canonical.narrator == {"voice_traits": "落ち着いた中低音のナレーション", "voice_cast": "年配の男性"}
    assert canonical.characters[0]["voice_cast"] == "若い女性"
    assert canonical.characters[0]["voice_traits"] == "力強い熱血漢の声"


EN = "The river rose, and she knew that her friend must find shelter with the group."
JA = "川の水が増えたため、少女は友人と一緒に安全な小屋を探しました。二人は協力しながら出口を見つけました。"


def _fake_analysis_analyzer(monkeypatch, payloads):
    from types import SimpleNamespace

    analyzer = object.__new__(VertexDocumentAnalyzer)
    analyzer.analysis_max_attempts = 2
    analyzer.retry_backoff_seconds = 0
    analyzer.processing_timeout_seconds = 60
    analyzer.max_main_characters = 6
    analyzer.emotion_arc_max_points = 36
    calls = []
    responses = iter(payloads)

    def collect(**kwargs):
        calls.append(kwargs)
        response = next(responses)
        if isinstance(response, Exception):
            raise response
        value = json.dumps(response, ensure_ascii=False)
        return SimpleNamespace(text=value, received_characters=len(value))

    monkeypatch.setattr(analyzer, "_collect_stream_text", collect)
    return analyzer, calls


def _language_payload(description: str) -> dict:
    payload = make_valid_generated(3)
    payload["metadata"].update(
        title="Synthetic storm", logline=description, synopsis=description
    )
    payload["characters"][0]["name"] = "MAYA"
    for point in payload["turning_points"]:
        point["involved_characters"][0]["name"] = "MAYA"
    if description == EN:
        payload["metadata"]["theme_setting"] = "Cooperation. Evidence: Scenes 1, 2."
        for profile in payload["characters"]:
            for key in (
                "external_goal",
                "internal_need",
                "fear_or_cost",
                "obstacle",
                "choice",
                "agency",
                "goal_to_outcome",
                "voice_traits",
            ):
                profile[key] = EN
        payload["characters"][0]["voice_cast"] = "Lively Young Woman"
        payload["narrator"]["voice_cast"] = "Older Man"
        payload["narrator"]["voice_traits"] = EN
        for point in payload["turning_points"]:
            point["change"] = EN
            for person in point["involved_characters"]:
                for key in ("goal", "conflict", "choice", "action", "change"):
                    person[key] = EN
    return payload


def test_short_cast_labels_follow_the_source_language(monkeypatch):
    bad = _language_payload(EN)
    bad["narrator"]["voice_cast"] = "年配の男性"
    analyzer, calls = _fake_analysis_analyzer(monkeypatch, [bad, _language_payload(EN)])
    result = analyzer.analyze(_recovery_source(), lambda _: None, source_language="en")
    assert len(calls) == 2
    assert result.narrator["voice_cast"] == "Older Man"


def test_analysis_retries_wrong_language_within_existing_budget(monkeypatch):
    analyzer, calls = _fake_analysis_analyzer(
        monkeypatch, [_language_payload(JA), _language_payload(EN)]
    )
    result = analyzer.analyze(_recovery_source(), lambda _: None, source_language="en")
    assert result.metadata["synopsis"] == EN
    assert len(calls) == 2
    assert "output_language" in calls[1]["contents"]
    assert calls[0]["processing_deadline"] == calls[1]["processing_deadline"]


@pytest.mark.parametrize(
    ("section", "field", "wrong_text"),
    [
        ("metadata", "synopsis", JA),
        ("characters", "voice_traits", JA),
        ("turning_points", "change", JA),
        ("characters", "external_goal", "家に戻りたい。"),
    ],
    ids=["synopsis", "voice-traits", "turning-point", "short-character-goal"],
)
def test_analysis_rejects_single_field_language_mismatch(monkeypatch, section, field, wrong_text):
    payload = _language_payload(EN)
    target = payload[section]
    (target[0] if isinstance(target, list) else target)[field] = wrong_text
    analyzer, calls = _fake_analysis_analyzer(monkeypatch, [payload, _language_payload(EN)])
    analyzer.analyze(_recovery_source(), lambda _: None, source_language="en")
    assert "output_language" in calls[1]["contents"]


def test_analysis_accepts_english_with_japanese_character_and_work_name(monkeypatch):
    payload = _language_payload(EN)
    payload["metadata"]["title"] = "羅生門"
    payload["characters"][0]["name"] = "下人"
    for point in payload["turning_points"]:
        point["involved_characters"][0]["name"] = "下人"
    analyzer, calls = _fake_analysis_analyzer(monkeypatch, [payload])
    source = "Title: 羅生門\n\n" + "\n\n".join(
        f"INT. GATE - DAY #{n}#\n\n@下人\n{EN}" for n in range(1, 4)
    )
    result = analyzer.analyze(source, lambda _: None, source_language="en")
    assert result.metadata["title"] == "羅生門"
    assert result.characters[0]["name"] == "下人"
    assert len(calls) == 1


def _recovery_source() -> str:
    return "Title: Synthetic storm\n\n" + "\n\n".join(
        f"INT. CABIN - DAY #{n}#\n\n@MAYA\n{EN}" for n in range(1, 4)
    )


def test_analysis_requests_json_from_first_attempt_without_schema_negotiation(monkeypatch):
    analyzer, calls = _fake_analysis_analyzer(monkeypatch, [_language_payload(EN)])
    result = analyzer.analyze(_recovery_source(), lambda _: None, source_language="en")
    assert result.metadata["synopsis"] == EN
    assert len(calls) == 1
    assert calls[0]["config"] == {"response_mime_type": "application/json"}
    assert "OUTPUT JSON SCHEMA:" in calls[0]["contents"]
    assert "emotion_arc" in calls[0]["contents"] and "turning_points" in calls[0]["contents"]


def test_short_import_analysis_uses_configured_thinking_before_retrying_with_the_normal_level(monkeypatch, tmp_path):
    bad = _language_payload(EN)
    bad["valence"] = [4]
    analyzer, calls = _fake_analysis_analyzer(monkeypatch, [bad, _language_payload(EN)])
    analyzer.model = "gemini-3.8-flash"
    analyzer.thinking_level = "HIGH"
    analyzer.safety_threshold = "BLOCK_NONE"
    analyzer.max_output_tokens = 65536
    monkeypatch.setenv("GEMINI_API_KEY", "synthetic-key")
    monkeypatch.setenv("SQLITE_DB_PATH", "runtime/test.sqlite3")
    monkeypatch.setenv("LOG_LEVEL", "INFO")
    config_path = Path(__file__).resolve().parents[1] / "config.yaml"
    config = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    analysis = config["gemini"]["operation_settings"]["screenplay_analysis"]
    analysis["thinking_level"] = "XHIGH"
    analysis["short_script"].update(
        thinking_level="LOW", max_scenes=3, max_characters=len(_recovery_source()),
    )
    (tmp_path / "config.yaml").write_text(yaml.safe_dump(config), encoding="utf-8")
    analyzer._settings = Settings.load(tmp_path)

    result = analyzer.analyze(_recovery_source(), lambda _: None, source_language="en", prefer_fast_analysis=True)

    assert result.metadata["synopsis"] == EN
    requests = [analyzer._request_config(call["config"], operation=call["operation"]) for call in calls]
    assert [request["thinking_config"]["thinking_level"] for request in requests] == ["LOW", "XHIGH"]
    assert all(request["max_output_tokens"] == 65536 for request in requests)
    assert calls[0]["processing_deadline"] == calls[1]["processing_deadline"]


@pytest.mark.parametrize(
    "case", [
        "normal_analysis", "scene_limit", "character_limit", "different_model", "lower_default_level",
        "no_retry_budget", "disabled",
    ],
)
def test_fast_analysis_preserves_the_default_thinking_level_outside_short_imports(monkeypatch, case):
    analyzer, calls = _fake_analysis_analyzer(monkeypatch, [_language_payload(EN)])
    analyzer.model = "gemini-4-hydrogen" if case == "different_model" else "gemini-3.8-flash"
    analyzer.thinking_level = "LOW" if case == "lower_default_level" else "HIGH"
    if case == "no_retry_budget":
        analyzer.analysis_max_attempts = 1
    source = _recovery_source()
    profile = SimpleNamespace(
        model="gemini-3.8-flash", thinking_level="MEDIUM",
        max_scenes=2 if case == "scene_limit" else 3,
        max_characters=len(source) - (case == "character_limit"),
    )
    analyzer._settings = SimpleNamespace(gemini_operation_settings={
        "screenplay_analysis": SimpleNamespace(short_script=None if case == "disabled" else profile),
    })

    analyzer.analyze(source, lambda _: None, source_language="en", prefer_fast_analysis=case != "normal_analysis")

    assert calls[0]["config"] == {"response_mime_type": "application/json"}


def test_analysis_json_mode_uses_two_attempts_to_correct_invalid_content(monkeypatch, caplog):
    import logging

    bad = _language_payload(EN)
    bad["valence"] = [4]
    analyzer, calls = _fake_analysis_analyzer(monkeypatch, [bad, _language_payload(EN)])
    with caplog.at_level(logging.INFO):
        result = analyzer.analyze(_recovery_source(), lambda _: None, source_language="en")
    assert result.metadata["synopsis"] == EN
    assert [call["attempt"] for call in calls] == [1, 2]
    assert all(call["config"] == {"response_mime_type": "application/json"} for call in calls)
    assert calls[0]["processing_deadline"] == calls[1]["processing_deadline"]
    assert "valence_length" in calls[1]["contents"]
    assert "reason=valence_length" in caplog.text
    assert all(record.levelno == logging.INFO for record in caplog.records)


@pytest.mark.parametrize(
    ("code", "status", "received"),
    [
        (403, "PERMISSION_DENIED", 0),
        (400, "OTHER_STATUS", 0),
        (400, "INVALID_ARGUMENT", 5),
        (400, "INVALID_ARGUMENT", 0),
    ],
)
def test_analysis_json_request_does_not_retry_provider_rejections(
    monkeypatch, code, status, received,
):
    from google.genai.errors import ClientError

    analyzer, calls = _fake_analysis_analyzer(monkeypatch, [])
    error = ClientError(code, {"error": {"status": status, "message": "PRIVATE_SENTINEL"}})

    def collect(**kwargs):
        calls.append(kwargs)
        if received:
            kwargs["on_progress"](received)
        raise error

    monkeypatch.setattr(analyzer, "_collect_stream_text", collect)
    with pytest.raises(ClientError) as caught:
        analyzer.analyze(_recovery_source(), lambda _: None, source_language="en")
    assert caught.value is error
    assert len(calls) == 1


@pytest.mark.parametrize("invalid", ["arc_length", "missing_profile", "language", "turning_points"])
def test_analysis_json_mode_still_rejects_invalid_output(monkeypatch, invalid):
    payload = _language_payload(JA if invalid == "language" else EN)
    if invalid == "arc_length":
        payload["valence"] = [4]
    elif invalid == "missing_profile":
        payload["characters"] = []
    elif invalid == "turning_points":
        payload["turning_points"] = []
    analyzer, calls = _fake_analysis_analyzer(monkeypatch, [payload, payload])
    with pytest.raises(
        ValueError, match="Vertex returned incomplete structured analysis after configured attempts"
    ) as caught:
        analyzer.analyze(_recovery_source(), lambda _: None, source_language="en")
    assert len(calls) == 2
    assert all("response_json_schema" not in call["config"] for call in calls)
    assert caught.value.context["phase"] == "analyzing"
    assert caught.value.context["attempt_count"] == 2
    assert caught.value.context["max_attempts"] == 2
    assert caught.value.context["expected_scene_count"] == 3
    assert caught.value.context["reason"].startswith("analysis_")


def test_analysis_cancelled_during_content_retry_wait_does_not_send_again(monkeypatch):
    bad = _language_payload(EN)
    bad["valence"] = [4]
    analyzer, calls = _fake_analysis_analyzer(monkeypatch, [bad, _language_payload(EN)])
    analyzer.retry_backoff_seconds = 3
    cancelled = False

    def sleep(_seconds):
        nonlocal cancelled
        cancelled = True

    def progress(_received):
        if cancelled:
            raise RuntimeError("synthetic_cancelled")

    monkeypatch.setattr("narravant.services.vertex_analysis.sleep", sleep, raising=False)
    with pytest.raises(RuntimeError, match="synthetic_cancelled"):
        analyzer.analyze(_recovery_source(), progress, source_language="en")
    assert len(calls) == 1


def test_analysis_content_retry_wait_respects_whole_processing_deadline(monkeypatch):
    from narravant.services.vertex_analysis import VertexStreamTimeoutError

    bad = _language_payload(EN)
    bad["valence"] = [4]
    analyzer, calls = _fake_analysis_analyzer(monkeypatch, [bad, _language_payload(EN)])
    analyzer.retry_backoff_seconds = 3
    clock = [10.0]
    waits = []

    def sleep(seconds):
        waits.append(seconds)
        clock[0] += seconds

    monkeypatch.setattr("narravant.services.vertex_analysis.monotonic", lambda: clock[0])
    monkeypatch.setattr("narravant.services.vertex_analysis.sleep", sleep)
    with pytest.raises(VertexStreamTimeoutError):
        analyzer.analyze(_recovery_source(), lambda _: None, source_language="en", processing_deadline=11.0)
    assert waits == [1.0]
    assert len(calls) == 1


def _planning_input():
    source = "SYNTHETIC_PRIVATE_SOURCE"
    context = SourceContext.from_text(source, [
        SourceUnit(unit_id="su_1", source_anchor=SourceAnchor.text(0, 10)),
        SourceUnit(unit_id="su_2", source_anchor=SourceAnchor.text(10, len(source))),
    ])
    events = [
        StoryEvent(event_id="ev_1", summary="Synthetic opening", source_anchor=SourceAnchor.text(0, 5)),
        StoryEvent(event_id="ev_2", summary="Synthetic ending", source_anchor=SourceAnchor.text(10, 15)),
    ]
    character = CharacterKnowledge(character_name="MAYA", evidence_event_ids=["ev_1", "ev_2"])
    payload = {
        "story_plan": {
            "turning_points": [
                {"tp_number": number, "label": label, "availability": "not_applicable", "reason": "Synthetic absence"}
                for number, label in TURNING_POINT_LABELS.items()
            ],
            "important_event_ids": ["ev_1", "ev_2"], "character_motivations": {"MAYA": "Synthetic goal"},
            "central_theme": "Synthetic theme", "intended_outcome": "Synthetic outcome",
            "presentation_order_event_ids": ["ev_1", "ev_2"],
        },
        "character_knowledge": [character.model_dump(mode="json")],
        "scenes": [{
            "scene_number": 1, "heading": "INT. ROOM - DAY #1#", "source_unit_ids": ["su_1", "su_2"],
            "retained_event_ids": ["ev_1", "ev_2"], "omitted_event_ids": [], "omitted_event_reasons": {},
            "purpose": "Synthetic purpose", "characters": ["MAYA"], "causal_notes": "Synthetic cause",
            "dependency_scene_numbers": [],
        }],
    }
    return CausalPlotGraph(events=events, edges=[]), context, [character], payload


def _planning_analyzer(monkeypatch, responses, max_attempts=2):
    analyzer = object.__new__(VertexDocumentAnalyzer)
    analyzer.planning_max_output_tokens = 1024
    analyzer.planning_max_attempts = max_attempts
    analyzer.processing_timeout_seconds = 60
    analyzer.retry_backoff_seconds = 0
    calls = []
    items = iter(responses)

    def collect(**kwargs):
        calls.append(kwargs)
        response = next(items)
        if isinstance(response, Exception):
            raise response
        text = json.dumps(response)
        return SimpleNamespace(text=text, received_characters=len(text))

    monkeypatch.setattr(analyzer, "_collect_stream_text", collect)
    return analyzer, calls


@pytest.mark.parametrize("echo", [None, [], [{"character_name": "invented"}]])
def test_plan_uses_reader_cards_and_resolves_names_without_replanning(monkeypatch, echo):
    dag, context, characters, payload = _planning_input()
    characters.append(CharacterKnowledge(character_name="ミナ", evidence_event_ids=["ev_2"]))
    payload.pop("character_knowledge")
    if echo is not None:
        payload["character_knowledge"] = echo
    payload["scenes"][0]["characters"] = ["ｍａｙａ", " MAYA ", "ﾐﾅ"]
    payload["story_plan"]["character_motivations"] = {"ｍａｙａ": "alias", "MAYA": "original", "unknown": "guess"}
    analyzer, calls = _planning_analyzer(monkeypatch, [payload], max_attempts=1)
    plan = analyzer.plan_scenes(dag, context, characters)
    assert plan.character_knowledge == characters
    assert plan.planned_scenes[0].characters == ["MAYA", "ミナ"]
    assert plan.story_plan.character_motivations == {"MAYA": "original"}
    assert len(calls) == 1
    assert "character_knowledge" not in calls[0]["config"]["response_json_schema"]["properties"]


@pytest.mark.parametrize("missing", [False, True])
def test_unrecognized_cast_uses_only_the_scenes_retained_events(monkeypatch, missing):
    dag, context, characters, payload = _planning_input()
    characters[0].evidence_event_ids = ["ev_1"]
    characters.append(CharacterKnowledge(character_name="ミナ", evidence_event_ids=["ev_2"]))
    scene = payload["scenes"][0]
    scene.update(characters=["unresolved"], retained_event_ids=["ev_2"], omitted_event_ids=["ev_1"],
                 omitted_event_reasons={"ev_1": "Compressed for this edition."})
    if missing:
        del scene["characters"]
    payload["story_plan"]["important_event_ids"] = ["ev_2"]
    analyzer, calls = _planning_analyzer(monkeypatch, [payload])
    plan = analyzer.plan_scenes(dag, context, characters)
    assert plan.planned_scenes[0].characters == ["ミナ"]
    assert len(calls) == 1


@pytest.mark.parametrize("cast", [[], ["Narrator"], ["ナレーター"], ["Ungrounded speaker"]])
def test_narration_only_plan_needs_no_character_cards(monkeypatch, cast):
    dag, context, _, payload = _planning_input()
    payload["scenes"][0]["characters"] = cast
    analyzer, calls = _planning_analyzer(monkeypatch, [payload])
    plan = analyzer.plan_scenes(dag, context, [])
    assert plan.character_knowledge == plan.planned_scenes[0].characters == []
    assert len(calls) == 1


def test_explicit_narrator_does_not_add_event_participants_as_speakers(monkeypatch):
    dag, context, characters, payload = _planning_input()
    payload["scenes"][0]["characters"] = ["ナレーター"]
    analyzer, _ = _planning_analyzer(monkeypatch, [payload])
    assert analyzer.plan_scenes(dag, context, characters).planned_scenes[0].characters == []


def test_ambiguous_character_spelling_replans_instead_of_merging_two_people(monkeypatch):
    from copy import deepcopy

    dag, context, characters, payload = _planning_input()
    characters.append(CharacterKnowledge(character_name="Maya", evidence_event_ids=["ev_1"]))
    bad = deepcopy(payload)
    bad["scenes"][0]["characters"] = ["maya"]
    analyzer, calls = _planning_analyzer(monkeypatch, [bad, payload])
    plan = analyzer.plan_scenes(dag, context, characters)
    assert plan.planned_scenes[0].characters == ["MAYA"]
    assert len(calls) == 2 and "plan_characters" in calls[1]["contents"]


def test_prose_import_completes_after_plan_omits_source_characters(monkeypatch):
    from narravant.services.ingestion import validate_import
    from narravant.services.narrative_adaptation import NarrativeAdaptationService
    from test_import_api import _service_with_adapter
    from test_narrative_adaptation import FakeNarrativeClient, _make_test_config

    _, _, _, payload = _planning_input()
    event_ids = ["ev_0001", "ev_0002"]
    payload["story_plan"].update(important_event_ids=event_ids, presentation_order_event_ids=event_ids)
    payload["scenes"][0].update(source_unit_ids=["su_0001"], retained_event_ids=event_ids, characters=["ｱﾘｽ"])
    payload["character_knowledge"] = []
    planner, calls = _planning_analyzer(monkeypatch, [payload])
    client = FakeNarrativeClient()
    monkeypatch.setattr(client, "plan_scenes", planner.plan_scenes)
    service, _, _, tasks = _service_with_adapter(NarrativeAdaptationService(client, _make_test_config()))
    content = "アリスは庭を歩いた。ウサギがそばを走り抜けた。".encode()
    source = validate_import("story.txt", content, 1048576, pdf_max_pages=100,
                             fdx_max_depth=32, txt_minimum_confidence=0.7)
    task_id = service.start("owner-1", source)
    service.run(task_id, content)
    assert tasks.events_after(task_id, 0)[-1].event_type == "completed"
    assert service.drafts.get(task_id) is not None
    assert [card.character_name for card in client.written_contexts[1].character_knowledge] == ["アリス"]
    assert len(calls) == 1


def test_txt_classification_identifies_the_source_title_in_the_same_request(monkeypatch):
    title = "架空の灯台の手紙"
    source = f"創作ノート\n第一稿\n『{title}』　野村美香\n\n無線が鳴った。"
    analyzer, calls = _planning_analyzer(monkeypatch, [
        {"source_type": "NARRATIVE_PROSE", "source_language": "ja", "source_title": title, "source_author": "野村美香"},
    ])
    analyzer.classification_max_output_tokens = 2048

    classification = analyzer.classify_text_source(source)

    assert classification.source_type == "NARRATIVE_PROSE"
    assert classification.source_language == "ja"
    assert classification.source_title == title
    assert classification.source_author == "野村美香"
    call, = calls
    assert call["operation"] == "classify_text_source"
    assert "Copy the work title" in call["contents"]
    assert "Copy the credited author" in call["contents"]
    assert "return null" in call["contents"]
    assert call["contents"].endswith(source)


@pytest.mark.parametrize(
    ("invalid", "reason"),
    [("schema", "plan_schema"), ("characters", "plan_characters"),
     ("event_reference", "plan_event_reference"), ("order", "plan_presentation_order"),
     ("coverage", "plan_event_coverage"), ("source_coverage", "plan_source_coverage"),
     ("dependency", "plan_dependency"), ("sequence", "plan_scene_sequence"),
     ("turning_point", "plan_event_reference")],
)
def test_plan_validation_retries_only_planning_with_safe_correction(monkeypatch, caplog, invalid, reason):
    import logging
    from copy import deepcopy

    dag, context, characters, valid = _planning_input()
    bad = deepcopy(valid)
    if invalid == "schema":
        bad = {"private": "SYNTHETIC_PRIVATE_RESPONSE"}
    elif invalid == "characters":
        # A named speaker with no source identity or evidence for this scene.
        characters[0].evidence_event_ids = ["ev_2"]
        scene = bad["scenes"][0]
        scene.update(characters=["unresolved"], retained_event_ids=["ev_1"], omitted_event_ids=["ev_2"],
                     omitted_event_reasons={"ev_2": "Outside this edition."})
        bad["story_plan"]["important_event_ids"] = ["ev_1"]
    elif invalid == "event_reference":
        bad["scenes"][0]["retained_event_ids"] = ["SYNTHETIC_PRIVATE_ID"]
    elif invalid == "order":
        bad["story_plan"]["presentation_order_event_ids"].reverse()
    elif invalid == "coverage":
        bad["scenes"][0]["retained_event_ids"] = ["ev_1"]
    elif invalid == "source_coverage":
        bad["scenes"][0]["source_unit_ids"] = ["su_2"]
    elif invalid == "dependency":
        bad["scenes"][0]["dependency_scene_numbers"] = [1]
    elif invalid == "sequence":
        bad["scenes"][0]["scene_number"] = 2
    elif invalid == "turning_point":
        bad["story_plan"]["turning_points"][0].update(
            availability="identified", event_ids=["SYNTHETIC_PRIVATE_ID"], change="Synthetic change", reason=None,
        )
    analyzer, calls = _planning_analyzer(monkeypatch, [bad, valid])
    with caplog.at_level(logging.INFO):
        result = analyzer.plan_scenes(dag, context, characters)
    assert result.story_plan.presentation_order_event_ids == ["ev_1", "ev_2"]
    assert len(calls) == 2
    assert [call["operation"] for call in calls] == ["plan_scenes", "plan_scenes"]
    assert [call["attempt"] for call in calls] == [1, 2]
    assert calls[0]["processing_deadline"] == calls[1]["processing_deadline"]
    assert reason in calls[1]["contents"]
    assert "EXPECTED PRESENTATION ORDER EVENT IDS:" in calls[1]["contents"]
    assert "reason=" + reason in caplog.text
    assert "SYNTHETIC_PRIVATE" not in caplog.text
    assert all(record.exc_info is None for record in caplog.records)


@pytest.mark.parametrize("max_attempts", [1, 2])
def test_plan_validation_exhaustion_reports_fixed_context_and_never_returns_bad_plan(monkeypatch, max_attempts):
    from copy import deepcopy

    from narravant.services.narrative_adaptation import NarrativeAdaptationError

    dag, context, characters, valid = _planning_input()
    bad = deepcopy(valid)
    bad["scenes"][0]["source_unit_ids"] = ["su_2"]
    analyzer, calls = _planning_analyzer(monkeypatch, [bad] * max_attempts, max_attempts)
    with pytest.raises(NarrativeAdaptationError) as caught:
        analyzer.plan_scenes(dag, context, characters)
    assert len(calls) == max_attempts
    assert caught.value.context == {
        "reason": "plan_source_coverage", "phase": "planning", "scene_number": 1,
        "attempt_count": max_attempts, "max_attempts": max_attempts,
    }


def test_plan_validation_does_not_repeat_nontransient_provider_rejection(monkeypatch):
    from google.genai.errors import ClientError

    dag, context, characters, _valid = _planning_input()
    error = ClientError(400, {"error": {"status": "INVALID_ARGUMENT"}})
    analyzer, calls = _planning_analyzer(monkeypatch, [error])
    with pytest.raises(ClientError) as caught:
        analyzer.plan_scenes(dag, context, characters)
    assert caught.value is error
    assert len(calls) == 1


@pytest.mark.parametrize("stop", ["cancel", "deadline"])
def test_plan_retry_stops_before_next_request_on_cancel_or_deadline(monkeypatch, stop):
    from narravant.services.vertex_analysis import VertexStreamTimeoutError

    dag, context, characters, valid = _planning_input()
    analyzer, calls = _planning_analyzer(monkeypatch, [{}, valid])
    analyzer.retry_backoff_seconds = 3
    clock = [10.0]
    cancelled = False

    def sleep(seconds):
        nonlocal cancelled
        clock[0] += seconds
        cancelled = stop == "cancel"

    def progress(_received):
        if cancelled:
            raise RuntimeError("synthetic_cancel")

    monkeypatch.setattr("narravant.services.vertex_analysis.monotonic", lambda: clock[0])
    monkeypatch.setattr("narravant.services.vertex_analysis.sleep", sleep)
    with pytest.raises(RuntimeError if stop == "cancel" else VertexStreamTimeoutError):
        analyzer.plan_scenes(dag, context, characters, deadline=11.0 if stop == "deadline" else 70.0,
                             on_progress=progress)
    assert len(calls) == 1


def test_policy_prompt_selects_important_events_for_this_edition_and_preserves_notes(monkeypatch):
    from narravant.domain.import_duration import GenerationPolicy
    from narravant.services.import_duration import make_duration_limit, make_duration_profile

    dag, source, characters, output = _planning_input()
    output["story_plan"]["important_event_ids"] = ["ev_1"]
    scene = output["scenes"][0]
    scene["retained_event_ids"] = ["ev_1"]
    scene["omitted_event_ids"] = ["ev_2"]
    scene["omitted_event_reasons"] = {"ev_2": "Condensed repetition"}
    output["generation_notes"] = ["Retained the ending in narration."]
    analyzer, calls = _planning_analyzer(monkeypatch, [output])
    profile = make_duration_profile(scene_pause_ms=0, speaker_change_pause_ms=0, narrator_sentence_pause_ms=0)
    policy = GenerationPolicy("shorten", make_duration_limit(10, profile), "Keep the ending but omit its dialogue.")
    result = analyzer.plan_scenes(dag, source, characters, generation_policy=policy)
    prompt = calls[0]["contents"]
    assert '"estimated_playback_ceiling_seconds": 600' in prompt
    assert '"content_requests": "Keep the ending but omit its dialogue."' in prompt
    assert "Never add events or explanation to fill unused time" in prompt
    assert "Every important event must be retained" not in prompt
    assert "scene_japanese_character_ceiling_hint" not in prompt
    assert result.generation_notes == ["Retained the ending in narration."]


def test_fountain_reader_prompt_treats_fragments_as_data(monkeypatch):
    analyzer, calls = _planning_analyzer(monkeypatch, [{"no_story_content": True, "events": []}])
    analyzer.reader_max_output_tokens = 1024
    text = "Dialogue continuing from the previous page."
    analyzer.read_text_window(text, SourceAnchor.text(12, 12 + len(text)), source_format="fountain")
    prompt = calls[0]["contents"]
    assert "This window is a Fountain script" in prompt
    assert "Do not infer missing" in prompt
    assert prompt.endswith(text)


def test_scene_prompts_carry_the_policy_and_only_actual_numeric_hints(monkeypatch):
    from dataclasses import replace

    from narravant.domain.import_duration import GenerationPolicy, SceneDurationBudget, SceneDurationFeedback
    from narravant.services.import_duration import make_duration_limit, make_duration_profile
    from narravant.services.narrative_adaptation import PlannedScene, SceneContext

    body = {"fountain_body": "@MAYA\nI found the key."}
    analyzer, calls = _planning_analyzer(monkeypatch, [body, body, {"issues": []}, body])
    analyzer.scene_writing_max_output_tokens = 2048
    analyzer.verification_max_attempts = 1
    analyzer.verification_max_output_tokens = 1024
    profile = make_duration_profile(scene_pause_ms=3000, speaker_change_pause_ms=1000, narrator_sentence_pause_ms=1000)
    policy = GenerationPolicy("shorten", make_duration_limit(10, profile), "Keep the final exchange.")
    budget = SceneDurationBudget(1, 60, 3000, 57000, None, 152)
    scene = PlannedScene(
        scene_number=1,
        heading="INT. ROOM #1#",
        source_unit_ids=["su_1"],
        retained_event_ids=["ev_1"],
        omitted_event_ids=["ev_2"],
        omitted_event_reasons={"ev_2": "Repetition"},
        purpose="Arrival",
        characters=["MAYA"],
        causal_notes="She finds the key.",
    )
    context = SceneContext(1, ("su_1",), (), (), generation_policy=policy, duration_budget=budget)
    analyzer.write_scene(scene, context)
    analyzer.write_scene(scene, replace(context, duration_budget=replace(budget, en_words_hint=None)))
    analyzer.verify_scene(scene, "Scene.", scene_context=context, generation_policy=policy)
    analyzer.revise_scene(
        scene,
        context,
        "Scene.",
        [],
        generation_policy=policy,
        duration_feedback=SceneDurationFeedback(1, 60, 75, 600, 622, "shorten"),
    )
    prompts = [call["contents"] for call in calls]
    for prompt in prompts:
        assert '"content_requests": "Keep the final exchange."' in prompt
        assert "Never add events or explanation to fill unused time" in prompt
    assert '"scene_english_word_ceiling_hint": 152' in prompts[0]
    assert "scene_english_word_ceiling_hint" not in prompts[1]
    assert "scene_japanese_character_ceiling_hint" not in prompts[0]
    assert "An omission or merger approved in that plan is allowed." in prompts[2]
    assert '"direction": "shorten"' in prompts[3]


@pytest.mark.parametrize("value", [{}, {"source_language": "xx"}])
def test_gemini_text_classification_requires_a_valid_language(monkeypatch, value):
    analyzer, _ = _planning_analyzer(monkeypatch, [{"source_type": "SCREENPLAY", **value}])
    analyzer.classification_max_output_tokens = 2048
    with pytest.raises(ValueError, match="source_language"):
        analyzer.classify_text_source("INT. ROOM - DAY\n\n@A\nHello.")


def test_pdf_window_language_is_read_from_model_response(monkeypatch):
    from narravant.services.narrative_adaptation import PdfPageWindow

    analyzer, calls = _planning_analyzer(monkeypatch, [
        {"kind": "screenplay_evidence", "start_page": 1, "end_page": 1, "source_language": "en"},
    ])
    analyzer.classification_max_output_tokens = 2048
    window = PdfPageWindow(start_page=1, end_page=1, pdf_bytes=b"synthetic")
    assert analyzer.classify_pdf_window(window).source_language == "en"
    assert "source_language" in calls[0]["config"]["response_json_schema"]["required"]
