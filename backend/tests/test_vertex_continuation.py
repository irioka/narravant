"""Continuation decisions are contract tests around the bounded state machine."""

from __future__ import annotations

import pytest

from narravant.services.vertex_analysis import CollectedStream, VertexDocumentAnalyzer


def _analyzer(results: list[CollectedStream]) -> VertexDocumentAnalyzer:
    analyzer = object.__new__(VertexDocumentAnalyzer)
    analyzer.import_continuation_max_attempts = 3
    analyzer.import_max_fountain_characters = 100_000
    analyzer.processing_timeout_seconds = 60
    analyzer._collect_stream_text = lambda **_: results.pop(0)  # type: ignore[method-assign]
    return analyzer


@pytest.mark.parametrize("max_attempts", [1, 2, 3])
def test_continuation_max_attempts_includes_initial_conversion(max_attempts) -> None:
    analyzer = _analyzer([])
    analyzer.import_continuation_max_attempts = max_attempts
    requests = []

    def collect(**kwargs):
        requests.append(kwargs)
        return CollectedStream(
            "Title: Story\n\nINT. ROOM - DAY #1#\n\nA synthetic scene.",
            70,
            ("MAX_TOKENS",),
        )

    analyzer._collect_stream_text = collect
    with pytest.raises(ValueError, match="exhausted continuation attempts"):
        analyzer._convert_with_continuation(
            initial_contents="initial",
            continuation_contents=lambda _, _lang: "next",
            on_progress=lambda _: None,
            operation="test",
            processing_deadline=None,
            require_type_header=False,
        )

    assert [request["attempt"] for request in requests] == list(range(1, max_attempts + 1))


def test_continuation_accepts_only_one_final_marker_after_max_tokens() -> None:
    analyzer = _analyzer(
        [
            CollectedStream(
                "# TYPE: SCREENPLAY\nTitle: Story\n\nINT. ROOM - DAY #1#\n\nOne.",
                50,
                ("MAX_TOKENS",),
            ),
            CollectedStream(
                "\n\nEXT. STREET - NIGHT #2#\n\nTwo.\n=== NARRAVANT FOUNTAIN COMPLETE ===",
                60,
                ("STOP",),
            ),
        ]
    )
    anchors: list[str] = []

    result = analyzer._convert_with_continuation(
        initial_contents="initial",
        continuation_contents=lambda anchor, _lang: anchors.append(anchor) or "next",
        on_progress=lambda _: None,
        operation="test",
        processing_deadline=None,
        require_type_header=False,
    )

    assert "#1#" in result.fountain and "#2#" in result.fountain
    assert "# TYPE:" not in result.fountain
    assert "#1#" in anchors[0]


def test_one_shot_conversion_canonically_renumbers_source_revision_gaps() -> None:
    analyzer = _analyzer(
        [
            CollectedStream(
                "Title: Story\n\nINT. ROOM - DAY #7#\n\nOne.\n\n"
                "EXT. STREET - NIGHT #12#\n\nTwo.\n=== NARRAVANT FOUNTAIN COMPLETE ===",
                100,
                ("STOP",),
            )
        ]
    )

    result = analyzer._convert_with_continuation(
        initial_contents="initial",
        continuation_contents=lambda _, _lang: "next",
        on_progress=lambda _: None,
        operation="test",
        processing_deadline=None,
        require_type_header=False,
    )

    assert "#1#" in result.fountain and "#2#" in result.fountain
    assert "#7#" not in result.fountain and "#12#" not in result.fountain


def test_continuation_rejects_a_repeated_scene_number_across_the_merge_boundary() -> None:
    analyzer = _analyzer(
        [
            CollectedStream(
                "Title: Story\n\nINT. ROOM - DAY #1#\n\nOne.",
                50,
                ("MAX_TOKENS",),
            ),
            CollectedStream(
                "\n\nEXT. STREET - NIGHT #1#\n\nTwo.\n=== NARRAVANT FOUNTAIN COMPLETE ===",
                60,
                ("STOP",),
            ),
        ]
    )

    with pytest.raises(ValueError, match="duplicate or non-contiguous"):
        analyzer._convert_with_continuation(
            initial_contents="initial",
            continuation_contents=lambda _, _lang: "next",
            on_progress=lambda _: None,
            operation="test",
            processing_deadline=None,
            require_type_header=False,
        )


