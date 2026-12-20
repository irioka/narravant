"""Safe import validation, ephemeral draft creation, and explicit Save publishing."""

from __future__ import annotations

import json
import logging
import re
import unicodedata
import uuid
from collections.abc import Callable, Sequence
from copy import deepcopy
from dataclasses import asdict, dataclass, field, replace
from hashlib import sha256
from io import BytesIO, StringIO
from pathlib import Path
from time import monotonic
from typing import Protocol

from charset_normalizer import from_bytes
from defusedxml import ElementTree
from defusedxml.common import DefusedXmlException
from pypdf import PdfReader
from pypdf.errors import LimitReachedError, PdfReadError

from narravant.api.schemas import (
    AnalysisSchema,
    DraftGenerationReport,
    EmotionArcSchema,
    ImportDraftResponse,
    ImportDraftSaveRequest,
    NarratorSchema,
    NativeDocumentSchemaV2,
    NativeExchangeEnvelopeV2,
    SceneSchema,
    VoiceAssignmentSchema,
)
from narravant.core.content_language import (
    ContentLanguageMismatch,
    NormalizedScreenplay,
    SourceLanguage,
    validate_text_language,
)
from narravant.core.emotion_arc_resolution import scene_mapping_payload
from narravant.core.fountain import FountainParser, ParsedScript, normalize_speaker_name
from narravant.core.generated_fountain import (
    GeneratedFountainCueError,
    validate_generated_fountain_cues,
)
from narravant.core.speech_notation import SpeechNotationError
from narravant.core.valence_vector import ValenceVectorizer, default_valence_vectorizer
from narravant.db.database import DocumentRepository, OptimisticLockError
from narravant.domain.import_duration import (
    MAX_GENERATION_INSTRUCTIONS_CHARACTERS,
    MAX_SHORTENING_TITLE_CHARACTERS,
    SHORTENING_FILENAME,
    DurationEstimate,
    GenerationDefaults,
    GenerationOperation,
    GenerationOptions,
    GenerationPolicy,
    GenerationReason,
)
from narravant.domain.tasks import TERMINAL_TASK_STATUSES, TaskStateError, TaskStatus
from narravant.services.gemini_access import gemini_task_error
from narravant.services.import_duration import estimate_duration, make_duration_limit
from narravant.services.narrative_adaptation import (
    AdaptationResult,
    NarrativeAdaptationError,
    NarrativeAdaptationTimeout,
    SourceCharacterCard,
    SourceKind,
    TextSourceClassification,
)
from narravant.services.performance_review import PerformanceReviewService, remove_mismatched_generated_directions
from narravant.services.tasks import TaskManager, import_cancellation_message
from narravant.services.vertex_analysis import (
    TURNING_POINT_LABELS,
    CanonicalAnalysis,
    VertexAnalysisValidationError,
    VertexStreamTimeoutError,
    is_transient_vertex_error,
    safe_vertex_error_metadata,
)

logger = logging.getLogger(__name__)
ProgressReporter = Callable[[int], None]

SUPPORTED_EXTENSIONS = frozenset({".fountain", ".txt", ".pdf", ".fdx", ".json"})
SOURCE_MEDIA_TYPES = {
    ".fountain": "text/x-fountain",
    ".txt": "text/plain",
    ".pdf": "application/pdf",
    ".fdx": "application/vnd.finaldraft",
    ".json": "application/json",
}
PDF_SIGNATURE = b"%PDF-"
VERTEX_RATE_LIMIT_MESSAGE = (
    "生成AIのレート／クォータ制限により、文書のImportまたは分析に失敗しました。しばらく経ってから再度実行してください。"
)
VERTEX_TEMPORARY_SERVICE_MESSAGE = (
    "生成AIの一時的なサービス障害により、文書のImportまたは分析に失敗しました。しばらく経ってから再度実行してください。"
)
VERTEX_TIMEOUT_MESSAGE = (
    "生成AIからの応答がタイムアウトしたため、文書のImportまたは分析に失敗しました。"
    "しばらく経ってから再度実行してください。"
)


class ImportValidationError(ValueError):
    """A stable validation failure that never carries source content."""

    def __init__(self, code: str, message: str, *, status_code: int = 422) -> None:
        super().__init__(message)
        self.code = code
        self.status_code = status_code


class ImportDraftExpiredError(KeyError):
    """The process-local draft has elapsed and must be imported again."""


@dataclass(frozen=True)
class ValidatedImport:
    filename: str
    extension: str
    media_type: str
    text: str | None


def validate_import(
    filename: str,
    content: bytes,
    max_size_bytes: int,
    *,
    pdf_max_pages: int,
    fdx_max_depth: int,
    txt_minimum_confidence: float,
) -> ValidatedImport:
    """Validate bytes without storing source text, analysis, or document metadata."""
    safe_filename = Path(filename).name
    extension = Path(safe_filename).suffix.lower()
    if extension not in SUPPORTED_EXTENSIONS:
        raise ImportValidationError(
            "UNSUPPORTED_MEDIA_TYPE",
            "対応していないファイル形式です。.fountain、.txt、.pdf、.fdx、.jsonを選択してください。",
        )
    if not content:
        raise ImportValidationError("EMPTY_FILE", "空のファイルはImportできません。")
    if len(content) > max_size_bytes:
        raise ImportValidationError("FILE_TOO_LARGE", "ファイルサイズが上限を超えています。", status_code=413)
    if extension == ".pdf":
        _preflight_pdf(content, pdf_max_pages)
        text = None
    elif extension == ".fdx":
        text = _extract_fdx_fountain(content, max_depth=fdx_max_depth)
    elif extension == ".fountain":
        try:
            text = content.decode("utf-8", errors="strict")
        except UnicodeDecodeError as exc:
            raise ImportValidationError("INVALID_ENCODING", "FountainはUTF-8で保存してください。") from exc
    elif extension == ".txt":
        text = _decode_txt(content, txt_minimum_confidence)
    else:
        try:
            text = content.decode("utf-8", errors="strict")
        except UnicodeDecodeError as exc:
            raise ImportValidationError("INVALID_NATIVE_DOCUMENT", "Native JSONはUTF-8で保存してください。") from exc
    if text is not None and not text.strip():
        raise ImportValidationError("EMPTY_FILE", "空のファイルはImportできません。")
    return ValidatedImport(safe_filename, extension, SOURCE_MEDIA_TYPES[extension], text)


# ECMAScript trim whitespace remaining after rejecting Cc, Zl and Zp.
_SHORTENING_TITLE_WHITESPACE = (
    " \u00a0\u1680\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009\u200a\u202f\u205f\u3000\ufeff"
)
_GENERATION_TASK_TYPES = {"import": "document_import", "shorten": "document_shortening"}


def validate_shortening_title(raw: str) -> str:
    if any(unicodedata.category(character) in {"Cc", "Zl", "Zp"} for character in raw):
        raise ImportValidationError("VALIDATION_ERROR", "短縮する脚本のタイトルは1行で入力してください。")
    title = raw.strip(_SHORTENING_TITLE_WHITESPACE)
    if not 1 <= len(title) <= MAX_SHORTENING_TITLE_CHARACTERS:
        raise ImportValidationError("VALIDATION_ERROR", "短縮する脚本のタイトルは1〜200字で入力してください。")
    return title


def _prose_text_title(text: str) -> str | None:
    """Read a labelled title or a short heading above a blank line or author credit."""
    whitespace = "\ufeff \t\r\n\u3000"
    with StringIO(text, newline=None) as lines:
        heading = next((line.strip(whitespace) for line in lines if line.strip(whitespace)), "")
        following_line = lines.readline().strip()
        explicit = re.fullmatch(r"(?:(?:title|題名|作品名)\s*[:：]\s*|#\s+)(.+)", heading, re.IGNORECASE)
        if not heading or not ((explicit and following_line) or any(line.strip() for line in lines)):
            return None

    if explicit:
        candidate = explicit[1]
    elif (
        len(heading) > 80
        or heading.startswith(("「", "『", "“", '"', ">"))
        or heading.endswith(("。", "！", "？", ".", "!", "?"))
    ):
        return None
    else:
        # Some prose exports put a labelled author or a Latin pen name on the line after the title.
        if following_line and not re.fullmatch(
            r"(?i:(?:author|by|著者|作者)\s*[:：]\s*\S.*)|[A-Z][a-z]+(?:[A-Z][a-z]+)+",
            following_line,
        ):
            return None
        candidate = heading

    try:
        return validate_shortening_title(candidate)
    except ImportValidationError:
        return None


