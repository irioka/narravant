"""Inspect or deliberately alter synthetic canonical data for persistence tests."""

import json
from hashlib import sha256


def payload_count(repository):
    with repository.db.session() as conn:
        return conn.execute("SELECT count(*) FROM document_payloads").fetchone()[0]


def replace_fixture_payload(repository, document_id, version_id, payload):
    encoded = json.dumps(payload, indent=2, ensure_ascii=False)
    with repository.db.session() as conn:
        conn.execute(
            "UPDATE document_payloads SET payload_json=? WHERE document_id=? AND version_id=?",
            (encoded, document_id, version_id),
        )
        conn.execute(
            "UPDATE document_versions SET payload_sha256=? WHERE document_id=? AND version_id=?",
            (sha256(encoded.encode()).hexdigest(), document_id, version_id),
        )
