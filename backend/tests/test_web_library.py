"""Exercise the Web lifespan, HTTP and playback against a fresh synthetic library."""
import json
import sqlite3

import pytest
import yaml
from httpx import ASGITransport, AsyncClient
from uvicorn import Config
from uvicorn.lifespan.on import LifespanOn

from narravant import main
from narravant.api.dependencies import get_document_analyzer, get_narrative_adaptation_service
from narravant.services.tts import FakeTtsClient
from narravant.services.voice_design import FakeVoiceDesignClient
from test_acceptance_scenarios import _playback_ws_events
from test_emotion_arc_api import _completed_analysis
from test_import_api import NoGeminiAdapter, NoGeminiAnalyzer, _native_bytes


@pytest.mark.asyncio
@pytest.mark.parametrize("version", [0, 7])
async def test_uvicorn_reports_unsupported_library_once_without_traceback(tmp_path, monkeypatch, caplog, version):
    library = tmp_path / "synthetic.sqlite3"
    with sqlite3.connect(library) as conn:
        conn.execute("CREATE TABLE synthetic (id INTEGER)")
        conn.execute(f"PRAGMA user_version={version}")
    before = library.read_bytes()
    monkeypatch.setenv("LOG_LEVEL", "DEBUG")
    monkeypatch.setenv("SQLITE_DB_PATH", str(library))
    monkeypatch.setenv("GEMINI_API_KEY", "synthetic")
    monkeypatch.setattr(main, "load_dotenv", lambda *args, **kwargs: None)
    server = LifespanOn(Config(main.app, log_config=None))
    await server.startup()
    assert server.should_exit and server.startup_failed
    assert "Traceback" not in caplog.text
    expected = (
        "This version of NARRAVANT cannot open the selected SQLite database. "
        "Check SQLITE_DB_PATH in .env. To transfer a document, open the database "
        "in a compatible version of NARRAVANT and export the document as Native JSON."
    )
    assert caplog.messages.count(expected) == 1
    assert library.read_bytes() == before


@pytest.mark.asyncio
async def test_unexpected_startup_failure_keeps_traceback(monkeypatch, caplog):
    def fail(*args, **kwargs):
        raise RuntimeError("synthetic startup failure")

    monkeypatch.setattr(main, "load_dotenv", fail)
    server = LifespanOn(Config(main.app, log_config=None))
    await server.startup()
    assert server.should_exit and server.startup_failed
    assert caplog.text.count("Traceback (most recent call last)") == 1
    assert "RuntimeError: synthetic startup failure" in caplog.text


@pytest.mark.asyncio
async def test_web_library_survives_restart(monkeypatch, tmp_path):
    db = tmp_path / "library.sqlite3"
    monkeypatch.setenv("SQLITE_DB_PATH", str(db))
    monkeypatch.setenv("LOCAL_STORAGE_PATH", str(tmp_path / "old-storage"))
    monkeypatch.setenv("LOG_LEVEL", "INFO")
    monkeypatch.setenv("GEMINI_API_KEY", "synthetic")
    monkeypatch.setattr(main, "load_dotenv", lambda *args, **kwargs: None)
    monkeypatch.setitem(main.app.dependency_overrides, get_document_analyzer, NoGeminiAnalyzer)
    monkeypatch.setitem(main.app.dependency_overrides, get_narrative_adaptation_service, NoGeminiAdapter)
    monkeypatch.setattr("narravant.api.playback._build_tts_client", lambda settings: FakeTtsClient())
    monkeypatch.setattr("narravant.api.playback._build_voice_design_client", lambda settings: FakeVoiceDesignClient())
    base = "/api/v1/documents"
    native = json.loads(_native_bytes())
    native["format_version"] = 2
    native["document"].setdefault("pronunciation_dictionary", {
        "schema_version": 1, "initialization": "not_started", "entries": [],
    })
    native["document"]["voice_assignments"] = [{"speaker": "Narrator", "voice_id": "Kore"}]
    async with AsyncClient(transport=ASGITransport(app=main.app), base_url="http://synthetic") as client:
        async with main.lifespan(main.app):
            with sqlite3.connect(db) as conn:
                assert conn.execute("PRAGMA user_version").fetchone() == (1,)
            response = await client.post(f"{base}/import", files={"file": ("work.json", json.dumps(native))})
            assert response.status_code == 202, response.text
            task_id = response.json()["task_id"]
            progress = await client.get(f"/api/v1/tasks/{task_id}/progress")
            assert "event: completed" in progress.text, progress.text
            draft = json.loads(progress.text.split("event: completed\ndata: ")[1])["import_draft"]
            edits = {key: draft[key] for key in (
                "title", "metadata", "analysis", "emotion_arc", "narrator",
                "voice_assignments", "pronunciation_dictionary",
            )}
            response = await client.post(f"{base}/import/{task_id}/save", json={
                **edits, "fountain_text": draft["source_fountain"],
            })
            assert response.status_code == 200, response.text
            path = f"{base}/{response.json()['document_id']}"
            first = (await client.get(path)).json()
            assert first["is_saved"] and first["gcs_uri"] is None
            renamed = await client.put(path, json={"expected_version": first["expected_version"], "title": "New name"})
            assert renamed.status_code == 200 and renamed.json()["version_id"] == 1
            changed = await client.put(path, json={
                "expected_version": renamed.json()["expected_version"], "metadata": {"logline": "Second version"},
            })
            assert changed.status_code == 200 and changed.json()["title"] == "New name"
            assert changed.json()["version_id"] == 2
        async with main.lifespan(main.app):
            assert (await client.get(f"{path}/versions/1")).json()["metadata"]["logline"] == "Logline"
            current = (await client.get(path)).json()
            assert current["version_id"] == 2 and current["metadata"]["logline"] == "Second version"
            class Analyzer:
                def analyze(self, source, on_progress, **kwargs):
                    return _completed_analysis()

            monkeypatch.setitem(main.app.dependency_overrides, get_document_analyzer, Analyzer)
            reanalysis = await client.post(f"{path}/emotion-arc/reanalyze")
            assert reanalysis.status_code == 202
            progress = await client.get(f"/api/v1/tasks/{reanalysis.json()['task_id']}/progress")
            assert "event: completed" in progress.text, progress.text
            assert (await client.get(path)).json()["version_id"] == 2
            events = await _playback_ws_events(f"{path}/playback", {"action": "start", "scene_number": 1})
            assert "audio_chunk" in [event["event"] for event in events], events
            assert events[-1]["event"] == "playback_complete"
            assert (await client.delete(path)).is_success
        async with main.lifespan(main.app):
            assert (await client.get(path)).status_code == 404
    assert not (tmp_path / "old-storage").exists()