def _validated_title_page_value(text: str, candidate: str | None) -> str | None:
    if candidate is None:
        return None
    try:
        value = validate_shortening_title(candidate)
    except ImportValidationError:
        return None
    if value in text or " ".join(value.split()) in " ".join(text.split()):
        return value
    return None


def validate_generation_instructions(instructions: str, *, operation: GenerationOperation, extension: str = "") -> str:
    if len(instructions) > MAX_GENERATION_INSTRUCTIONS_CHARACTERS or any(
        unicodedata.category(char) == "Cc" and char not in "\r\n\t" for char in instructions
    ):
        label = "短縮版" if operation == "shorten" else "取り込み"
        raise ImportValidationError("VALIDATION_ERROR", f"{label}の指示に使えない文字があるか、4000字を超えています。")
    if operation == "import":
        # Full ECMAScript whitespace that can remain after validating control characters.
        if not instructions.strip(_SHORTENING_TITLE_WHITESPACE + "\t\r\n\u2028\u2029"):
            return ""
        if extension == ".json":
            raise ImportValidationError("VALIDATION_ERROR", "Native JSONの取り込みでは指示を指定できません。")
    return instructions


def validate_shortening_import(imported: ValidatedImport, max_source_characters: int) -> ValidatedImport:
    if imported.extension != ".fountain":
        raise ImportValidationError("UNSUPPORTED_MEDIA_TYPE", "短縮版の生成にはFountainの脚本が必要です。")
    text = _required_text(imported)
    if len(text) > max_source_characters:
        raise ImportValidationError("FILE_TOO_LARGE", "短縮する脚本の文字数が上限を超えています。", status_code=413)
    try:
        parsed = FountainParser.parse(text)
        valid = parsed.scene_count() >= 1 and parsed.utterance_count() >= 1
    except SpeechNotationError:
        valid = False
    if not valid:
        raise ImportValidationError("INVALID_SCRIPT_STRUCTURE", "脚本の場面または発話の構造が不正です。")
    return replace(imported, filename=SHORTENING_FILENAME)


def build_generation_report(
    options: GenerationOptions,
    estimate: DurationEstimate,
    reason_codes: Sequence[GenerationReason] = (),
    notes: Sequence[str] = (),
) -> DraftGenerationReport:
    policy = options.policy
    limit = policy.limit.max_seconds
    reasons: list[GenerationReason] = []
    estimated = None if estimate.total_ms is None else (estimate.total_ms + 999) // 1000
    if estimated is None:
        status = "unavailable"
        reasons.append("estimate_unavailable")
    elif estimated > limit:
        status = "above_limit"
        reasons.append("time_limit_not_met")
        for reason in ("revision_budget_unavailable", "no_safe_improvement"):
            if reason in reason_codes:
                reasons.append(reason)
        if estimate.fixed_pause_ms > limit * 1000:
            reasons.append("known_pause_floor")
    else:
        status = "within_limit"
        if policy.operation == "shorten" and not policy.instructions and "already_within_limit" in reason_codes:
            reasons.append("already_within_limit")

    assumptions = asdict(policy.limit.profile)
    profile_id = assumptions.pop("profile_id")
    return DraftGenerationReport(
        operation=policy.operation,
        limit_seconds=limit,
        estimated_seconds=estimated,
        status=status,
        profile_id=profile_id,
        assumptions=assumptions,
        reason_codes=reasons,
        notes=list(notes),
    )


def _shortened_title(title: str, source_language: SourceLanguage) -> str:
    suffix = " (Shortened)" if source_language == "en" else "（短縮版）"
    return title[: MAX_SHORTENING_TITLE_CHARACTERS - len(suffix)] + suffix


def _decode_txt(content: bytes, minimum_confidence: float) -> str:
    if b"\x00" in content:
        raise ImportValidationError("INVALID_ENCODING", "テキストにNULバイトを含めることはできません。")
    match = from_bytes(content).best()
    if match is None or not match.encoding or 1.0 - float(match.chaos) < minimum_confidence:
        raise ImportValidationError("INVALID_ENCODING", "テキストの文字コードを安全に判定できませんでした。")
    try:
        return content.decode(match.encoding, errors="strict")
    except (LookupError, UnicodeDecodeError) as exc:
        raise ImportValidationError("INVALID_ENCODING", "検出した文字コードでテキストを読み取れませんでした。") from exc


def _preflight_pdf(content: bytes, max_pages: int) -> None:
    if not content.startswith(PDF_SIGNATURE):
        raise ImportValidationError("MALFORMED_PDF", "PDFファイルとして読み取れませんでした。")
    try:
        reader = PdfReader(BytesIO(content), strict=True)
        if reader.is_encrypted:
            raise ImportValidationError("MALFORMED_PDF", "暗号化PDFはImportできません。")
        if len(reader.pages) > max_pages:
            raise ImportValidationError("MALFORMED_PDF", "PDFのページ数が上限を超えています。")
    except ImportValidationError:
        raise
    except (LimitReachedError, PdfReadError, OSError, ValueError, KeyError) as exc:
        raise ImportValidationError("MALFORMED_PDF", "PDFファイルとして読み取れませんでした。") from exc


def _extract_fdx_fountain(content: bytes, *, max_depth: int) -> str:
    try:
        root = ElementTree.fromstring(content)
    except (DefusedXmlException, ElementTree.ParseError) as exc:
        raise ImportValidationError("MALFORMED_FDX", "FDXファイルを読み取れませんでした。") from exc
    if _local_name(root.tag) != "FinalDraft" or _xml_depth(root) > max_depth:
        raise ImportValidationError("MALFORMED_FDX", "FDXファイルを読み取れませんでした。")
    paragraphs: list[str] = []
    for paragraph in root.iter():
        if _local_name(paragraph.tag) != "Paragraph":
            continue
        text = "".join(paragraph.itertext()).strip()
        if not text:
            continue
        paragraph_type = (paragraph.attrib.get("Type") or "").casefold()
        if paragraph_type == "character":
            text = f"@{text.lstrip('@').strip()}"
        elif paragraph_type == "parenthetical" and not text.startswith("("):
            text = f"({text})"
        paragraphs.append(text)
    if not paragraphs:
        raise ImportValidationError("EMPTY_FILE", "FDXファイルに本文がありません。")
    return "\n\n".join(paragraphs)


def _xml_depth(element: object) -> int:
    maximum = 0
    pending = [(element, 1)]
    while pending:
        current, depth = pending.pop()
        maximum = max(maximum, depth)
        pending.extend((child, depth + 1) for child in current)  # type: ignore[union-attr]
    return maximum


def _local_name(tag: str) -> str:
    return tag.rsplit("}", maxsplit=1)[-1]


class DocumentAnalyzer(Protocol):
    def classify_text_source(
        self, text: str, *, on_progress: ProgressReporter, deadline: float,
    ) -> TextSourceClassification: ...

    def normalize_screenplay_text(
        self,
        source_text: str,
        on_progress: ProgressReporter,
        *,
        deadline: float | None = None,
        source_language: SourceLanguage | None = None,
    ) -> NormalizedScreenplay: ...

    def normalize_screenplay_pdf(
        self,
        source_pdf: bytes,
        on_progress: ProgressReporter,
        *,
        deadline: float | None = None,
        source_language: SourceLanguage = "und",
    ) -> str: ...

    def analyze(
        self,
        source_fountain: str,
        on_progress: ProgressReporter,
        *,
        processing_deadline: float | None = None,
        source_filename: str | None = None,
        expected_characters: list[str] | None = None,
        source_language: SourceLanguage = "und",
        source_character_cards: Sequence[SourceCharacterCard] = (),
        prefer_fast_analysis: bool = False,
    ) -> CanonicalAnalysis: ...

    def extract_screenplay_character_cards_text(
        self,
        source_text: str,
        speakers: Sequence[str],
        on_progress: ProgressReporter,
        *,
        deadline: float,
        source_language: SourceLanguage,
        ensure_not_cancelled: Callable[[], None] | None = None,
    ) -> tuple[SourceCharacterCard, ...]: ...

    def extract_screenplay_character_cards_pdf(
        self,
        source_pdf: bytes,
        speakers: Sequence[str],
        on_progress: ProgressReporter,
        *,
        deadline: float,
        source_language: SourceLanguage,
        ensure_not_cancelled: Callable[[], None] | None = None,
    ) -> tuple[SourceCharacterCard, ...]: ...


