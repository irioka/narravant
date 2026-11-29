"""Duration ceilings and estimates using synthetic scripts."""

from types import SimpleNamespace

import pytest


@pytest.fixture
def profile():
    from narravant.services.import_duration import make_duration_profile

    return make_duration_profile(scene_pause_ms=3000, speaker_change_pause_ms=1000, narrator_sentence_pause_ms=1000)


@pytest.mark.parametrize(
    "raw", ["", "1.0", "1.5", "+5", "1_0", " 12 ", "012", "1e1", "１２", "0", "1441", "true", None]
)
def test_minutes_are_not_coerced(raw):
    from narravant.services.import_duration import parse_duration_minutes

    with pytest.raises(ValueError):
        parse_duration_minutes(raw)


@pytest.mark.parametrize(("raw", "expected"), [("1", 1), ("150", 150), ("1440", 1440)])
def test_minutes_accept_canonical_input(raw, expected):
    from narravant.services.import_duration import parse_duration_minutes

    assert parse_duration_minutes(raw) == expected


def test_limit_and_budget_totals(profile):
    from narravant.domain.import_duration import SceneBudgetInput
    from narravant.services.import_duration import allocate_scene_budgets, make_duration_limit

    assert make_duration_limit(150, profile).max_seconds == 9000
    inputs = [SceneBudgetInput(3, 1), SceneBudgetInput(1, 1), SceneBudgetInput(2, 1)]
    assert [(b.scene_number, b.max_seconds) for b in allocate_scene_budgets(inputs, 61)] == [
        (1, 21),
        (2, 20),
        (3, 20),
    ]
    assert [b.max_seconds for b in allocate_scene_budgets(inputs, 1)] == [1, 0, 0]
    for invalid in [[], [inputs[0], inputs[0]], [SceneBudgetInput(1, -1)]]:
        with pytest.raises(ValueError):
            allocate_scene_budgets(invalid, 61)


@pytest.mark.parametrize(
    ("minutes", "size", "expected"),
    [(150, 600, [None] * 3), (10, 2000, [1149, 1131, 1131]), (10, 1149, [None, 1131, 1131])],
)
def test_scene_hints_are_ceiling_only(profile, minutes, size, expected):
    from narravant.domain.import_duration import SceneSourceSize
    from narravant.services.import_duration import build_scene_duration_budgets, make_duration_limit

    plans = [SimpleNamespace(scene_number=n, heading=f".場所{n}", retained_event_ids=["e", "e"]) for n in range(1, 4)]
    budgets = build_scene_duration_budgets(
        plans,
        make_duration_limit(minutes, profile),
        "ja",
        source_sizes=[SceneSourceSize(n, size, None) for n in range(1, 4)],
    )
    assert [b.ja_characters_hint for b in budgets] == expected
    assert all(b.en_words_hint is None for b in budgets)


@pytest.mark.parametrize(
    ("word", "counts"),
    [
        ("〇〇さん", (4, 0)),
        ("二〇二四年", (5, 0)),
        ("ｶﾞ", (1, 0)),
        ("café", (0, 1)),
        ("ＡＢＣ", (0, 1)),
        ("①½²Ⅲ", (0, 4)),
        ("١", None),
    ],
)
def test_source_units(word, counts):
    from narravant.services.import_duration import count_source_units

    assert count_source_units(word) == counts


@pytest.mark.parametrize(("body", "ja", "en"), [("あ" * 350, 350, 0), ("word " * 160, 0, 160)])
def test_reading_coefficients_without_voice(body, ja, en, profile, monkeypatch):
    from narravant.services import playback
    from narravant.services.import_duration import estimate_duration
    from narravant.services.tts import FakeTtsClient

    def unexpected(*_args, **_kwargs):
        pytest.fail("Duration estimation should not resolve voices or start synthesis")

    monkeypatch.setattr(playback, "build_playback_plan", unexpected)
    monkeypatch.setattr(FakeTtsClient, "synthesize_segment_stream", unexpected)
    estimate = estimate_duration(f"Title: Ignored\n\n.INT. #1#\n\nNARRATOR\n{body}", profile)
    assert (estimate.ja_characters, estimate.en_words) == (ja, en)
    assert estimate.total_ms == 60_000


def test_duration_uses_readings_and_only_audible_content(profile):
    from narravant.services.import_duration import estimate_duration

    estimate = estimate_duration(
        "Title: Ignored\n\n.INT. #1#\n\nNARRATOR\n(quietly)\n{{AI|A I}} <short pause> {{API|エーピーアイ}}\n"
        "\n[[these words are notes]]\n",
        profile,
    )
    assert (estimate.ja_characters, estimate.en_words) == (6, 2)
    assert estimate.inline_pause_ms == 300
    assert estimate.total_ms == 2079