@pytest.mark.asyncio
async def test_configured_valence_search_survives_save_activation_and_rebuild(monkeypatch, tmp_path):
    config = yaml.safe_load((main.BACKEND_ROOT / "config.yaml").read_text())
    config["valence_vectorization"].update(level_weight=0.1, slope_weight=0.9)
    yaml_path = tmp_path / "config.yaml"
    yaml_path.write_text(yaml.safe_dump(config))
    monkeypatch.setattr(main, "BACKEND_ROOT", tmp_path)
    monkeypatch.setattr(main, "load_dotenv", lambda *args, **kwargs: None)
    monkeypatch.setenv("SQLITE_DB_PATH", str(tmp_path / "library.sqlite3"))
    monkeypatch.setenv("GEMINI_API_KEY", "synthetic")
    monkeypatch.setenv("LOG_LEVEL", "INFO")
    monkeypatch.setitem(main.app.dependency_overrides, get_document_analyzer, NoGeminiAnalyzer)
    monkeypatch.setitem(main.app.dependency_overrides, get_narrative_adaptation_service, NoGeminiAdapter)
    native = json.loads(_native_bytes())
    doc = native["document"]
    doc["source_fountain"] += "\nINT. HALL - NIGHT #2#\n\nSecond action.\n"
    doc["emotion_arc"] = {"valence": [1, 7], "tension": [0, 0], "characters": {"A": [4, 4]}}
    base = "/api/v1/documents"

    async def check_distances(client, document_id, pattern):
        for params in ({"arc_pattern_id": pattern}, {"similar_to_arc_id": document_id}):
            results = await client.get(base, params=params)
            assert results.status_code == 200, results.text
            items = results.json()["items"]
            assert [item["document_id"] for item in items] == [document_id]
            assert items[0]["arc_distance"] == pytest.approx(0.0, abs=1e-6)

    async with AsyncClient(transport=ASGITransport(app=main.app), base_url="http://synthetic") as client:
        async with main.lifespan(main.app):
            imported = await client.post(f"{base}/import", files={"file": ("work.json", json.dumps(native))})
            assert imported.status_code == 202, imported.text
            task_id = imported.json()["task_id"]
            progress = await client.get(f"/api/v1/tasks/{task_id}/progress")
            assert "event: completed" in progress.text, progress.text
            draft = json.loads(progress.text.split("event: completed\ndata: ")[1])["import_draft"]
            edits = {
                key: draft[key]
                for key in (
                    "title",
                    "metadata",
                    "analysis",
                    "emotion_arc",
                    "narrator",
                    "voice_assignments",
                    "pronunciation_dictionary",
                )
            }
            first = await client.post(
                f"{base}/import/{task_id}/save",
                json={
                    **edits,
                    "fountain_text": draft["source_fountain"],
                },
            )
            assert first.status_code == 200, first.text
            document_id = first.json()["document_id"]
            path = f"{base}/{document_id}"
            await check_distances(client, document_id, "rise")
            response = await client.put(
                path,
                json={
                    "expected_version": 1,
                    "emotion_arc": {**draft["emotion_arc"], "valence": [7, 1]},
                },
            )
            assert response.status_code == 200 and response.json()["version_id"] == 2
            await check_distances(client, document_id, "fall")
            history = (await client.get(f"{path}/versions")).json()["items"]
        # Rebuild under a different profile. Existing canonical JSON and history stay immutable.
        config["valence_vectorization"].update(level_weight=0.9, slope_weight=0.1)
        yaml_path.write_text(yaml.safe_dump(config))
        async with main.lifespan(main.app):
            await check_distances(client, document_id, "fall")
            activated = await client.put(
                path, json={"expected_version": 2, "base_version_id": 1, "title": doc["title"]}
            )
            assert activated.status_code == 200 and activated.json()["version_id"] == 1
            await check_distances(client, document_id, "rise")
            current_history = (await client.get(f"{path}/versions")).json()["items"]
            assert [(v["version_id"], v["payload_sha256"]) for v in current_history] == [
                (v["version_id"], v["payload_sha256"]) for v in history
            ]