class NarrativeAdapter(Protocol):
    def classify_text(
        self,
        source_text: str,
        *,
        on_progress: ProgressReporter | None = None,
        deadline: float | None = None,
    ) -> TextSourceClassification: ...

    def classify_pdf(
        self,
        source_pdf: bytes,
        *,
        on_progress: ProgressReporter | None = None,
        deadline: float | None = None,
    ) -> TextSourceClassification: ...

    def adapt_text(
        self,
        source_text: str,
        *,
        on_progress: Callable[[str, int], None] | None = None,
        ensure_not_cancelled: Callable[[], None] | None = None,
        deadline: float | None = None,
        source_language: SourceLanguage = "und",
        generation_policy: GenerationPolicy | None = None,
    ) -> AdaptationResult: ...

    def adapt_pdf(
        self,
        source_pdf: bytes,
        *,
        on_progress: Callable[[str, int], None] | None = None,
        ensure_not_cancelled: Callable[[], None] | None = None,
        deadline: float | None = None,
        source_language: SourceLanguage = "und",
        generation_policy: GenerationPolicy | None = None,
    ) -> AdaptationResult: ...

    def adapt_script(
        self,
        source_fountain: str,
        *,
        generation_policy: GenerationPolicy,
        on_progress: Callable[[str, int], None] | None = None,
        ensure_not_cancelled: Callable[[], None] | None = None,
        deadline: float | None = None,
        source_language: SourceLanguage = "und",
    ) -> AdaptationResult: ...

    def adjust_duration_after_verification(
        self,
        adaptation: AdaptationResult,
        analysis_context: dict[str, object],
        *,
        ensure_not_cancelled: Callable[[], None] | None = None,
        deadline: float | None = None,
    ) -> AdaptationResult: ...

    def verify_after_analysis(
        self,
        adaptation: AdaptationResult,
        analysis_context: dict[str, object],
        *,
        on_progress: Callable[[str, int], None] | None = None,
        ensure_not_cancelled: Callable[[], None] | None = None,
        deadline: float | None = None,
        allow_revision: bool = True,
    ) -> AdaptationResult: ...


@dataclass(frozen=True)
class ImportDraft:
    task_id: str
    owner_user_id: str
    document_id: str
    expected_version: int | None
    structured: dict[str, object]
    expires_at: float
    generation_report: DraftGenerationReport | None = field(default=None, repr=False)


class ImportDraftStore:
    """The only pre-Save storage for import bodies and analysis results."""

    def __init__(self, ttl_seconds: int) -> None:
        self.ttl_seconds = ttl_seconds
        self._drafts: dict[str, ImportDraft] = {}
        self._expired_task_ids: set[str] = set()

    def put(self, draft: ImportDraft) -> None:
        self._drafts[draft.task_id] = draft

    def get(self, task_id: str) -> ImportDraft | None:
        draft = self._drafts.get(task_id)
        if draft is not None and monotonic() >= draft.expires_at:
            self.discard(task_id)
            self._expired_task_ids.add(task_id)
            return None
        return draft

    def was_expired(self, task_id: str) -> bool:
        return task_id in self._expired_task_ids

    def discard(self, task_id: str) -> None:
        self._drafts.pop(task_id, None)