@pytest.mark.parametrize(
    "stream",
    [
        CollectedStream(
            "Title: Story\n\nINT. ROOM - DAY #1#\n\nOne.",
            50,
            ("SAFETY",),
        ),
        CollectedStream(
            "Title: Story\n\nINT. ROOM - DAY #1#\n\nOne.\n=== NARRAVANT FOUNTAIN COMPLETE ===",
            50,
            ("MAX_TOKENS",),
        ),
    ],
)
def test_continuation_fails_closed_for_terminal_or_invalid_streams(
    stream: CollectedStream,
) -> None:
    analyzer = _analyzer([stream])
    with pytest.raises(ValueError):
        analyzer._convert_with_continuation(
            initial_contents="initial",
            continuation_contents=lambda _, _lang: "next",
            on_progress=lambda _: None,
            operation="test",
            processing_deadline=None,
            require_type_header=False,
        )


@pytest.mark.parametrize(
    "wrapper",
    [
        pytest.param("{}", id="plain"),
        pytest.param("```fountain\n{}\n```", id="code-fence"),
        pytest.param("{}\n以上で完了です。", id="trailing-comment"),
    ],
)
def test_continuation_accepts_completed_fountain_without_optional_type_header(wrapper: str) -> None:
    completed = "Title: Story\n\nINT. ROOM - DAY #1#\n\nOne.\n=== NARRAVANT FOUNTAIN COMPLETE ==="
    text = wrapper.format(completed)
    analyzer = _analyzer([CollectedStream(text, len(text), ("STOP",))])
    result = analyzer._convert_with_continuation(
        initial_contents="initial",
        continuation_contents=lambda _, _lang: "next",
        on_progress=lambda _: None,
        operation="test",
        processing_deadline=None,
        require_type_header=False,
    )
    assert "#1#" in result.fountain
    assert "```" not in result.fountain
    assert "=== NARRAVANT FOUNTAIN COMPLETE ===" not in result.fountain
    assert "以上で完了です" not in result.fountain


def test_continuation_rejects_marker_when_scenes_follow_it() -> None:
    analyzer = _analyzer(
        [
            CollectedStream(
                "Title: Story\n\nINT. ROOM - DAY #1#\n\nOne.\n"
                "=== NARRAVANT FOUNTAIN COMPLETE ===\n\n"
                "EXT. PARK - NIGHT #2#\nTwo.",
                80,
                ("STOP",),
            )
        ]
    )
    with pytest.raises(ValueError, match="must be the final isolated line"):
        analyzer._convert_with_continuation(
            initial_contents="initial",
            continuation_contents=lambda _, _lang: "next",
            on_progress=lambda _: None,
            operation="test",
            processing_deadline=None,
            require_type_header=False,
        )


