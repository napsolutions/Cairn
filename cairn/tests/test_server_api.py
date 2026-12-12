from __future__ import annotations

from fastapi.testclient import TestClient
import pytest

from cairn.server import db
from cairn.server.app import app


@pytest.fixture
def client(tmp_path, monkeypatch) -> TestClient:
    monkeypatch.setattr(db, "_db_path", None)
    db.configure(tmp_path / "cairn.db")
    with TestClient(app) as test_client:
        yield test_client


def _create_project(client: TestClient) -> str:
    response = client.post(
        "/projects",
        json={
            "title": "test",
            "origin": "starting point",
            "goal": "finish",
            "hints": [{"content": "initial clue", "creator": "human"}],
        },
    )
    assert response.status_code == 201
    assert response.json()["project"]["bootstrap_enabled"] is True
    return response.json()["project"]["id"]


def test_intent_priority_is_persisted_returned_and_exported(client: TestClient) -> None:
    project_id = _create_project(client)

    response = client.post(
        f"/projects/{project_id}/intents",
        json={"from": ["origin"], "description": "scored", "creator": "reasoner", "priority": 0.75},
    )
    assert response.status_code == 201
    assert response.json()["priority"] == 0.75

    detail = client.get(f"/projects/{project_id}").json()
    assert detail["intents"][0]["priority"] == 0.75

    export = client.get(f"/projects/{project_id}/export", params={"format": "yaml"}).text
    assert "priority: 0.75" in export


def test_intent_priority_defaults_to_null_and_is_omitted_from_export(client: TestClient) -> None:
    project_id = _create_project(client)

    response = client.post(
        f"/projects/{project_id}/intents",
        json={"from": ["origin"], "description": "unscored", "creator": "reasoner"},
    )
    assert response.status_code == 201
    assert response.json()["priority"] is None

    export = client.get(f"/projects/{project_id}/export", params={"format": "yaml"}).text
    assert "priority" not in export


def test_intent_creation_rejects_out_of_range_priority(client: TestClient) -> None:
    project_id = _create_project(client)

    response = client.post(
        f"/projects/{project_id}/intents",
        json={"from": ["origin"], "description": "bad", "creator": "reasoner", "priority": 1.5},
    )
    assert response.status_code == 422


def test_update_priority_sets_and_clears_on_open_intent(client: TestClient) -> None:
    project_id = _create_project(client)
    client.post(
        f"/projects/{project_id}/intents",
        json={"from": ["origin"], "description": "investigate", "creator": "reasoner", "priority": 0.3},
    )

    response = client.put(f"/projects/{project_id}/intents/i001/priority", json={"priority": 0.9})
    assert response.status_code == 200
    assert response.json()["priority"] == 0.9

    response = client.put(f"/projects/{project_id}/intents/i001/priority", json={"priority": None})
    assert response.status_code == 200
    assert response.json()["priority"] is None


def test_update_priority_rejects_concluded_intent(client: TestClient) -> None:
    project_id = _create_project(client)
    client.post(
        f"/projects/{project_id}/intents",
        json={"from": ["origin"], "description": "investigate", "creator": "reasoner"},
    )
    client.post(f"/projects/{project_id}/intents/i001/heartbeat", json={"worker": "explorer"})
    client.post(
        f"/projects/{project_id}/intents/i001/conclude",
        json={"worker": "explorer", "description": "done"},
    )

    response = client.put(f"/projects/{project_id}/intents/i001/priority", json={"priority": 0.5})
    assert response.status_code == 409


def test_update_priority_rejects_missing_intent_and_bad_range(client: TestClient) -> None:
    project_id = _create_project(client)
    client.post(
        f"/projects/{project_id}/intents",
        json={"from": ["origin"], "description": "investigate", "creator": "reasoner"},
    )

    missing = client.put(f"/projects/{project_id}/intents/i999/priority", json={"priority": 0.5})
    assert missing.status_code == 404

    bad_range = client.put(f"/projects/{project_id}/intents/i001/priority", json={"priority": 2.0})
    assert bad_range.status_code == 422


def _conclude_fact(client: TestClient, project_id: str, description: str, confidence: float | None) -> None:
    client.post(
        f"/projects/{project_id}/intents",
        json={"from": ["origin"], "description": "investigate", "creator": "reasoner"},
    )
    client.post(f"/projects/{project_id}/intents/i001/heartbeat", json={"worker": "explorer"})
    body = {"worker": "explorer", "description": description}
    if confidence is not None:
        body["confidence"] = confidence
    client.post(f"/projects/{project_id}/intents/i001/conclude", json=body)


def test_conclude_persists_confidence_and_exports_it(client: TestClient) -> None:
    project_id = _create_project(client)
    _conclude_fact(client, project_id, "verified flag", 0.9)

    detail = client.get(f"/projects/{project_id}").json()
    fact = next(f for f in detail["facts"] if f["id"] == "f001")
    assert fact["confidence"] == 0.9

    export = client.get(f"/projects/{project_id}/export", params={"format": "yaml"}).text
    assert "confidence: 0.9" in export