class ImportService:
    """Build drafts in memory and publish the selected revision on explicit Save."""

    def __init__(
        self,
        repository: DocumentRepository,
        tasks: TaskManager,
        drafts: ImportDraftStore,
        analyzer: DocumentAnalyzer | None,
        adapter: NarrativeAdapter | None,
        *,
        generation_defaults: GenerationDefaults,
        shortening_max_source_characters: int,
        processing_timeout_seconds: int,
        max_size_bytes: int,
        pdf_max_pages: int,
        fdx_max_depth: int,
        txt_minimum_confidence: float,
        emotion_arc_max_points: int,
        valence_vectorizer: ValenceVectorizer = default_valence_vectorizer,
        performance_reviewer: PerformanceReviewService | None = None,
        initialize_pronunciation_dictionary: bool = True,
    ) -> None:
        self.repository = repository
        self.tasks = tasks
        self.drafts = drafts
        self.analyzer = analyzer
        self.adapter = adapter
        self.valence_vectorizer = valence_vectorizer
        self.performance_reviewer = performance_reviewer
        self.initialize_pronunciation_dictionary = initialize_pronunciation_dictionary
        self.generation_defaults = generation_defaults
        self.shortening_max_source_characters = shortening_max_source_characters
        self.processing_timeout_seconds = processing_timeout_seconds
        self.max_size_bytes = max_size_bytes
        self.pdf_max_pages = pdf_max_pages
        self.fdx_max_depth = fdx_max_depth
        self.txt_minimum_confidence = txt_minimum_confidence
        self.emotion_arc_max_points = emotion_arc_max_points

    def start(self, owner_user_id: str, imported: ValidatedImport, *, operation: GenerationOperation = "import") -> str:
        document_id = str(uuid.uuid4())
        return self.tasks.create(
            owner_user_id,
            _GENERATION_TASK_TYPES[operation],
            document_id,
            {
                "filename": SHORTENING_FILENAME if operation == "shorten" else imported.filename,
                "document_id": document_id,
            },
        )

    def run(self, task_id: str, content: bytes, *, options: GenerationOptions | None = None) -> None:
        task = self.tasks.repository.get(task_id)
        if task is None:
            raise KeyError(task_id)
        payload = json.loads(task["payload_json"])
        document_id = str(payload["document_id"])
        adaptation_result: AdaptationResult | None = None
        duration_reasons: tuple[GenerationReason, ...] = ()
        generation_report = None
        deadline = None
        try:
            self._ensure_not_cancelled(task_id)
            try:
                self.tasks.start(task_id)
            except TaskStateError:
                # queuedの読取りとrunningへのCASの間にcancelが入る場合も中止する。
                self._ensure_not_cancelled(task_id)
                raise
            if options is None and task["task_type"] == _GENERATION_TASK_TYPES["import"]:
                defaults = self.generation_defaults
                options = GenerationOptions(
                    GenerationPolicy(
                        "import", make_duration_limit(defaults.default_max_duration_minutes, defaults.profile), ""
                    )
                )
            if options is None or _GENERATION_TASK_TYPES.get(options.policy.operation) != task["task_type"]:
                raise ImportValidationError("VALIDATION_ERROR", "生成の操作種別が一致しません。")
            policy = options.policy
            shortening = policy.operation == "shorten"
            imported = validate_import(
                str(payload["filename"]),
                content,
                self.max_size_bytes,
                pdf_max_pages=self.pdf_max_pages,
                fdx_max_depth=self.fdx_max_depth,
                txt_minimum_confidence=self.txt_minimum_confidence,
            )
            if shortening:
                imported = validate_shortening_import(imported, self.shortening_max_source_characters)
                source_title = validate_shortening_title(options.source_title or "")
            instructions = validate_generation_instructions(
                policy.instructions, operation=policy.operation, extension=imported.extension
            )
            if instructions != policy.instructions:
                policy = replace(policy, instructions=instructions)
            if imported.extension == ".json":
                self.tasks.publish(
                    task_id,
                    "progress",
                    {
                        "phase": "structuring",
                        "percentage": 10,
                        "message": "Native JSONを検証しています。",
                    },
                )
                structured = native_exchange_to_v1(
                    _required_text(imported),
                    document_id,
                    task["owner_user_id"],
                    imported,
                    max_points=self.emotion_arc_max_points,
                )
            else:
                if self.analyzer is None:
                    raise RuntimeError("Generation requires an analyzer")
                if self.adapter is None and imported.extension in {".txt", ".pdf"}:
                    raise RuntimeError("Text and PDF classification require an adaptation service")
                deadline = monotonic() + self.processing_timeout_seconds
                source_language: SourceLanguage = "und"
                title = None
                author = None
                original = imported.text
                known_source_speakers: list[str] = []
                if original is not None:
                    if imported.extension in {".fountain", ".fdx"}:
                        parsed_original = FountainParser.parse(original)
                        title_page = parsed_original.metadata.raw_key_values
                        title = _validated_title_page_value(original, title_page.get("title"))
                        author = _validated_title_page_value(
                            original, title_page.get("author") or title_page.get("authors"),
                        )
                        known_source_speakers = parsed_original.dialogue_character_names()
                    else:
                        try:
                            parsed_original = FountainParser.parse(original)
                            if parsed_original.scene_count() > 0:
                                known_source_speakers = parsed_original.dialogue_character_names()
                        except SpeechNotationError:
                            pass

                if shortening:
                    source_fountain = _required_text(imported)
                    parsed_source = parsed_original
                    if options.source_language is not None:
                        source_language = options.source_language
                    else:
                        # Legacy documents and Native JSON have no previous model decision to reuse.
                        classification = self.analyzer.classify_text_source(
                            source_fountain,
                            on_progress=self._stream_reporter(task_id, "classifying", 10),
                            deadline=deadline,
                        )
                        self._ensure_not_cancelled(task_id)
                        source_language = classification.source_language
                else:
                    if imported.extension in {".fountain", ".fdx"}:
                        self.tasks.publish(
                            task_id,
                            "progress",
                            {"phase": "writing", "percentage": 20, "message": "脚本を正規化しています。"},
                        )
                        normalized = self.analyzer.normalize_screenplay_text(
                            _required_text(imported),
                            self._stream_reporter(task_id, "writing", 20),
                            deadline=deadline,
                        )
                        output = normalized.fountain
                        source_language = normalized.source_language
                    elif imported.extension == ".txt":
                        output, title, author, source_language = self._route_text_import(
                            task_id, imported, deadline, generation_policy=policy,
                        )
                    else:
                        output, source_language = self._route_pdf_import(
                            task_id, content, deadline, generation_policy=policy,
                        )
                    if isinstance(output, AdaptationResult):
                        adaptation_result = output
                        source_fountain = output.fountain
                    else:
                        source_fountain = output
                    parsed_source = _validate_import_fountain(source_fountain, known_source_speakers, source_language)

                if shortening:
                    title = _shortened_title(source_title, source_language)
                if adaptation_result is None:
                    estimate = estimate_duration(source_fountain, policy.limit.profile)
                    over_limit = estimate.total_ms is not None and estimate.total_ms > policy.limit.max_seconds * 1000
                    needs_reconstruction = over_limit or bool(policy.instructions)
                    if needs_reconstruction:
                        if self.adapter is None:
                            raise RuntimeError("Reconstruction requires an adaptation service")
                        known_source_speakers = parsed_source.dialogue_character_names()
                        self._ensure_not_cancelled(task_id)
                        adaptation_result = self.adapter.adapt_script(
                            source_fountain,
                            generation_policy=policy,
                            on_progress=self._adaptation_reporter(task_id),
                            ensure_not_cancelled=lambda: self._ensure_not_cancelled(task_id),
                            deadline=deadline,
                            source_language=source_language,
                        )
                        source_fountain = adaptation_result.fountain
                        parsed_source = _validate_import_fountain(
                            source_fountain,
                            known_source_speakers,
                            source_language,
                        )
                    elif shortening and estimate.total_ms is not None:
                        duration_reasons = ("already_within_limit",)

                self.tasks.publish(
                    task_id,
                    "progress",
                    {"phase": "analyzing", "percentage": 65, "message": "構造と感情アークを分析しています。"},
                )
                self._ensure_not_cancelled(task_id)
                if adaptation_result is not None:
                    source_cards = adaptation_result.source_character_cards
                elif shortening:
                    source_cards = ()
                elif imported.extension == ".pdf":
                    source_cards = self.analyzer.extract_screenplay_character_cards_pdf(
                        content,
                        parsed_source.dialogue_character_names(),
                        self._stream_reporter(task_id, "analyzing", 65),
                        deadline=deadline,
                        source_language=source_language,
                        ensure_not_cancelled=lambda: self._ensure_not_cancelled(task_id),
                    )
                else:
                    source_cards = self.analyzer.extract_screenplay_character_cards_text(
                        _required_text(imported),
                        parsed_source.dialogue_character_names(),
                        self._stream_reporter(task_id, "analyzing", 65),
                        deadline=deadline,
                        source_language=source_language,
                        ensure_not_cancelled=lambda: self._ensure_not_cancelled(task_id),
                    )

                def analyze(
                    fountain: str, cards: Sequence[SourceCharacterCard], progress: int, *,
                    prefer_fast_analysis: bool = False,
                ) -> CanonicalAnalysis:
                    self._ensure_not_cancelled(task_id)
                    if monotonic() >= deadline:
                        raise VertexStreamTimeoutError("processing", self.processing_timeout_seconds)
                    result = self.analyzer.analyze(
                        fountain,
                        self._stream_reporter(task_id, "analyzing", progress),
                        processing_deadline=deadline,
                        source_filename=None if shortening else imported.filename,
                        source_language=source_language,
                        source_character_cards=cards,
                        prefer_fast_analysis=prefer_fast_analysis,
                    )
                    if title is not None:
                        return replace(result, metadata={**result.metadata, "title": title})
                    return result

                analysis = analyze(source_fountain, source_cards, 65, prefer_fast_analysis=True)
                if adaptation_result is not None:
                    self._ensure_not_cancelled(task_id)
                    initial_fountain = source_fountain
                    adaptation_result = self.adapter.verify_after_analysis(
                        adaptation_result,
                        _canonical_analysis_context(analysis),
                        ensure_not_cancelled=lambda: self._ensure_not_cancelled(task_id),
                        deadline=deadline,
                    )
                    source_fountain = adaptation_result.fountain
                    if source_fountain != initial_fountain:
                        parsed_source = _validate_import_fountain(
                            source_fountain,
                            known_source_speakers,
                            source_language,
                        )
                        if adaptation_result.generation_policy is not None:
                            source_cards = adaptation_result.source_character_cards
                        analysis = analyze(source_fountain, source_cards, 80)
                        final_verification = self.adapter.verify_after_analysis(
                            adaptation_result,
                            _canonical_analysis_context(analysis),
                            ensure_not_cancelled=lambda: self._ensure_not_cancelled(task_id),
                            deadline=deadline,
                            allow_revision=False,
                        )
                        if final_verification.fountain != source_fountain:
                            raise NarrativeAdaptationError("ADAPTATION_VERIFICATION_FAILED")
                        adaptation_result = final_verification
                    if adaptation_result.generation_policy is not None:
                        adaptation_result, analysis, parsed_source = _adjust_verified_generation_duration(
                            self.adapter,
                            adaptation_result,
                            analysis,
                            parsed_source,
                            validate_candidate=lambda text: _validate_import_fountain(
                                text,
                                known_source_speakers,
                                source_language,
                            ),
                            analyze_candidate=lambda candidate: analyze(
                                candidate.fountain,
                                candidate.source_character_cards,
                                85,
                            ),
                            ensure_not_cancelled=lambda: self._ensure_not_cancelled(task_id),
                            deadline=deadline,
                        )
                        source_fountain = adaptation_result.fountain
                        source_cards = adaptation_result.source_character_cards
                        duration_reasons = adaptation_result.duration_reason_codes
                source_fountain = remove_mismatched_generated_directions(source_fountain, original, source_language)
                if self.performance_reviewer is not None:
                    source_fountain = self.performance_reviewer.review_performance(
                        source_fountain, analysis, source_cards=source_cards, source_language=source_language,
                        deadline=deadline, ensure_not_cancelled=lambda: self._ensure_not_cancelled(task_id),
                        on_progress=self._stream_reporter(task_id, "analyzing", 90),
                        preserve_existing_directions=adaptation_result is None,
                        source_adaptation=adaptation_result if not shortening and policy.instructions else None,
                    )
                structured = canonical_analysis_to_v1(
                    source_fountain,
                    analysis,
                    document_id,
                    task["owner_user_id"],
                    imported,
                    max_points=self.emotion_arc_max_points,
                    author=author,
                )
                structured["source_language"] = source_language
            self._ensure_not_cancelled(task_id)
            if imported.extension != ".json" and self.initialize_pronunciation_dictionary:
                from narravant.domain.pronunciation import PronunciationDictionary
                from narravant.services.pronunciation_generation import (
                    PronunciationCancelled,
                    PronunciationGenerationService,
                )

                self.tasks.publish(
                    task_id,
                    "progress",
                    {
                        "phase": "pronunciation_dictionary",
                        "percentage": 95,
                        "message": "読み候補を作成しています。",
                    },
                )

                def dictionary_cancelled() -> bool:
                    current = self.tasks.repository.get(task_id)
                    return current is None or TaskStatus(current["status"]) in {
                        TaskStatus.CANCEL_REQUESTED,
                        TaskStatus.CANCELLED,
                    }

                try:
                    result = PronunciationGenerationService(self.analyzer).generate(
                        str(structured["source_fountain"]),
                        PronunciationDictionary(),
                        processing_deadline=deadline,
                        should_cancel=dictionary_cancelled,
                        source_language=source_language,
                        max_source_bytes=self.max_size_bytes,
                        on_progress=lambda done, total: self.tasks.publish(
                            task_id,
                            "progress",
                            {
                                "phase": "pronunciation_dictionary",
                                "percentage": 95,
                                "message": f"読み候補を作成しています ({done}/{total})",
                            },
                        ),
                    )
                    initial_dictionary = result.dictionary
                    if result.source_fountain is not None:
                        updated_scenes = [
                            scene.to_dict() for scene in FountainParser.parse(result.source_fountain).scenes
                        ]
                        structured["source_fountain"] = result.source_fountain
                        structured["scenes"] = updated_scenes
                except PronunciationCancelled:
                    self._ensure_not_cancelled(task_id)
                    raise
                except Exception:
                    self._ensure_not_cancelled(task_id)
                    logger.warning("Import initial dictionary failed reason=unexpected_generation_error")
                    initial_dictionary = PronunciationDictionary(initialization="failed")
                structured["pronunciation_dictionary"] = initial_dictionary.model_dump(mode="json")
            self._ensure_not_cancelled(task_id)
            if deadline is not None:
                if monotonic() >= deadline:
                    raise VertexStreamTimeoutError("processing", self.processing_timeout_seconds)
                generation_report = build_generation_report(
                    options,
                    estimate_duration(str(structured["source_fountain"]), policy.limit.profile),
                    duration_reasons,
                    adaptation_result.generation_notes if adaptation_result is not None and policy.instructions else (),
                )
                if monotonic() >= deadline:
                    raise VertexStreamTimeoutError("processing", self.processing_timeout_seconds)
            self._ensure_not_cancelled(task_id)
            draft = ImportDraft(
                task_id,
                task["owner_user_id"],
                document_id,
                None,
                structured,
                monotonic() + self.drafts.ttl_seconds,
                generation_report=generation_report,
            )
            self.drafts.put(draft)
            completed = self.tasks.complete_import_draft(
                task_id,
                {"import_draft": draft_response(draft).model_dump(mode="json")},
                self.drafts.ttl_seconds,
            )
            if not completed:
                self.drafts.discard(task_id)
                return
            logger.info(
                "Import draft completed task_id=%s document_id=%s format=%s",
                task_id,
                document_id,
                imported.extension,
            )
        except ImportValidationError as exc:
            self._fail(task_id, exc.code, str(exc), retryable=False)
        except NarrativeAdaptationError as exc:
            if failure := gemini_task_error(exc):
                self._fail(task_id, **failure)
                return
            context = exc.context or {}
            logger.error(
                "Import adaptation error task_id=%s code=%s reason=%s phase=%s scene_number=%s "
                "revision_count=%s max_retries=%s attempt_count=%s max_attempts=%s issue_types=%s "
                "parsed_scene_count=%s",
                task_id, exc.code, context.get("reason"), context.get("phase"), context.get("scene_number"),
                context.get("revision_count"), context.get("max_retries"), context.get("attempt_count"),
                context.get("max_attempts"), context.get("issue_types"), context.get("parsed_scene_count"),
            )
            self._fail(task_id, exc.code, str(exc), retryable=False, context=exc.context)
        except OptimisticLockError:
            self._fail(
                task_id,
                "CONFLICT",
                "文書が更新されました。再読み込みして再試行してください。",
                retryable=True,
            )
        except VertexAnalysisValidationError as exc:
            logger.error(
                "Import analysis validation failed task_id=%s reason=%s attempt_count=%s "
                "max_attempts=%s expected_scene_count=%s",
                task_id, exc.context["reason"], exc.context["attempt_count"],
                exc.context["max_attempts"], exc.context["expected_scene_count"],
            )
            self._fail(
                task_id, "IMPORT_FAILED", "生成された分析結果を検証できませんでした。",
                retryable=False, context=exc.context,
            )
        except (VertexStreamTimeoutError, NarrativeAdaptationTimeout):
            self._fail(task_id, "IMPORT_FAILED", VERTEX_TIMEOUT_MESSAGE, retryable=True)
        except GeneratedFountainCueError as exc:
            logger.error(
                "Import task failed due to invalid generated cue task_id=%s reason=%s scene_number=%s line_number=%s",
                task_id,
                exc.reason,
                exc.scene_number,
                exc.line_number,
            )
            self._fail(
                task_id,
                "INVALID_SCRIPT_STRUCTURE",
                "生成された脚本の構造が不正です。",
                retryable=False,
                context={
                    "reason": "scene_structure_invalid",
                    "scene_number": exc.scene_number,
                    "line_number": exc.line_number,
                },
            )
        except ContentLanguageMismatch:
            logger.error("Import task failed due to output language mismatch task_id=%s", task_id)
            self._fail(
                task_id,
                "IMPORT_FAILED",
                "文書のImportまたは分析に失敗しました。",
                retryable=False,
                context={"reason": "output_language_mismatch"},
            )
        except Exception as exc:
            if failure := gemini_task_error(exc):
                self._fail(task_id, **failure)
            elif is_transient_vertex_error(exc):
                logger.error(
                    "Import task failed task_id=%s error_code=%s retryable=true",
                    task_id,
                    getattr(exc, "code", None),
                )
                message = (
                    VERTEX_RATE_LIMIT_MESSAGE if getattr(exc, "code", None) == 429 else VERTEX_TEMPORARY_SERVICE_MESSAGE
                )
                metadata = safe_vertex_error_metadata(exc)
                self._fail(task_id, "IMPORT_FAILED", message, retryable=True,
                           provider_status=metadata.code if metadata else None)
            else:
                # 例外本文には原文・中間計画が含まれ得るため、安全なメタデータだけを記録する。
                error_metadata = safe_vertex_error_metadata(exc)
                if error_metadata is not None:
                    logger.error(
                        "Import task failed task_id=%s error_type=%s error_code=%s error_status=%s reason=%s",
                        task_id,
                        type(exc).__name__,
                        error_metadata.code,
                        error_metadata.status,
                        error_metadata.reason,
                    )
                else:
                    logger.error("Import task failed task_id=%s error_type=%s", task_id, type(exc).__name__)
                self._fail(
                    task_id,
                    "IMPORT_FAILED",
                    "文書のImportまたは分析に失敗しました。",
                    retryable=False,
                    provider_status=error_metadata.code if error_metadata else None,
                )

    def _route_text_import(
        self,
        task_id: str,
        imported: ValidatedImport,
        deadline: float,
        *,
        generation_policy: GenerationPolicy,
    ) -> tuple[str | AdaptationResult, str | None, str | None, SourceLanguage]:
        text = _required_text(imported)
        self.tasks.publish(
            task_id,
            "progress",
            {
                "phase": "classifying",
                "percentage": 10,
                "message": "テキストの種別を判定しています。",
            },
        )
        classification = self.adapter.classify_text(
            text,
            on_progress=self._stream_reporter(task_id, "classifying", 10),
            deadline=deadline,
        )
        self._ensure_not_cancelled(task_id)
        source_language = classification.source_language
        title = _validated_title_page_value(text, classification.source_title)
        author = _validated_title_page_value(text, classification.source_author)
        if classification.source_type == SourceKind.SCREENPLAY:
            self.tasks.publish(
                task_id,
                "progress",
                {
                    "phase": "writing",
                    "percentage": 20,
                    "message": "脚本を正規化しています。",
                },
            )
            normalized = self.analyzer.normalize_screenplay_text(
                text,
                on_progress=self._stream_reporter(task_id, "writing", 20),
                deadline=deadline,
                source_language=source_language,
            )
            return normalized.fountain, title, author, source_language
        result = self.adapter.adapt_text(
            text,
            on_progress=self._adaptation_reporter(task_id),
            ensure_not_cancelled=lambda: self._ensure_not_cancelled(task_id),
            deadline=deadline,
            source_language=source_language,
            generation_policy=generation_policy,
        )
        return result, title or _prose_text_title(text), author, source_language

    def _route_pdf_import(
        self,
        task_id: str,
        content: bytes,
        deadline: float,
        *,
        generation_policy: GenerationPolicy,
    ) -> tuple[str | AdaptationResult, SourceLanguage]:
        self.tasks.publish(
            task_id,
            "progress",
            {
                "phase": "classifying",
                "percentage": 10,
                "message": "PDFの種別を判定しています。",
            },
        )
        classification = self.adapter.classify_pdf(
            content,
            on_progress=self._stream_reporter(task_id, "classifying", 10),
            deadline=deadline,
        )
        self._ensure_not_cancelled(task_id)
        language = classification.source_language
        if classification.source_type == SourceKind.SCREENPLAY:
            self.tasks.publish(
                task_id,
                "progress",
                {
                    "phase": "writing",
                    "percentage": 20,
                    "message": "原PDFから脚本を正規化しています。",
                },
            )
            return self.analyzer.normalize_screenplay_pdf(
                content,
                on_progress=self._stream_reporter(task_id, "writing", 20),
                deadline=deadline,
                source_language=language,
            ), language
        return self.adapter.adapt_pdf(
            content,
            on_progress=self._adaptation_reporter(task_id),
            ensure_not_cancelled=lambda: self._ensure_not_cancelled(task_id),
            deadline=deadline,
            source_language=language,
            generation_policy=generation_policy,
        ), language

    def _adaptation_reporter(self, task_id: str) -> Callable[[str, int], None]:
        phase_info: dict[str, tuple[int, str]] = {
            "reading": (20, "物語を読み込んでいます。"),
            "building_plot_graph": (35, "因果プロットグラフを構築しています。"),
            "planning": (45, "脚色アウトラインを計画しています。"),
            "writing": (55, "シーンを生成しています。"),
            "verifying": (60, "シーンの整合性を検証しています。"),
        }

        def report(phase: str, _count: int) -> None:
            self._ensure_not_cancelled(task_id)
            percentage, message = phase_info.get(phase, (50, "処理中..."))
            self.tasks.publish(
                task_id,
                "progress",
                {
                    "phase": phase,
                    "percentage": percentage,
                    "message": message,
                },
            )

        return report

    def save(
        self,
        task_id: str,
        owner_user_id: str,
        edits: ImportDraftSaveRequest | None = None,
    ) -> tuple[str, int, int]:
        draft = self.drafts.get(task_id)
        if draft is None or draft.owner_user_id != owner_user_id:
            if self.drafts.was_expired(task_id):
                raise ImportDraftExpiredError(task_id)
            raise KeyError(task_id)
        structured = (
            _apply_import_draft_edits(draft.structured, edits, max_points=self.emotion_arc_max_points)
            if edits is not None
            else deepcopy(draft.structured)
        )
        metadata = structured["metadata"]  # type: ignore[assignment]
        title = str(metadata["title"]).strip()
        vector = self.valence_vectorizer.document_vector(structured)
        if vector is not None:
            structured["emotion_arc"]["valence_vector"] = vector  # type: ignore[index]
        row = self.repository.create_document(
            draft.document_id,
            owner_user_id,
            title,
            structured,
            valence_vector=vector,
        )
        version_id = 1
        self.drafts.discard(task_id)
        return draft.document_id, version_id, int(row["version_id"])

    def _ensure_not_cancelled(self, task_id: str) -> None:
        task = self.tasks.repository.get(task_id)
        if task is None:
            return
        status = TaskStatus(task["status"])
        if status is TaskStatus.CANCEL_REQUESTED:
            self.tasks.cancel(task_id, import_cancellation_message(task["task_type"]))
        if status in {TaskStatus.CANCEL_REQUESTED, TaskStatus.CANCELLED}:
            raise RuntimeError("cancelled")

    def _fail(
        self, task_id: str, code: str, message: str, *, retryable: bool,
        context: dict[str, object] | None = None,
        provider_status: int | None = None,
    ) -> None:
        task = self.tasks.repository.get(task_id)
        if task is not None and TaskStatus(task["status"]) is TaskStatus.COMPLETED:
            return
        if task is not None and TaskStatus(task["status"]) not in TERMINAL_TASK_STATUSES:
            payload = {"code": code, "message": message, "retryable": retryable}
            if context is not None:
                payload["context"] = context
            self.tasks.fail(task_id, payload, provider_status=provider_status)
        self.drafts.discard(task_id)

    def _stream_reporter(self, task_id: str, phase: str, percentage: int) -> ProgressReporter:
        def report(received: int) -> None:
            # Vertex invokes this once per received chunk; cancellation is observed
            # before the next chunk is accepted or persisted as task progress.
            self._ensure_not_cancelled(task_id)
            self.tasks.publish(
                task_id,
                "progress",
                {
                    "phase": phase,
                    "percentage": percentage,
                    "message": "生成AI応答を受信しています。",
                    "received_characters": received,
                },
            )

        return report


