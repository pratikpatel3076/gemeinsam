import json

import httpx
import pytest

from app.core.config import settings
from app.models.recruitment import Candidate, Job

PARSED = {"full_name": "Asha Rao", "summary": "Backend engineer.", "skills": ["Python"]}


@pytest.fixture
def candidate(db, tmp_path, monkeypatch):
    """A candidate with a resume on disk, a job to score against, and a score from an earlier run."""
    monkeypatch.chdir(tmp_path)
    (tmp_path / "uploads").mkdir()
    (tmp_path / "uploads" / "resume.txt").write_text("Asha Rao, Python engineer")
    job = Job(title="Backend Engineer", description="Build Python APIs", skills_required='["Python"]')
    db.add(job)
    db.flush()
    row = Candidate(
        job_id=job.id,
        first_name="Asha",
        last_name="Rao",
        email="asha@example.com",
        resume_url="/uploads/resume.txt",
        ai_score=91,
    )
    db.add(row)
    db.commit()
    return row


def _fake_anthropic(monkeypatch, *replies):
    """Fake only the network. The real SDK runs, so an SDK that cannot start fails these tests."""
    waiting = list(replies)

    def fake_network(_transport, request):
        assert request.url.path == "/v1/messages", request.url
        status, body = waiting.pop(0)
        return httpx.Response(status, json=body)

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", fake_network)
    monkeypatch.setattr(settings, "ANTHROPIC_API_KEY", "test-key")


def _reply(data):
    return 200, {
        "id": "msg_test",
        "type": "message",
        "role": "assistant",
        "model": "test-model",
        "content": [{"type": "text", "text": json.dumps(data)}],
        "stop_reason": "end_turn",
        "stop_sequence": None,
        "usage": {"input_tokens": 10, "output_tokens": 5},
    }


REFUSED = 400, {"type": "error", "error": {"type": "invalid_request_error", "message": "bad request"}}


def _score(client, db, headers, candidate):
    response = client.post(f"/api/v1/ai/parse-resume/{candidate.id}", headers=headers)
    assert response.status_code == 200, response.text
    db.refresh(candidate)
    return response.json()["ai_score"], candidate.ai_score


def test_the_score_from_the_ai_is_saved(client, db, superuser_headers, candidate, monkeypatch):
    _fake_anthropic(monkeypatch, _reply(PARSED), _reply({"score": 87, "reasoning": "Strong match"}))
    returned, saved = _score(client, db, superuser_headers, candidate)
    assert (float(returned), saved) == (87, 87)
    assert candidate.ai_summary == "Backend engineer."


def test_a_failed_ai_call_saves_no_score(client, db, superuser_headers, candidate, monkeypatch):
    _fake_anthropic(monkeypatch, _reply(PARSED), REFUSED)
    assert _score(client, db, superuser_headers, candidate) == (None, None)


def test_a_reply_without_a_score_saves_no_score(client, db, superuser_headers, candidate, monkeypatch):
    _fake_anthropic(monkeypatch, _reply(PARSED), _reply({"reasoning": "Not enough detail"}))
    assert _score(client, db, superuser_headers, candidate) == (None, None)


def test_no_api_key_saves_no_score(client, db, superuser_headers, candidate, monkeypatch):
    monkeypatch.setattr(settings, "ANTHROPIC_API_KEY", "")
    assert _score(client, db, superuser_headers, candidate) == (None, None)