def test_duration_counts_scene_and_narrator_pauses(profile):
    from narravant.services.import_duration import estimate_duration

    fountain = ".庭 #1#\n\nNARRATOR\n朝。昼。\n\n.道 #2#\n\nNARRATOR\n夜。"
    estimate = estimate_duration(fountain, profile)
    assert estimate.fixed_pause_ms == 10_000
    assert estimate.scene_ms == ((1, 4515), (2, 6343))


def test_sixteen_scenes_can_exceed_a_minute_on_fixed_silence_alone(profile):
    from narravant.services.import_duration import estimate_duration

    fountain = "\n\n".join(f".場所 #{n}#\n\nナレーター\n朝。" for n in range(1, 17))
    estimate = estimate_duration(fountain, profile)
    assert estimate.fixed_pause_ms == 93_000
    assert estimate.total_ms > 60_000


@pytest.mark.parametrize("body", ["١", "！", "a <short pause> <long pause> b", "{{bad|@@@}}"])
def test_invalid_or_unsupported_speech_is_unavailable(profile, body):
    from narravant.services.import_duration import estimate_duration

    estimate = estimate_duration(f".INT. #1#\n\nNARRATOR\n{body}", profile)
    assert estimate.total_ms is None
    assert estimate.unavailable_reason


def test_overlapping_reaction_is_unavailable(profile):
    from narravant.services.import_duration import estimate_duration

    estimate = estimate_duration(".INT. #1#\n\n@A\n[[listener:B]]\nThis road |yes| leads home.", profile)
    assert estimate.total_ms is None
    assert estimate.unavailable_reason == "overlapping_reaction"


def test_report_validates_status_numbers_and_closed_reason_sets(profile):
    from itertools import combinations

    from pydantic import ValidationError

    from narravant.api.schemas import DraftGenerationReport
    from narravant.domain.import_duration import DurationEstimate, GenerationOptions, GenerationPolicy
    from narravant.services.import_duration import make_duration_limit
    from narravant.services.ingestion import build_generation_report

    options = GenerationOptions(GenerationPolicy("shorten", make_duration_limit(1, profile), ""))
    estimate = DurationEstimate(60_001, ((1, 60_001),), 350, 0, 0, 1000, None)
    report = build_generation_report(options, estimate, ("already_within_limit", "known_pause_floor"), ("Note",))
    assert report.estimated_seconds == 61
    assert report.reason_codes == ["time_limit_not_met"]
    payload = report.model_dump()
    optional = ("revision_budget_unavailable", "no_safe_improvement", "known_pause_floor")
    for n in range(4):
        for selected in combinations(optional, n):
            DraftGenerationReport.model_validate(
                {
                    **payload,
                    "reason_codes": ["time_limit_not_met", *selected],
                }
            )
    for reasons in ([], ["already_within_limit"]):
        DraftGenerationReport.model_validate(
            {
                **payload,
                "status": "within_limit",
                "estimated_seconds": 60,
                "reason_codes": reasons,
            }
        )
    DraftGenerationReport.model_validate(
        {
            **payload,
            "status": "unavailable",
            "estimated_seconds": None,
            "reason_codes": ["estimate_unavailable"],
        }
    )
    for invalid in [
        {"reason_codes": ["no_safe_improvement"]},
        {"reason_codes": ["time_limit_not_met", "time_limit_not_met"]},
        {"reason_codes": ["time_limit_not_met", "made_up"]},
        {"reason_codes": ["time_limit_not_met", "estimate_unavailable"]},
        {"status": "within_limit", "estimated_seconds": 61, "reason_codes": []},
        {"status": "unavailable", "estimated_seconds": 0, "reason_codes": ["estimate_unavailable"]},
        {
            "status": "within_limit",
            "operation": "import",
            "estimated_seconds": 60,
            "reason_codes": ["already_within_limit"],
        },
    ]:
        with pytest.raises(ValidationError):
            DraftGenerationReport.model_validate({**payload, **invalid})


@pytest.mark.parametrize("size", [1, 200])
def test_shortening_title_matches_ecmascript_trim_including_bom(size):
    from narravant.services.ingestion import validate_shortening_title

    assert validate_shortening_title("\ufeff\u00a0" + "😀" * size + "\u3000\ufeff") == "😀" * size
    assert validate_shortening_title("a\ufeffb") == "a\ufeffb"
    assert validate_shortening_title("\u180e") == "\u180e"