def _required_text(imported: ValidatedImport) -> str:
    if imported.text is None:
        raise ValueError("テキスト本文がありません。")
    return imported.text


def _validate_import_fountain(
    fountain: str, known_source_speakers: list[str], source_language: SourceLanguage
) -> ParsedScript:
    validate_generated_fountain_cues(fountain, known_source_speakers=known_source_speakers, strict_speaker_names=False)
    parsed = FountainParser.parse(fountain)
    if parsed.scene_count() < 1 or parsed.utterance_count() < 1:
        raise ImportValidationError("INVALID_SCRIPT_STRUCTURE", "生成された脚本にシーンまたは発話がありません。")
    validate_text_language("\n".join(item.text for item in parsed.all_utterances()), source_language)
    return parsed


def _adjust_verified_generation_duration(
    adapter: NarrativeAdapter,
    baseline: AdaptationResult,
    analysis: CanonicalAnalysis,
    parsed_source: ParsedScript,
    *,
    validate_candidate: Callable[[str], ParsedScript],
    analyze_candidate: Callable[[AdaptationResult], CanonicalAnalysis],
    ensure_not_cancelled: Callable[[], None],
    deadline: float,
) -> tuple[AdaptationResult, CanonicalAnalysis, ParsedScript]:
    def check_active() -> None:
        ensure_not_cancelled()
        if monotonic() >= deadline:
            raise NarrativeAdaptationTimeout("adaptation_processing_timeout")

    check_active()
    policy = baseline.generation_policy
    if policy is None or baseline.duration_revision_attempted:
        return baseline, analysis, parsed_source
    estimate = estimate_duration(baseline.fountain, policy.limit.profile)
    check_active()
    if estimate.total_ms is None or estimate.total_ms <= policy.limit.max_seconds * 1000:
        return baseline, analysis, parsed_source
    candidate = adapter.adjust_duration_after_verification(
        deepcopy(baseline),
        deepcopy(_canonical_analysis_context(analysis)),
        ensure_not_cancelled=check_active,
        deadline=deadline,
    )
    check_active()
    if candidate.fountain == baseline.fountain:
        return candidate, analysis, parsed_source
    try:
        parsed_candidate = validate_candidate(candidate.fountain)
        check_active()
        candidate_analysis = analyze_candidate(candidate)
        check_active()
        final = adapter.verify_after_analysis(
            candidate,
            _canonical_analysis_context(candidate_analysis),
            ensure_not_cancelled=check_active,
            deadline=deadline,
            allow_revision=False,
        )
        check_active()
        if final.fountain != candidate.fountain:
            raise NarrativeAdaptationError("ADAPTATION_VERIFICATION_FAILED")
        return final, candidate_analysis, parsed_candidate
    except (GeneratedFountainCueError, ContentLanguageMismatch, VertexAnalysisValidationError):
        pass
    except ImportValidationError as exc:
        if exc.code != "INVALID_SCRIPT_STRUCTURE":
            raise
    except NarrativeAdaptationError as exc:
        if (
            exc.code != "ADAPTATION_VERIFICATION_FAILED"
            or (exc.context or {}).get("reason") != "major_issues_in_final_verification"
        ):
            raise

    check_active()
    return (
        replace(
            baseline,
            revision_count=candidate.revision_count,
            duration_revision_attempted=candidate.duration_revision_attempted,
            duration_reason_codes=("no_safe_improvement",),
        ),
        analysis,
        parsed_source,
    )