def test_is_transient_vertex_error_classification() -> None:
    from google.genai.errors import APIError

    from narravant.services.vertex_analysis import (
        VertexStreamTimeoutError,
        is_transient_vertex_error,
    )

    assert is_transient_vertex_error(VertexStreamTimeoutError("chunk", 60.0)) is True
    assert is_transient_vertex_error(APIError(429, {})) is True
    assert is_transient_vertex_error(APIError(408, {})) is True
    assert is_transient_vertex_error(APIError(503, {})) is True
    assert is_transient_vertex_error(APIError(500, {})) is True
    assert is_transient_vertex_error(APIError(400, {})) is False
    assert is_transient_vertex_error(APIError(404, {})) is False
    assert is_transient_vertex_error(ConnectionResetError("reset")) is True
    assert is_transient_vertex_error(BrokenPipeError("pipe")) is True
    assert is_transient_vertex_error(ValueError("invalid")) is False


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("failure_phase", "code", "status", "message", "expected_status", "expected_reason"),
    [
        (
            "connection", 400, "INVALID_ARGUMENT", "response_json_schema is too complex",
            "INVALID_ARGUMENT", "response_schema",
        ),
        (
            "chunk",
            400,
            "INVALID_ARGUMENT",
            "The input token count exceeds the maximum allowed",
            "INVALID_ARGUMENT",
            "input_token_limit",
        ),
        (
            "connection",
            400,
            "INVALID_ARGUMENT",
            "max_output_tokens exceeds the allowed range",
            "INVALID_ARGUMENT",
            "output_token_limit",
        ),
        ("connection", 403, "PERMISSION_DENIED", "Permission denied", "PERMISSION_DENIED", "unspecified"),
        ("chunk", 503, "UNAVAILABLE", "Service unavailable", "UNAVAILABLE", "unspecified"),
        ("chunk", 400, "SYNTHETIC_PRIVATE_STATUS", "Unrecognized failure", "UNKNOWN", "unspecified"),
    ],
)
async def test_terminal_provider_failure_logs_safe_metadata_without_retry_or_payload(
    caplog,
    failure_phase,
    code,
    status,
    message,
    expected_status,
    expected_reason,
):
    import logging
    from types import SimpleNamespace

    from google.genai.errors import ClientError

    marker = "SYNTHETIC_PRIVATE_PAYLOAD"
    error = ClientError(code, {"error": {"status": status, "message": f"{message}: {marker}"}})
    analyzer = object.__new__(VertexDocumentAnalyzer)
    analyzer.generation_max_attempts = 1
    analyzer.model = "synthetic-model"
    analyzer.thinking_level = "LOW"
    analyzer.connection_timeout_seconds = 300
    analyzer.chunk_timeout_seconds = 60
    analyzer._request_config = lambda *_args, **_kwargs: {"max_output_tokens": 65536}
    requests = []
    closed = []

    async def generate(**kwargs):
        requests.append(kwargs)
        if failure_phase == "connection":
            raise error

        async def chunks():
            yield SimpleNamespace(text=marker)
            raise error

        return chunks()

    async def close():
        closed.append(True)

    analyzer._create_client = lambda: SimpleNamespace(
        aio=SimpleNamespace(models=SimpleNamespace(generate_content_stream=generate), aclose=close),
    )
    with caplog.at_level(logging.DEBUG, logger="narravant.services.vertex_analysis"):
        with pytest.raises(ClientError) as caught:
            await analyzer._collect_stream_text_async(
                contents=marker,
                config=None,
                on_progress=lambda _: None,
                operation="screenplay_analysis",
                attempt=1,
                processing_deadline=1_000_000_000,
                allow_non_stop=False,
            )

    assert caught.value is error
    assert len(requests) == 1 and closed == [True]
    failures = [record for record in caplog.records if "Vertex generation failed" in record.message]
    assert len(failures) == 1
    assert failures[0].levelno == logging.ERROR
    assert "operation=screenplay_analysis" in failures[0].message
    assert f"error_code={code}" in failures[0].message
    assert f"error_status={expected_status}" in failures[0].message
    assert f"reason={expected_reason}" in failures[0].message
    assert f"received_characters={len(marker) if failure_phase == 'chunk' else 0}" in failures[0].message
    assert all(record.exc_info is None for record in caplog.records)
    assert marker not in caplog.text and "SYNTHETIC_PRIVATE_STATUS" not in caplog.text


