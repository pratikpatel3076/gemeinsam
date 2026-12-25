import json
from datetime import date

import httpx
import pytest

from app.core.config import Settings, settings
from app.models.employee import Employee
from app.models.helpdesk import HelpdeskTicket

RETIRED_MODEL = "sonnet-4-20250514"
AI_TEXT = "Answer written by the AI."
# The assistant page opens with this message and sends it as the start of the history.
GREETING = {"role": "assistant", "content": "Ask me about HR policy, leave, payroll, onboarding, or employee operations."}


def _error(status, kind):
    return httpx.Response(status, json={"type": "error", "error": {"type": kind, "message": kind}})


@pytest.fixture
def ai(monkeypatch):
    """Fake only the network, with the two Anthropic rules that matter here:
    a retired model is not found, and the first message must be from the user."""

    class FakeApi:
        down = False
        text = AI_TEXT

    api = FakeApi()
    api.sent = []

    async def fake_network(_transport, request):
        assert request.url.path == "/v1/messages", request.url
        body = json.loads(await request.aread())
        api.sent.append(body)
        if api.down:
            return _error(500, "api_error")
        if RETIRED_MODEL in body["model"]:
            return _error(404, "not_found_error")
        if body["messages"][0]["role"] != "user":
            return _error(400, "invalid_request_error")
        return httpx.Response(200, json={
            "id": "msg_test",
            "type": "message",
            "role": "assistant",
            "model": body["model"],
            "content": [{"type": "text", "text": api.text}],
            "stop_reason": "end_turn",
            "stop_sequence": None,
            "usage": {"input_tokens": 10, "output_tokens": 5},
        })

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", fake_network)
    monkeypatch.setattr(settings, "ANTHROPIC_API_KEY", "test-key")
    # Test the default model, whatever a local .env sets.
    monkeypatch.setattr(settings, "ANTHROPIC_MODEL", Settings.model_fields["ANTHROPIC_MODEL"].default)
    return api


@pytest.fixture
def ticket(db):
    employee = Employee(employee_id="HD-001", first_name="Asha", last_name="Rao", date_of_joining=date(2024, 1, 1))
    db.add(employee)
    db.flush()
    row = HelpdeskTicket(ticket_number="T-001", employee_id=employee.id, subject="Payslip", description="Missing payslip")
    db.add(row)
    db.commit()
    return row


def _post(client, headers, path, body=None):
    response = client.post(f"/api/v1/ai/{path}", headers=headers, json=body)
    assert response.status_code == 200, response.text
    return response.json()


def _ask(client, headers, history=None):
    return _post(client, headers, "assistant", {"message": "How do I apply for leave?", "history": history})


def test_assistant_answers_with_the_default_model(client, superuser_headers, ai):
    body = _ask(client, superuser_headers)
    assert body["response"] == AI_TEXT
    assert body["model"] == ai.sent[0]["model"]


def test_page_greeting_does_not_break_the_first_question(client, superuser_headers, ai):
    assert _ask(client, superuser_headers, [GREETING])["response"] == AI_TEXT


def test_follow_up_question_keeps_the_conversation(client, superuser_headers, ai):
    earlier = [{"role": "user", "content": "Hi"}, {"role": "assistant", "content": "Hello"}]
    assert _ask(client, superuser_headers, [GREETING, *earlier])["response"] == AI_TEXT
    assert ai.sent[0]["messages"] == [*earlier, {"role": "user", "content": "How do I apply for leave?"}]


@pytest.mark.parametrize("problem", ["no key", "service down", "blank reply"])
def test_canned_answer_is_not_labelled_as_ai(client, superuser_headers, ai, monkeypatch, problem):
    if problem == "no key":
        monkeypatch.setattr(settings, "ANTHROPIC_API_KEY", "")
    ai.down = problem == "service down"
    ai.text = "" if problem == "blank reply" else AI_TEXT
    body = _ask(client, superuser_headers)
    assert body["response"].startswith("Leave requests can be submitted through Leave.")
    assert body["model"] is None


def test_policy_question_is_answered_with_the_default_model(client, superuser_headers, ai):
    assert _post(client, superuser_headers, "policy-qa", {"question": "How many sick days?"}) == {"response": AI_TEXT}


def test_helpdesk_reply_from_the_ai_is_saved(client, db, superuser_headers, ai, ticket):
    body = _post(client, superuser_headers, f"helpdesk-reply/{ticket.id}")
    assert body == {"suggested_reply": AI_TEXT, "model": ai.sent[0]["model"]}
    db.refresh(ticket)
    assert ticket.ai_suggested_reply == AI_TEXT


def test_canned_helpdesk_reply_is_not_saved_as_an_ai_suggestion(client, db, superuser_headers, ai, ticket):
    ai.down = True
    body = _post(client, superuser_headers, f"helpdesk-reply/{ticket.id}")
    assert body["suggested_reply"].startswith("Thank you for reaching out regarding 'Payslip'.")
    assert body["model"] is None
    db.refresh(ticket)
    assert ticket.ai_suggested_reply is None