def _canonical_analysis_context(analysis: CanonicalAnalysis) -> dict[str, object]:
    """初稿分析を Import 中だけの原作照合 context に射影する。"""
    return {
        "metadata": analysis.metadata,
        "emotion_arc": analysis.emotion_arc,
        "characters": analysis.characters,
        "turning_points": analysis.turning_points,
        "narrator": analysis.narrator,
    }


def _reject_duplicate_pairs(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ImportValidationError("INVALID_NATIVE_DOCUMENT", "Native JSONに重複キーがあります。")
        result[key] = value
    return result


def native_exchange_to_v1(
    text: str,
    document_id: str,
    owner_user_id: str,
    imported: ValidatedImport,
    *,
    max_points: int,
) -> dict[str, object]:
    try:
        raw = json.loads(text, object_pairs_hook=_reject_duplicate_pairs)
        if not isinstance(raw, dict) or type(raw.get("format_version")) is not int:
            raise ValueError("Invalid Native version")
        if raw.get("format") == "narravant-native" and raw["format_version"] == 1:
            raise ImportValidationError(
                "UNSUPPORTED_NATIVE_V1",
                "Native JSON v1 は対応を終了しました。0.9.0 などの旧版で取り込み、"
                "Native JSON v2 で書き出してから、もう一度取り込んでください。",
            )
        envelope = NativeExchangeEnvelopeV2.model_validate(raw)
    except ImportValidationError:
        raise
    except ValueError as exc:
        raise ImportValidationError("INVALID_NATIVE_DOCUMENT", "Native JSONの形式または検証条件が不正です。") from exc
    document = envelope.document
    parsed = FountainParser.parse(document.source_fountain)
    # Parsing normalizes whitespace for analysis. Keep the exported source and its original offsets.
    parsed.source_fountain = document.source_fountain
    titles = (document.title, document.metadata.title, parsed.metadata.title)
    if not parsed.scenes or not parsed.metadata.title or len({_normalized_title(value) for value in titles}) != 1:
        raise ImportValidationError(
            "INVALID_NATIVE_DOCUMENT",
            "Native JSONのタイトルまたはFountain本文が一致しません。",
        )
    _validate_native_cross_fields(document, parsed.scene_count(), max_points=max_points)
    analysis = {
        "status": "completed",
        "turning_points": [
            {**point.model_dump(), "label": TURNING_POINT_LABELS[point.tp_number]}
            for point in document.analysis.turning_points
        ],
        "characters": [character.model_dump() for character in document.analysis.characters],
    }
    emotion_arc = {
        "valence": document.emotion_arc.valence,
        "tension": document.emotion_arc.tension,
        "characters": document.emotion_arc.characters,
        "scene_mapping": scene_mapping_payload(parsed.scene_count(), max_points),
        "valence_vector": default_valence_vectorizer.vectorize(document.emotion_arc.valence),
    }
    structured = parsed.to_v1_json(
        document_id,
        owner_user_id,
        {
            "filename": imported.filename,
            "media_type": imported.media_type,
            "sha256": sha256(parsed.source_fountain.encode()).hexdigest(),
        },
        analysis,
        emotion_arc=emotion_arc,
        narrator=document.narrator.model_dump(),
        voice_assignments=[va.model_dump() for va in document.voice_assignments],
        pronunciation_dictionary=document.pronunciation_dictionary,
    )
    structured["metadata"] = document.metadata.model_dump()
    return structured


def _normalized_title(value: str) -> str:
    return unicodedata.normalize("NFC", value).strip()


def _validate_native_cross_fields(document: NativeDocumentSchemaV2, scene_count: int, *, max_points: int) -> None:
    points = document.analysis.turning_points
    if sorted(point.tp_number for point in points) != [1, 2, 3, 4, 5] or any(
        point.availability == "identified" and point.scene_number > scene_count for point in points
    ):
        raise ImportValidationError("INVALID_NATIVE_DOCUMENT", "Native JSONの転換点が不正です。")
    names = [character.name for character in document.analysis.characters]
    if len(names) != len(set(names)) or set(names) != set(document.emotion_arc.characters):
        raise ImportValidationError("INVALID_NATIVE_DOCUMENT", "Native JSONのキャラクター集合が一致しません。")
    arcs = [
        document.emotion_arc.valence,
        document.emotion_arc.tension,
        *document.emotion_arc.characters.values(),
    ]
    expected_arc_length = min(scene_count, max_points)
    if any(len(values) != expected_arc_length for values in arcs):
        raise ImportValidationError(
            "INVALID_NATIVE_DOCUMENT",
            "Native JSONの感情アーク長が不正です。",
        )
    if (
        any(not 1 <= value <= 7 for value in document.emotion_arc.valence)
        or any(not -3 <= value <= 3 for value in document.emotion_arc.tension)
        or any(not 0 <= value <= 7 for values in document.emotion_arc.characters.values() for value in values)
    ):
        raise ImportValidationError("INVALID_NATIVE_DOCUMENT", "Native JSONの感情アーク値が範囲外です。")


def canonical_analysis_to_v1(
    source_fountain: str,
    analysis: CanonicalAnalysis,
    document_id: str,
    owner_user_id: str,
    imported: ValidatedImport,
    *,
    max_points: int,
    author: str | None = None,
) -> dict[str, object]:
    enriched = compose_enriched_fountain(source_fountain, analysis, author=author)
    parsed = FountainParser.parse(enriched)
    if parsed.scene_count() < 1 or parsed.utterance_count() < 1:
        raise ImportValidationError("INVALID_SCRIPT_STRUCTURE", "分析済みFountainにシーンまたは発話がありません。")
    validate_canonical_analysis(analysis, parsed.scene_count(), max_points=max_points)
    emotion_arc = dict(analysis.emotion_arc)
    emotion_arc["valence_vector"] = default_valence_vectorizer.vectorize(emotion_arc["valence"])
    narrator = getattr(analysis, "narrator", None) or {"voice_traits": ""}
    structured = parsed.to_v1_json(
        document_id,
        owner_user_id,
        {
            "filename": imported.filename,
            "media_type": imported.media_type,
            "sha256": sha256(parsed.source_fountain.encode()).hexdigest(),
        },
        {
            "status": "completed",
            "turning_points": analysis.turning_points,
            "characters": analysis.characters,
        },
        emotion_arc=emotion_arc,
        narrator=narrator,
    )
    structured["metadata"] = analysis.metadata
    return structured


def _clean_character_name(name: str) -> str:
    return normalize_speaker_name(name)


def align_character_arcs(
    generated_arcs: dict[str, list[int]],
    expected_names: list[str],
    scene_count: int,
    fallback_arc: list[int] | None = None,
) -> dict[str, list[int]]:
    """Align generated character emotion arcs to the expected character names."""
    if fallback_arc is None or len(fallback_arc) != scene_count:
        fallback_arc = [0] * scene_count

    result: dict[str, list[int]] = {}
    remaining_generated = dict(generated_arcs)
    remaining_expected = list(expected_names)

    # 1. Exact match
    for exp_name in list(remaining_expected):
        if exp_name in remaining_generated:
            arc = remaining_generated.pop(exp_name)
            result[exp_name] = arc if isinstance(arc, list) and len(arc) == scene_count else fallback_arc
            remaining_expected.remove(exp_name)

    # 2. Normalized base name match (without parenthesized aliases)
    if remaining_expected and remaining_generated:
        for exp_name in list(remaining_expected):
            exp_clean = _clean_character_name(exp_name)
            matched_gen_key = None
            for gen_name in remaining_generated:
                gen_clean = _clean_character_name(gen_name)
                if exp_clean and gen_clean and exp_clean == gen_clean:
                    matched_gen_key = gen_name
                    break
            if matched_gen_key is not None:
                arc = remaining_generated.pop(matched_gen_key)
                result[exp_name] = arc if isinstance(arc, list) and len(arc) == scene_count else fallback_arc
                remaining_expected.remove(exp_name)

    # 3. Substring / containment match
    if remaining_expected and remaining_generated:
        for exp_name in list(remaining_expected):
            exp_clean = _clean_character_name(exp_name)
            matched_gen_key = None
            for gen_name in remaining_generated:
                gen_clean = _clean_character_name(gen_name)
                if exp_clean and gen_clean and (exp_clean in gen_clean or gen_clean in exp_clean):
                    matched_gen_key = gen_name
                    break
            if matched_gen_key is not None:
                arc = remaining_generated.pop(matched_gen_key)
                result[exp_name] = arc if isinstance(arc, list) and len(arc) == scene_count else fallback_arc
                remaining_expected.remove(exp_name)

    # 4. Fill any remaining expected characters with fallback
    for exp_name in remaining_expected:
        result[exp_name] = fallback_arc

    return result


def validate_canonical_analysis(analysis: CanonicalAnalysis, scene_count: int, *, max_points: int) -> None:
    """Validate an LLM result before it can become a draft or reanalysis response."""
    points = analysis.turning_points
    if sorted(point.get("tp_number") for point in points) != [1, 2, 3, 4, 5]:
        raise ValueError("分析結果の5転換点が不完全です。")
    for point in points:
        availability = point.get("availability")
        if availability == "identified":
            scene_number = point.get("scene_number")
            if (
                not isinstance(scene_number, int)
                or isinstance(scene_number, bool)
                or not 1 <= scene_number <= scene_count
            ):
                raise ValueError("分析結果の転換点シーン番号が不正です。")
        elif availability == "not_applicable":
            if point.get("scene_number") is not None or point.get("change") is not None:
                raise ValueError("分析結果の転換点（該当なし）にシーン番号または変化が含まれています。")
            if point.get("involved_characters"):
                raise ValueError("分析結果の転換点（該当なし）に関係人物が含まれています。")
            reason = point.get("reason")
            if not isinstance(reason, str) or not reason.strip():
                raise ValueError("分析結果の転換点（該当なし）に理由がありません。")
        else:
            raise ValueError("分析結果の転換点のavailabilityが不正です。")
    characters = analysis.characters
    names = [character.get("name") for character in characters]
    arc_characters = analysis.emotion_arc.get("characters")
    if len(names) != len(set(names)) or not isinstance(arc_characters, dict) or set(names) != set(arc_characters):
        raise ValueError("分析結果のキャラクター集合が不正です。")
    arcs = [
        analysis.emotion_arc.get("valence"),
        analysis.emotion_arc.get("tension"),
        *arc_characters.values(),
    ]
    expected_arc_length = min(scene_count, max_points)
    if any(not isinstance(values, list) or len(values) != expected_arc_length for values in arcs):
        raise ValueError("分析結果の感情アーク長が不正です。")
    if analysis.emotion_arc.get("scene_mapping") != scene_mapping_payload(scene_count, max_points):
        raise ValueError("分析結果のscene mappingが現在のシーン数と一致しません。")
    valence = analysis.emotion_arc["valence"]
    tension = analysis.emotion_arc["tension"]
    if any(not isinstance(value, int) or isinstance(value, bool) or not 1 <= value <= 7 for value in valence):
        raise ValueError("分析結果のValenceが不正です。")
    if any(not isinstance(value, int) or isinstance(value, bool) or not -3 <= value <= 3 for value in tension):
        raise ValueError("分析結果のTensionが不正です。")
    if any(
        not isinstance(value, int) or isinstance(value, bool) or not 0 <= value <= 7
        for arc in arc_characters.values()
        for value in arc
    ):
        raise ValueError("分析結果のキャラクターValenceが不正です。")


def _apply_import_draft_edits(
    source: dict[str, object], edits: ImportDraftSaveRequest, *, max_points: int
) -> dict[str, object]:
    """Rebuild server-derived Import draft fields from the currently edited client draft."""
    parsed = FountainParser.parse(edits.fountain_text)
    if edits.fountain_text == source["source_fountain"]:
        parsed.source_fountain = edits.fountain_text
    if not parsed.scenes:
        raise ValueError("Fountain本文にシーンがありません。")

    structured = deepcopy(source)
    metadata = edits.metadata.model_dump()
    metadata["title"] = edits.title.strip()
    analysis = edits.analysis.model_dump()
    analysis["turning_points"] = [
        {**point, "label": TURNING_POINT_LABELS[point["tp_number"]]} for point in analysis["turning_points"]
    ]
    emotion_arc = edits.emotion_arc.model_dump()

    structured["source_fountain"] = parsed.source_fountain
    structured["scenes"] = [scene.to_dict() for scene in parsed.scenes]
    structured["source"] = {
        **structured["source"],  # type: ignore[arg-type]
        "sha256": sha256(parsed.source_fountain.encode("utf-8")).hexdigest(),
    }
    structured["metadata"] = metadata
    structured["analysis"] = analysis
    structured["emotion_arc"] = emotion_arc
    structured["narrator"] = edits.narrator.model_dump()
    structured["voice_assignments"] = [assignment.model_dump() for assignment in edits.voice_assignments]
    if "pronunciation_dictionary" in edits.model_fields_set:
        structured["pronunciation_dictionary"] = edits.pronunciation_dictionary.model_dump(mode="json")
    validate_canonical_analysis(
        CanonicalAnalysis(
            metadata=metadata,
            emotion_arc=emotion_arc,
            characters=analysis["characters"],
            turning_points=analysis["turning_points"],
        ),
        parsed.scene_count(),
        max_points=max_points,
    )
    return structured


def draft_response(draft: ImportDraft) -> ImportDraftResponse:
    structured = draft.structured
    metadata = structured["metadata"]  # type: ignore[assignment]
    narrator_data = structured.get("narrator")
    narrator = NarratorSchema(**narrator_data) if isinstance(narrator_data, dict) else NarratorSchema()
    voice_assignments_data = structured.get("voice_assignments")
    voice_assignments = (
        [VoiceAssignmentSchema(**va) for va in voice_assignments_data]
        if isinstance(voice_assignments_data, list)
        else []
    )
    return ImportDraftResponse(
        document_id=draft.document_id,
        expected_version=draft.expected_version,
        version_id=int(structured["version_id"]),
        title=str(metadata["title"]),
        source_fountain=str(structured["source_fountain"]),
        source_language=structured.get("source_language"),
        metadata=metadata,
        scenes=[SceneSchema(**scene) for scene in structured["scenes"]],  # type: ignore[arg-type]
        analysis=AnalysisSchema(**structured["analysis"]),
        emotion_arc=EmotionArcSchema(**structured["emotion_arc"]),  # type: ignore[arg-type]
        narrator=narrator,
        voice_assignments=voice_assignments,
        pronunciation_dictionary=structured.get("pronunciation_dictionary", {}),
        generation_report=draft.generation_report,
    )


def compose_enriched_fountain(source_fountain: str, analysis: CanonicalAnalysis, *, author: str | None = None) -> str:
    """Render the title page and canonical scene body without analysis section headings."""
    metadata = analysis.metadata
    title = str(metadata.get("title", "")).strip()
    if not title or not str(metadata.get("logline", "")).strip():
        raise ValueError("分析結果にtitleまたはloglineがありません。")
    _required_metadata_text(metadata, "theme_setting")
    author_line = f"\nAuthor: {author}" if author else ""
    return f"Title: {title}{author_line}\n\n{_source_scene_body(source_fountain)}\n"


def _source_scene_body(source_fountain: str) -> str:
    parsed = FountainParser.parse(source_fountain)
    if not parsed.scenes:
        raise ValueError("分析対象のFountain本文にシーン本文がありません。")
    rendered: list[str] = []
    for scene in parsed.scenes:
        body = "\n".join(scene.text.splitlines()[1:]).strip()
        heading = f"{scene.heading} #{scene.scene_number}#"
        rendered.append(f"{heading}\n\n{body}" if body else heading)
    return "\n\n".join(rendered)


def _required_metadata_text(metadata: dict[str, object], key: str) -> str:
    value = metadata.get(key)
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"分析結果に{key}がありません。")
    return value.strip()