@pytest.mark.asyncio
async def test_collect_stream_text_retries_transient_with_proportional_backoff(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import asyncio

    from google.genai.errors import APIError

    from narravant.services.vertex_analysis import VertexDocumentAnalyzer

    analyzer = object.__new__(VertexDocumentAnalyzer)
    analyzer.generation_max_attempts = 6
    analyzer.retry_backoff_seconds = 3
    analyzer.model = "gemini-3.8-flash"
    analyzer.thinking_level = "LOW"
    analyzer.connection_timeout_seconds = 300
    analyzer.chunk_timeout_seconds = 60
    analyzer._request_config = lambda config, **_: {"max_output_tokens": 1000}  # type: ignore[assignment]
    analyzer._safe_response_summary = lambda _: "summary"  # type: ignore[assignment]

    sleep_calls: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        sleep_calls.append(seconds)

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)

    attempts_count = 0

    class DummyChunk:
        text = "Hello world"

    class FailingClient:
        class aio:
            @staticmethod
            async def aclose():
                pass

            class models:
                @staticmethod
                async def generate_content_stream(*args, **kwargs):
                    nonlocal attempts_count
                    attempts_count += 1
                    if attempts_count < 3:
                        raise APIError(429, {})

                    async def gen():
                        yield DummyChunk()

                    return gen()

    analyzer._create_client = lambda: FailingClient()  # type: ignore[assignment]
    analyzer._finish_reasons = lambda _: ("STOP",)  # type: ignore[assignment]
    analyzer._token_counts = lambda _: (10, 5, 0, 15)  # type: ignore[assignment]

    result = await analyzer._collect_stream_text_async(
        contents="test",
        on_progress=lambda _: None,
        config=None,
        operation="test_op",
        attempt=1,
        processing_deadline=1000000000.0,
        allow_non_stop=False,
    )

    assert result.text == "Hello world"
    assert attempts_count == 3  # 1 initial + 2 retries
    # generation_attempt 1: 1 * 3 = 3.0, generation_attempt 2: 2 * 3 = 6.0
    assert sleep_calls == [3.0, 6.0]


@pytest.mark.asyncio
@pytest.mark.parametrize(("operation", "attempts"), [("performance_review", 1), ("verify_scene", 2)])
async def test_max_tokens_only_retries_at_scene_level_for_performance_review(
    monkeypatch: pytest.MonkeyPatch,
    operation: str,
    attempts: int,
) -> None:
    from time import monotonic
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    analyzer = object.__new__(VertexDocumentAnalyzer)
    analyzer.generation_max_attempts = 2
    analyzer.retry_backoff_seconds = 0
    analyzer.model = "gemini-3.8-flash"
    analyzer.thinking_level = "LOW"
    analyzer.processing_timeout_seconds = 60

    async def stream():
        yield SimpleNamespace(text='{"edits":')

    generate = AsyncMock(side_effect=lambda **_: stream())
    client = SimpleNamespace(
        aio=SimpleNamespace(
            models=SimpleNamespace(generate_content_stream=generate),
            aclose=AsyncMock(),
        )
    )
    monkeypatch.setattr(analyzer, "_create_client", lambda: client)
    monkeypatch.setattr(analyzer, "_request_config", lambda *_args, **_kwargs: {"max_output_tokens": 65536})
    monkeypatch.setattr(analyzer, "_finish_reasons", lambda _: ("MAX_TOKENS",))
    with pytest.raises(ValueError, match="finish_reason=MAX_TOKENS"):
        await analyzer._collect_stream_text_async(
            contents="Synthetic performance review",
            on_progress=lambda _: None,
            config=None,
            operation=operation,
            attempt=1,
            processing_deadline=monotonic() + 10,
            allow_non_stop=False,
        )
    assert generate.await_count == attempts


