"""公式タグの全経路と、抽象的な演技意図を優先する生成契約を検査する。"""

import re
from pathlib import Path

import pytest

from narravant.core.fountain import FountainParser
from narravant.core.speech_notation import parse_speech_notation, spoken_turns
from narravant.services.performance_review import InlineCue, TurnPerformance, apply_performance_review
from narravant.services.playback import build_playback_plan
from narravant.services.speech_segments import build_speech_segments
from narravant.services.tts import build_tts_request

# Google公式GenerateContent TTSガイドの2026-10-26時点の全表記。同義表記も保持する。
DOCUMENTED_TAGS = (
    "argh",
    "breath",
    "heavy breath",
    "exhales",
    "cackle",
    "cheer",
    "chuckle",
    "chuckles",
    "cough",
    "cry",
    "gasp",
    "giggle",
    "groan",
    "growl",
    "grunt",
    "grr",
    "hiss",
    "laugh",
    "laughter",
    "moan",
    "pant",
    "pff",
    "phew",
    "scream",
    "shout",
    "shriek",
    "sigh",
    "sighs",
    "sneeze",
    "snicker",
    "snort",
    "sob",
    "throat-clearing",
    "tsk",
    "whimper",
    "whispers",
    "whispering",
    "yawn",
    "short pause",
    "long pause",
)


def test_all_supported_tags_survive_review_parser_segmentation_and_tts_payload():
    source = "INT. ROOM - DAY #1#\n\n" + "\n\n".join(["@MINA\nHello."] * len(DOCUMENTED_TAGS))
    edits = [
        TurnPerformance(
            scene_number=1,
            utterance_index=index,
            split_offsets=[],
            styles=["心から安堵して"],
            insertions=[InlineCue(offset=0, tag=tag)],
        )
        for index, tag in enumerate(DOCUMENTED_TAGS)
    ]
    rendered = apply_performance_review(source, edits)
    utterances = FountainParser.parse(rendered).all_utterances()
    plan = build_playback_plan(
        {
            "source_fountain": rendered,
            "voice_assignments": [
                {"speaker": "MINA", "voice_id": "voice_synthetic_mina"},
                {"speaker": "Narrator", "voice_id": "voice_synthetic_narrator"},
            ],
        },
        start_utterance_index=1,
    )
    assert len(utterances) == len(plan.utterances) == len(DOCUMENTED_TAGS)
    for tag, utterance, planned in zip(DOCUMENTED_TAGS, utterances, plan.utterances, strict=True):
        notation = parse_speech_notation(utterance.text)
        assert spoken_turns("MINA", notation) == (("MINA", "Hello."),), tag
        assert notation.tokens[0].kind == ("pause" if tag in {"short pause", "long pause"} else "vocal"), tag
        segments = build_speech_segments(planned)
        assert len(segments) == 1, tag
        part = build_tts_request(segments[0], "gemini-3.8-flash-tts", "en-US")["contents"][0]["parts"][0]
        assert part == {"text": f"<{tag}>Hello.", "speechMetadata": {"style": "心から安堵して"}}, tag


@pytest.mark.parametrize("tag", ["applause", "music", "footsteps", "unknown"])
def test_non_vocal_and_undocumented_tags_are_not_auto_generated(tag):
    with pytest.raises(ValueError):
        InlineCue(offset=0, tag=tag)


def test_frontend_and_backend_share_the_documented_tag_set():
    path = Path(__file__).resolve().parents[2] / "frontend/src/features/analysis/fountain-scenes.ts"
    if not path.exists():
        pytest.skip("frontendのない配布物")
    match = re.search(r"const SPEECH_TAGS = /<\(\?:(.*?)\)>/g", path.read_text())
    assert match is not None
    assert set(match.group(1).split("|")) == set(DOCUMENTED_TAGS)


def test_fountain_generation_and_review_share_performance_policy(monkeypatch):
    from narravant.services.performance_guidance import TAG_SELECTION_RULES, build_performance_guidance
    from narravant.services.performance_review import PerformanceContext
    from narravant.services.vertex_analysis import FOUNTAIN_PERFORMANCE_GUIDE, CollectedStream, VertexDocumentAnalyzer

    policy = build_performance_guidance()
    classified = [tag for tags, _ in TAG_SELECTION_RULES for tag in tags]
    assert sorted(classified) == sorted(DOCUMENTED_TAGS)
    assert "ABSTRACT INTENT FIRST" in policy
    assert "CONCRETE DELIVERY EXCEPTIONS" in policy
    assert "SOURCE EVIDENCE BEFORE INSERTION" in policy
    assert "NEVER require a tag count or variety quota" in policy
    assert all(f"<{tag}>" in policy for tag in DOCUMENTED_TAGS)
    assert policy in FOUNTAIN_PERFORMANCE_GUIDE
    for rule in (
        "Parentheticals are optional",
        "Never output an utterance made only of tags",
        "Do not add the same direction to every turn",
        "Do not duplicate an existing parenthetical or narrator cue",
        "Do not add pause tags at every punctuation mark",
        "[[listener:話者名]]",
        "Gemini custom voice overlap playback is unsupported in this release",
        "For newly adapted prose, narrate simultaneous speech with @Narrator or @ナレーター",
        "or use sequential individual turns when natural",
        "Do not invent a combined character cue to simulate multiple voices",
        "Preserve who said what and the meaning of their shared words",
        "Preserve any existing listener note or pipe reaction",
    ):
        assert rule in FOUNTAIN_PERFORMANCE_GUIDE
    assert "Return only the requested structured edits" not in FOUNTAIN_PERFORMANCE_GUIDE
    assert "Frozen-text review must preserve" not in FOUNTAIN_PERFORMANCE_GUIDE
    client = VertexDocumentAnalyzer.__new__(VertexDocumentAnalyzer)
    client.performance_review_max_output_tokens = 4096
    captured = []

    def collect(**kwargs):
        captured.append(kwargs)
        return CollectedStream('{"edits":[]}', 12, ("STOP",))

    monkeypatch.setattr(client, "_collect_stream_text", collect)
    client.review_scene_performance(
        1,
        FountainParser.parse("INT. ROOM - DAY #1#\n\n@MINA\nHello.").all_utterances(),
        PerformanceContext("A synthetic scene", {1: "reassurance"}),
        related_turns=[],
        source_cards=[],
        deadline=12345,
        preserve_existing_directions=False,
        source_language="en",
    )
    assert "Write new performance directions in English" in captured[0]["contents"]
    assert policy in captured[0]["contents"]
    schema = captured[0]["config"]["response_json_schema"]
    assert set(schema["$defs"]["InlineCue"]["properties"]["tag"]["enum"]) == set(DOCUMENTED_TAGS)


def test_renderer_does_not_duplicate_existing_cue():
    edit = TurnPerformance(
        scene_number=1, utterance_index=0, split_offsets=[], styles=["心から安堵して"], insertions=[]
    )
    result = apply_performance_review("INT. ROOM - DAY #1#\n\n@MINA\nHello.\n", [edit])
    assert result.count("@MINA") == 1


def test_composed_delivery_keeps_local_priority_without_voice_maintenance_commands():
    from narravant.services.voice_prompt_guidance import compose_delivery

    style = compose_delivery("落ち着いて", "相手を安心させるように")
    assert "落ち着いて" in style
    assert style.endswith("相手を安心させるように")
    assert "overrides default pace" in style
    assert "vocal identity" not in style