def test_conclude_rejects_out_of_range_confidence(client: TestClient) -> None:
    project_id = _create_project(client)
    client.post(
        f"/projects/{project_id}/intents",
        json={"from": ["origin"], "description": "investigate", "creator": "reasoner"},
    )
    client.post(f"/projects/{project_id}/intents/i001/heartbeat", json={"worker": "explorer"})
    response = client.post(
        f"/projects/{project_id}/intents/i001/conclude",
        json={"worker": "explorer", "description": "x", "confidence": 1.5},
    )
    assert response.status_code == 422


def test_complete_gate_blocks_under_confident_facts(client: TestClient) -> None:
    project_id = _create_project(client)
    assert client.put(
        "/settings", json={"intent_timeout": 15, "reason_timeout": 15, "complete_min_confidence": 0.8}
    ).status_code == 200
    _conclude_fact(client, project_id, "weak finding", 0.3)

    blocked = client.post(
        f"/projects/{project_id}/complete",
        json={"from": ["f001"], "description": "done", "worker": "reasoner"},
    )
    assert blocked.status_code == 409

    project = client.get(f"/projects/{project_id}").json()
    assert project["project"]["status"] == "active"


def test_complete_gate_blocks_facts_without_confidence(client: TestClient) -> None:
    project_id = _create_project(client)
    client.put("/settings", json={"intent_timeout": 15, "reason_timeout": 15, "complete_min_confidence": 0.5})
    _conclude_fact(client, project_id, "ungraded finding", None)

    blocked = client.post(
        f"/projects/{project_id}/complete",
        json={"from": ["f001"], "description": "done", "worker": "reasoner"},
    )
    assert blocked.status_code == 409


def test_complete_gate_allows_sufficiently_confident_facts(client: TestClient) -> None:
    project_id = _create_project(client)
    client.put("/settings", json={"intent_timeout": 15, "reason_timeout": 15, "complete_min_confidence": 0.8})
    _conclude_fact(client, project_id, "verified flag", 0.9)

    completed = client.post(
        f"/projects/{project_id}/complete",
        json={"from": ["f001"], "description": "done", "worker": "reasoner"},
    )
    assert completed.status_code == 200
    assert client.get(f"/projects/{project_id}").json()["project"]["status"] == "completed"


def test_project_workflow_create_conclude_complete_and_reopen(client: TestClient) -> None:
    project_id = _create_project(client)

    response = client.post(
        f"/projects/{project_id}/intents",
        json={"from": ["origin"], "description": "investigate", "creator": "reasoner", "worker": None},
    )
    assert response.status_code == 201
    assert response.json()["id"] == "i001"

    response = client.post(
        f"/projects/{project_id}/intents/i001/heartbeat",
        json={"worker": "explorer"},
    )
    assert response.status_code == 200
    assert response.json()["worker"] == "explorer"

    response = client.post(
        f"/projects/{project_id}/intents/i001/conclude",
        json={"worker": "explorer", "description": "new fact"},
    )
    assert response.status_code == 200
    assert response.json()["fact"] == {"id": "f001", "description": "new fact", "confidence": None}

    response = client.post(
        f"/projects/{project_id}/complete",
        json={"from": ["f001"], "description": "solved", "worker": "reasoner"},
    )
    assert response.status_code == 200
    assert response.json()["to"] == "goal"

    response = client.post(
        f"/projects/{project_id}/reopen",
        json={"description": "human correction", "creator": "human"},
    )
    assert response.status_code == 200
    payload = response.json()
    assert payload["project"]["status"] == "active"
    assert payload["fact"] == {"id": "f002", "description": "human correction", "confidence": None}
    assert payload["intent"]["from"] == ["f001"]
    assert payload["intent"]["to"] == "f002"


def test_stopping_project_releases_claims_and_reason_but_keeps_hints_writable(client: TestClient) -> None:
    project_id = _create_project(client)
    client.post(
        f"/projects/{project_id}/intents",
        json={"from": ["origin"], "description": "work", "creator": "worker-a", "worker": "worker-a"},
    )
    client.post(
        f"/projects/{project_id}/reason/claim",
        json={"worker": "worker-b", "trigger": "facts:2->3"},
    )

    response = client.put(f"/projects/{project_id}/status", json={"status": "stopped"})
    assert response.status_code == 200
    assert response.json()["reason"] is None

    detail = client.get(f"/projects/{project_id}").json()
    assert detail["intents"][0]["worker"] is None
    assert client.post(
        f"/projects/{project_id}/hints",
        json={"content": "manual note", "creator": "human"},
    ).status_code == 201
    assert client.post(
        f"/projects/{project_id}/intents",
        json={"from": ["origin"], "description": "blocked", "creator": "reasoner", "worker": None},
    ).status_code == 403