@pytest.mark.asyncio
async def test_collect_stream_text_retries_recitation_with_injected_directive(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import asyncio

    from narravant.services.vertex_analysis import VertexDocumentAnalyzer

    analyzer = object.__new__(VertexDocumentAnalyzer)
    analyzer.generation_max_attempts = 3
    analyzer.retry_backoff_seconds = 1
    analyzer.model = "gemini-3.8-flash"
    analyzer.thinking_level = "LOW"
    analyzer.connection_timeout_seconds = 300
    analyzer.chunk_timeout_seconds = 60
    analyzer._request_config = lambda config, **_: {"max_output_tokens": 1000}  # type: ignore[assignment]
    analyzer._safe_response_summary = lambda _: "summary"  # type: ignore[assignment]

    async def fake_sleep(_: float) -> None:
        pass

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)

    passed_contents: list[str] = []
    attempts_count = 0

    class DummyChunk:
        def __init__(self, text: str) -> None:
            self.text = text

    class RecitationThenSuccessClient:
        class aio:
            @staticmethod
            async def aclose():
                pass

            class models:
                @staticmethod
                async def generate_content_stream(*args, **kwargs):
                    nonlocal attempts_count
                    attempts_count += 1
                    passed_contents.append(kwargs.get("contents", ""))

                    async def gen():
                        if attempts_count == 1:
                            yield DummyChunk("Verbatim quotation interrupted...")
                        else:
                            yield DummyChunk("Adapted audio drama dialogue.")

                    return gen()

    analyzer._create_client = lambda: RecitationThenSuccessClient()  # type: ignore[assignment]
    analyzer._finish_reasons = (  # type: ignore[assignment]
        lambda _: ("RECITATION",) if attempts_count == 1 else ("STOP",)
    )
    analyzer._token_counts = lambda _: (10, 5, 0, 15)  # type: ignore[assignment]

    result = await analyzer._collect_stream_text_async(
        contents="Initial book scene prompt",
        on_progress=lambda _: None,
        config=None,
        operation="write_scene",
        attempt=1,
        processing_deadline=1000000000.0,
        allow_non_stop=False,
    )

    assert result.text == "Adapted audio drama dialogue."
    assert attempts_count == 2
    assert "Initial book scene prompt" in passed_contents[0]
    assert "ANTI-RECITATION" not in passed_contents[0]
    assert "ANTI-RECITATION" in passed_contents[1]
    assert "paraphrase" in passed_contents[1].lower()


@pytest.mark.parametrize("language", ["ja", "en", "und"])
def test_screenplay_language_comes_from_gemini_in_normalization(language):
    body = f"# SOURCE_LANGUAGE: {language}\nTitle: T\n\nINT. ROOM - DAY #1#\n\n@M\nOK."
    result = CollectedStream(body + "\n=== NARRAVANT FOUNTAIN COMPLETE ===", 100, ("STOP",))
    analyzer = _analyzer([result])
    calls = []
    analyzer._collect_stream_text = lambda **kwargs: calls.append(kwargs) or result
    draft = analyzer.normalize_screenplay_text("Title: T\n\nINT. ROOM\n\n@M\nOK.")
    assert draft.source_language == language
    assert "SOURCE_LANGUAGE" not in draft.fountain
    assert len(calls) == 1
    assert "# SOURCE_LANGUAGE" in calls[0]["contents"]


@pytest.mark.parametrize(
    "prefix", ["", "# SOURCE_LANGUAGE: invalid\n", "# SOURCE_LANGUAGE: ja\n# SOURCE_LANGUAGE: en\n"]
)
def test_screenplay_missing_or_invalid_language_does_not_guess(prefix):
    result = CollectedStream(
        prefix + "INT. ROOM #1#\n\n@M\nThe group and her friends were with them.\n=== NARRAVANT FOUNTAIN COMPLETE ===",
        100, ("STOP",),
    )
    with pytest.raises(ValueError, match="source language"):
        _analyzer([result]).normalize_screenplay_text("INT. ROOM\n\n@M\nYes.")


def test_normalization_continuation_keeps_gemini_language():
    responses = iter([
        CollectedStream("# SOURCE_LANGUAGE: en\nTitle: T\n\nINT. ROOM - DAY #1#\n\n@A\nYes.", 60, ("MAX_TOKENS",)),
        CollectedStream("\n\nEXT. PARK #2#\n\n@B\nNo.\n=== NARRAVANT FOUNTAIN COMPLETE ===", 66, ("STOP",)),
    ])
    analyzer = _analyzer([])
    calls = []
    analyzer._collect_stream_text = lambda **kwargs: calls.append(kwargs["contents"]) or next(responses)
    result = analyzer.normalize_screenplay_text("Title: T\n\nINT. ROOM\n\n@A\nYes.\n\nEXT. PARK\n\n@B\nNo.")
    assert result.source_language == "en"
    assert "SOURCE LANGUAGE: English" in calls[1]
    assert "Do not repeat the language header" in calls[1]
    assert "# SOURCE_LANGUAGE" not in result.fountain
