from uuid import uuid4

import pytest
from pydantic import ValidationError

from narravant.api.documents import get_document_detail, update_document
from narravant.api.schemas import DocumentUpdateRequest
from narravant.domain.pronunciation import PronunciationDictionary
from test_documents_api import EMOTION_ARC_SETTINGS, _context


@pytest.mark.asyncio
async def test_document_load_excludes_invalid_entries_and_keeps_stored_content():
    repo, storage, owner = _context()
    original, meta = storage.read_structured_script("doc-1", 1)
    value = dictionary()
    good = value["entries"][0]
    invalid = {
        **good,
        "id": str(uuid4()),
        "surface": "無効語",
        "scope": {
            "type": "occurrence",
            "scene_number": 1,
            "utterance_index": 0,
            "utterance_sha256": "a" * 64,
            "start": 0,
            "end": 3,
        },
    }
    original["pronunciation_dictionary"] = {**value, "entries": [good, invalid]}
    written = storage.write_structured_script("doc-1", 1, original, if_generation_match=meta.generation)
    detail = await get_document_detail("doc-1", repo, storage, owner)
    assert [e.surface for e in detail.pronunciation_dictionary.entries] == ["東海林"]
    assert storage.read_structured_script("doc-1", 1)[0] == original
    assert storage.read_structured_script("doc-1", 1)[1].generation == written.generation


def test_dictionary_accepts_document_scope_only():
    value = dictionary()
    value["entries"][0]["scope"] = {
        "type": "occurrence",
        "scene_number": 1,
        "utterance_index": 0,
        "utterance_sha256": "a" * 64,
        "start": 0,
        "end": 3,
    }
    with pytest.raises(ValidationError):
        PronunciationDictionary.model_validate(value)


def test_stored_data_keeps_valid_pronunciations_without_provenance_metadata():
    from narravant.domain.pronunciation import read_pronunciation_dictionary

    value = dictionary()
    value["entries"][0]["source"] = "ai"
    result = read_pronunciation_dictionary(value)
    assert result.entries[0].reading == "しょうじ"
    assert "source" not in result.entries[0].model_dump()
    assert "source" not in PronunciationDictionary.model_json_schema()["$defs"]["PronunciationEntry"]["properties"]


def dictionary(**changes):
    value = {
        "schema_version": 1,
        "initialization": "completed",
        "entries": [
            {
                "id": str(uuid4()),
                "surface": "東海林",
                "language_code": "ja-JP",
                "reading": "しょうじ",
                "reading_format": "kana",
                "scope": {"type": "document"},
            }
        ],
    }
    return {**value, **changes}


@pytest.mark.asyncio
async def test_dictionary_only_save_versions_and_preserves_source_and_old_version():
    repo, storage, owner = _context()
    original, meta = storage.read_structured_script("doc-1", 1)
    detail = await get_document_detail("doc-1", repo, storage, owner)
    assert not detail.pronunciation_dictionary.entries
    assert storage.read_structured_script("doc-1", 1)[1] == meta
    value = dictionary()
    result = await update_document(
        "doc-1",
        DocumentUpdateRequest(expected_version=1, pronunciation_dictionary=value),
        repo,
        storage,
        owner,
        EMOTION_ARC_SETTINGS,
    )
    assert result.version_id == 2
    assert result.pronunciation_dictionary.model_dump(mode="json") == value
    assert result.source_fountain == original["source_fountain"]
    assert storage.read_structured_script("doc-1", 1)[0] == original
    from fastapi import HTTPException

    with pytest.raises(HTTPException) as err:
        await update_document(
            "doc-1",
            DocumentUpdateRequest(expected_version=1, pronunciation_dictionary=dictionary(entries=[])),
            repo,
            storage,
            owner,
            EMOTION_ARC_SETTINGS,
        )
    assert err.value.status_code == 409
    assert (await get_document_detail("doc-1", repo, storage, owner)).pronunciation_dictionary.entries


@pytest.mark.parametrize(
    "change", [{"enabled": 1}, {"schema_version": True}, {"entries": [*dictionary()["entries"]] * 2}]
)
def test_dictionary_rejects_invalid_contract(change):
    with pytest.raises(ValidationError):
        PronunciationDictionary.model_validate(dictionary(**change))


@pytest.mark.parametrize(
    "change",
    [
        {"reading": "showji"},
        {"reading": "・"},
        {"reading": "ー"},
        {"language_code": "en-US", "reading_format": "english_respelling", "reading": "---"},
        {"language_code": "en-US", "reading_format": "english_respelling", "reading": "'"},
        {"language_code": "en-US", "reading_format": "english_respelling"},
        {"reading": "しょうじ\n"},
        {
            "scope": {
                "type": "occurrence",
                "scene_number": 1,
                "utterance_index": False,
                "utterance_sha256": "a" * 64,
                "start": 0,
                "end": 3,
            }
        },
    ],
)
def test_entry_validation(change):
    value = dictionary()
    value["entries"][0].update(change)
    with pytest.raises(ValidationError):
        PronunciationDictionary.model_validate(value)


def test_null_dictionary_rejected_but_omitted_preserved():
    with pytest.raises(ValidationError):
        DocumentUpdateRequest(expected_version=1, pronunciation_dictionary=None)
    assert "pronunciation_dictionary" not in DocumentUpdateRequest(expected_version=1, title="Title").model_fields_set


@pytest.mark.asyncio
async def test_old_document_read_and_title_save_do_not_migrate_storage():
    repo, storage, owner = _context()
    original, meta = storage.read_structured_script("doc-1", 1)
    original.pop("pronunciation_dictionary", None)
    written = storage.write_structured_script("doc-1", 1, original, if_generation_match=meta.generation)
    detail = await get_document_detail("doc-1", repo, storage, owner)
    assert not detail.pronunciation_dictionary.entries
    assert storage.read_structured_script("doc-1", 1)[1].generation == written.generation
    saved = await update_document(
        "doc-1", DocumentUpdateRequest(expected_version=1, title="Renamed"), repo, storage, owner, EMOTION_ARC_SETTINGS
    )
    assert saved.version_id == 1
    assert storage.read_structured_script("doc-1", 1)[1].generation == written.generation


@pytest.mark.parametrize(
    "change",
    [
        {"entries": [*dictionary()["entries"]] * 501},
        {"entries": [{**dictionary()["entries"][0], "surface": "a" * 81}]},
        {"entries": [{**dictionary()["entries"][0], "reading": "(しょうじ)"}]},
        {"entries": [{**dictionary()["entries"][0], "reading": "しょうじ", "instruction": "ignored"}]},
    ],
)
def test_dictionary_external_input_bounds(change):
    with pytest.raises(ValidationError):
        PronunciationDictionary.model_validate(dictionary(**change))