def test_intent_creation_rejects_goal_source_and_mismatched_initial_worker(client: TestClient) -> None:
    project_id = _create_project(client)

    assert client.post(
        f"/projects/{project_id}/intents",
        json={"from": ["goal"], "description": "invalid", "creator": "reasoner", "worker": None},
    ).status_code == 400
    assert client.post(
        f"/projects/{project_id}/intents",
        json={"from": ["origin"], "description": "invalid", "creator": "reasoner", "worker": "explorer"},
    ).status_code == 400


def test_settings_and_export_are_backed_by_the_same_database(client: TestClient) -> None:
    project_id = _create_project(client)

    response = client.put("/settings", json={"intent_timeout": 30, "reason_timeout": 45})
    assert response.status_code == 200
    assert client.get("/settings").json() == {
        "intent_timeout": 30,
        "reason_timeout": 45,
        "complete_min_confidence": 0.0,
    }

    exported = client.get(f"/projects/{project_id}/export?format=yaml")
    assert exported.status_code == 200
    assert "origin: starting point" in exported.text
    assert "goal: finish" in exported.text
    assert client.get(f"/projects/{project_id}/export?format=invalid").status_code == 400


def test_expired_intent_and_reason_leases_can_be_reclaimed(client: TestClient) -> None:
    project_id = _create_project(client)
    client.post(
        f"/projects/{project_id}/intents",
        json={"from": ["origin"], "description": "work", "creator": "worker-a", "worker": "worker-a"},
    )
    client.post(
        f"/projects/{project_id}/reason/claim",
        json={"worker": "worker-a", "trigger": "bootstrap"},
    )
    with db.get_conn() as conn:
        conn.execute(
            "UPDATE intents SET last_heartbeat_at = '2000-01-01T00:00:00Z' WHERE project_id = ?",
            (project_id,),
        )
        conn.execute(
            "UPDATE projects SET reason_last_heartbeat_at = '2000-01-01T00:00:00Z' WHERE id = ?",
            (project_id,),
        )

    response = client.post(
        f"/projects/{project_id}/intents/i001/heartbeat",
        json={"worker": "worker-b"},
    )
    assert response.status_code == 200
    assert response.json()["worker"] == "worker-b"

    response = client.post(
        f"/projects/{project_id}/reason/claim",
        json={"worker": "worker-b", "trigger": "facts:2->3"},
    )
    assert response.status_code == 200
    assert response.json()["reason"]["worker"] == "worker-b"


def test_live_reason_lease_rejects_competing_worker(client: TestClient) -> None:
    project_id = _create_project(client)
    assert client.post(
        f"/projects/{project_id}/reason/claim",
        json={"worker": "worker-a", "trigger": "bootstrap"},
    ).status_code == 200

    response = client.post(
        f"/projects/{project_id}/reason/claim",
        json={"worker": "worker-b", "trigger": "facts:2->3"},
    )

    assert response.status_code == 409
    assert "worker-a" in response.json()["detail"]


def test_project_creation_persists_disabled_bootstrap_and_exports_it(client: TestClient) -> None:
    response = client.post(
        "/projects",
        json={
            "title": "no bootstrap",
            "origin": "start",
            "goal": "finish",
            "bootstrap_enabled": False,
        },
    )

    assert response.status_code == 201
    project_id = response.json()["project"]["id"]
    assert client.get(f"/projects/{project_id}").json()["project"]["bootstrap_enabled"] is False
    assert "bootstrap_enabled: false" in client.get(f"/projects/{project_id}/export?format=yaml").text


def test_project_creation_rejects_invalid_bootstrap_enabled(client: TestClient) -> None:
    response = client.post(
        "/projects",
        json={
            "title": "invalid bootstrap",
            "origin": "start",
            "goal": "finish",
            "bootstrap_enabled": "sometimes",
        },
    )

    assert response.status_code == 422


def test_project_persists_and_returns_mcp_vars(client: TestClient) -> None:
    response = client.post(
        "/projects",
        json={
            "title": "with mcp vars",
            "origin": "start",
            "goal": "finish",
            "mcp_vars": {"sample_path": "  /samples/abc  "},
        },
    )
    assert response.status_code == 201
    # Values are stripped; returned on create and on detail fetch.
    assert response.json()["project"]["mcp_vars"] == {"sample_path": "/samples/abc"}
    project_id = response.json()["project"]["id"]
    detail = client.get(f"/projects/{project_id}").json()
    assert detail["project"]["mcp_vars"] == {"sample_path": "/samples/abc"}


def test_project_defaults_mcp_vars_to_empty(client: TestClient) -> None:
    project_id = _create_project(client)
    detail = client.get(f"/projects/{project_id}").json()
    assert detail["project"]["mcp_vars"] == {}


def test_project_rejects_reserved_and_malformed_mcp_vars(client: TestClient) -> None:
    for bad in (
        {"project_id": "nope"},            # reserved builtin
        {"project_scratch_dir": "/x"},     # reserved builtin
        {"Bad": "x"},                      # uppercase key
        {"sample path": "x"},              # space in key
        {"sample_path": ""},               # empty value
    ):
        response = client.post(
            "/projects",
            json={"title": "bad", "origin": "s", "goal": "f", "mcp_vars": bad},
        )
        assert response.status_code == 422, bad
