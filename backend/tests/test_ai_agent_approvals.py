import json
from datetime import date
from decimal import Decimal

import httpx
import pytest

from app.ai_agents.models import AiActionApproval, AiAgent
from app.ai_agents.services.registry import AiAgentRegistryService
from app.ai_agents.tools.ai_tool_execution_service import AiToolExecutionService
from app.ai_agents.tools.ai_tool_registry_service import AiToolRegistryService
from app.ai_agents.tools.definitions import ALL_TOOL_DEFINITIONS
from app.apps.crm.models import CRMLead, CRMTask
from app.apps.project_management.models import PMSProject, PMSRisk, PMSTask
from app.core.config import settings
from app.db.init_db import init_db
from app.models.document import GeneratedDocument
from app.models.employee import Employee
from app.models.helpdesk import HelpdeskTicket
from app.models.leave import LeaveBalance, LeaveRequest, LeaveType
from app.models.user import Permission, User

APPROVAL_TOOLS = [tool for tool in ALL_TOOL_DEFINITIONS if tool.requires_approval]


def _add(db, row):
    db.add(row)
    db.commit()
    return row


def _lead(db):
    return _add(db, CRMLead(first_name="Asha", full_name="Asha Rao", status="New", lead_score=0))


def _project(db):
    return _add(db, PMSProject(name="AI Approvals", project_key="AIA"))


def _employee(db):
    return _add(
        db,
        Employee(employee_id="AI-APPROVAL-1", first_name="Ravi", last_name="Iyer", date_of_joining=date(2024, 1, 1)),
    )


def _leave_input(db, employee):
    leave_type = _add(db, LeaveType(name="AI Casual Leave", code="AICL", days_allowed=Decimal("12")))
    _add(
        db,
        LeaveBalance(employee_id=employee.id, leave_type_id=leave_type.id, year=2027, allocated=Decimal("12")),
    )
    return {
        "employee_id": employee.id,
        "leave_type": "AICL",
        "from_date": "2027-03-01",
        "to_date": "2027-03-02",
        "reason": "Family event",
    }


# Each case creates the rows its tool needs and returns:
#   the tool input, a query for the affected record, and its rows before and after approval.


def _crm_followup_task(db):
    lead = _lead(db)
    tool_input = {
        "related_entity_type": "lead",
        "related_entity_id": lead.id,
        "title": "Call Asha",
        "description": "Discuss pricing",
        "due_date": "2027-03-01T10:00:00",
        "priority": "high",
    }
    query = db.query(CRMTask.title, CRMTask.description, CRMTask.priority).filter(CRMTask.lead_id == lead.id)
    return tool_input, query, [], [("Call Asha", "Discuss pricing", "High")]


def _crm_lead_update(db):
    lead = _lead(db)
    tool_input = {"lead_id": lead.id, "proposed_status": "Qualified", "proposed_score": 80, "reason": "Budget confirmed"}
    query = db.query(CRMLead.status, CRMLead.lead_score).filter(CRMLead.id == lead.id)
    return tool_input, query, [("New", 0)], [("Qualified", 80)]


def _pms_task(db):
    project = _project(db)
    tool_input = {
        "project_id": project.id,
        "title": "Write tests",
        "description": "Cover approvals",
        "due_date": "2027-03-01",
        "priority": "high",
    }
    query = db.query(PMSTask.title, PMSTask.description, PMSTask.priority, PMSTask.due_date).filter(
        PMSTask.project_id == project.id
    )
    return tool_input, query, [], [("Write tests", "Cover approvals", "High", date(2027, 3, 1))]


def _pms_subtask(db):
    project = _project(db)
    parent = _add(db, PMSTask(project_id=project.id, title="Parent", task_key="AIA-1"))
    tool_input = {"parent_task_id": parent.id, "title": "Sub step", "description": "One part of the parent"}
    query = db.query(PMSTask.title, PMSTask.description, PMSTask.project_id).filter(PMSTask.parent_task_id == parent.id)
    return tool_input, query, [], [("Sub step", "One part of the parent", project.id)]


def _pms_risk(db):
    project = _project(db)
    tool_input = {
        "project_id": project.id,
        "risk_title": "Vendor delay",
        "risk_description": "The vendor may ship late",
        "severity": "high",
        "mitigation_plan": "Line up a second vendor",
    }
    query = db.query(PMSRisk.title, PMSRisk.description, PMSRisk.risk_score, PMSRisk.mitigation_plan).filter(
        PMSRisk.project_id == project.id
    )
    return tool_input, query, [], [("Vendor delay", "The vendor may ship late", 16, "Line up a second vendor")]


def _hrms_letter(db):
    employee = _employee(db)
    tool_input = {"employee_id": employee.id, "letter_type": "experience"}
    query = db.query(GeneratedDocument.document_type, GeneratedDocument.document_name).filter(
        GeneratedDocument.employee_id == employee.id
    )
    return tool_input, query, [], [("experience", "AI Draft - Experience")]


def _hrms_leave_request(db):
    employee = _employee(db)
    tool_input = _leave_input(db, employee)
    query = db.query(LeaveRequest.from_date, LeaveRequest.to_date, LeaveRequest.reason, LeaveRequest.status).filter(
        LeaveRequest.employee_id == employee.id
    )
    return tool_input, query, [], [(date(2027, 3, 1), date(2027, 3, 2), "Family event", "Pending")]


def _hrms_attendance_alert(db):
    employee = _employee(db)
    tool_input = {
        "employee_id": employee.id,
        "alert_type": "frequent_absence",
        "details": "Absent 5 days in March",
        "recommended_action": "Talk to the employee",
    }
    query = db.query(HelpdeskTicket.subject, HelpdeskTicket.description, HelpdeskTicket.priority).filter(
        HelpdeskTicket.employee_id == employee.id
    )
    description = "Absent 5 days in March\n\nRecommended action: Talk to the employee"
    return tool_input, query, [], [("AI Attendance Alert: Frequent Absence", description, "High")]


CASES = {
    "crm_create_followup_task_draft": _crm_followup_task,
    "crm_propose_lead_update": _crm_lead_update,
    "pms_create_task_draft": _pms_task,
    "pms_create_subtask_draft": _pms_subtask,
    "pms_create_risk_log_proposal": _pms_risk,
    "hrms_generate_letter_draft": _hrms_letter,
    "hrms_create_leave_request_proposal": _hrms_leave_request,
    "hrms_create_attendance_alert_proposal": _hrms_attendance_alert,
}


@pytest.mark.parametrize("tool", APPROVAL_TOOLS, ids=lambda tool: tool.tool_name)
def test_approving_a_proposed_action_writes_the_record(client, db, superuser_headers, tool):
    AiAgentRegistryService(db).ensure_seed_data()
    AiToolRegistryService(db).ensure_seed_data()
    tool_input, query, before, after = CASES[tool.tool_name](db)

    proposed = client.post(
        "/api/v1/ai-agents/tools/test",
        headers=superuser_headers,
        json={"agent_code": tool.allowed_agent_codes[0], "tool_name": tool.tool_name, "input": tool_input},
    )
    assert proposed.status_code == 200, proposed.text
    assert proposed.json()["success"] is True, proposed.json()
    assert query.all() == before, "proposing must not write the record"

    approved = client.post(
        f"/api/v1/ai-agents/approvals/{proposed.json()['approval_id']}/approve",
        headers=superuser_headers,
    )
    assert approved.status_code == 200, approved.text
    assert approved.json()["status"] == "approved", approved.json()["execution_result_json"]
    assert query.all() == after


# AI leave requests follow the same rule as POST /leave/apply: people apply for themselves.
# Only leave_manage may act for someone else.


@pytest.fixture
def staff(client, db):
    """Users with the default employee and HR roles. The manager's record reports to the employee."""
    init_db(db)
    AiToolRegistryService(db).ensure_seed_data()
    users = {
        name: db.query(User).filter(User.email == f"{name}@gemeinsam.example").one()
        for name in ("employee", "hr", "manager")
    }
    users["manager"].employee.reporting_manager_id = users["employee"].employee.id
    db.commit()
    return users


def _propose_leave(db, user, tool_input):
    # The chat route calls this service. /tools/test is limited to admins.
    return AiToolExecutionService(db).execute_tool(
        user=user,
        agent_code="hrms_leave_assistant",
        tool_name="hrms_create_leave_request_proposal",
        input=tool_input,
    )


def _approve(client, email, password, approval_id):
    login = client.post("/api/v1/auth/login", json={"email": email, "password": password})
    assert login.status_code == 200, login.text
    return client.post(
        f"/api/v1/ai-agents/approvals/{approval_id}/approve",
        headers={"Authorization": f"Bearer {login.json()['access_token']}"},
    )


def test_employee_cannot_propose_leave_for_their_report(db, staff):
    result = _propose_leave(db, staff["employee"], _leave_input(db, staff["manager"].employee))
    assert (result["success"], result.get("error_code")) == (False, "PERMISSION_DENIED")
    assert db.query(AiActionApproval).count() == 0


def test_employee_cannot_approve_a_waiting_leave_request_for_their_report(client, db, staff):
    report = staff["manager"].employee
    waiting = _add(
        db,
        AiActionApproval(
            user_id=staff["employee"].id,
            module="HRMS",
            action_type="hrms.create_leave_request",
            proposed_action_json={
                "tool_name": "hrms_create_leave_request_proposal",
                "input": {"proposed_action": _leave_input(db, report)},
            },
            status="pending",
        ),
    )
    response = _approve(client, "employee@gemeinsam.example", "Employee@123456", waiting.id)
    assert response.status_code == 403, response.text
    assert db.query(LeaveRequest).filter(LeaveRequest.employee_id == report.id).count() == 0


def test_employee_can_request_their_own_leave(client, db, staff):
    own = staff["employee"].employee
    result = _propose_leave(db, staff["employee"], _leave_input(db, own))
    assert result["success"] is True, result
    response = _approve(client, "employee@gemeinsam.example", "Employee@123456", result["approval_id"])
    assert response.json()["status"] == "approved", response.text
    assert db.query(LeaveRequest).filter(LeaveRequest.employee_id == own.id).count() == 1


def test_leave_manage_can_request_leave_for_someone_else(client, db, staff):
    # The default HR role has leave_manage but not leave_apply, which the tool also requires.
    staff["hr"].role.permissions.append(db.query(Permission).filter(Permission.name == "leave_apply").one())
    db.commit()
    other = staff["manager"].employee
    result = _propose_leave(db, staff["hr"], _leave_input(db, other))
    assert result["success"] is True, result
    response = _approve(client, "hr@gemeinsam.example", "HR@123456", result["approval_id"])
    assert response.json()["status"] == "approved", response.text
    assert db.query(LeaveRequest).filter(LeaveRequest.employee_id == other.id).count() == 1


def _openai_reply(finish_reason, **message):
    return {
        "id": "chatcmpl-test",
        "object": "chat.completion",
        "created": 0,
        "model": "gpt-4.1-mini",
        "choices": [{"index": 0, "finish_reason": finish_reason, "message": {"role": "assistant", **message}}],
        "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
    }


def test_chat_proposes_a_task_that_is_created_only_after_approval(client, db, superuser_headers, monkeypatch):
    AiToolRegistryService(db).ensure_seed_data()
    agent = db.query(AiAgent).filter(AiAgent.code == "pms_task_planning").one()
    project = _project(db)
    tasks = db.query(PMSTask.title, PMSTask.description).filter(PMSTask.project_id == project.id)

    arguments = json.dumps({"project_id": project.id, "title": "Write tests", "description": "Cover the chat route"})
    tool_call = {
        "id": "call_1",
        "type": "function",
        "function": {"name": "pms_create_task_draft", "arguments": arguments},
    }
    replies = [
        _openai_reply("tool_calls", content=None, tool_calls=[tool_call]),
        _openai_reply("stop", content="The task is ready for your approval."),
    ]
    sent = []

    # Only the network is faked. The real OpenAI SDK runs, so an SDK that cannot start fails this test.
    def fake_network(_transport, request):
        assert request.url.path.endswith("/chat/completions"), request.url
        sent.append(json.loads(request.read()))
        return httpx.Response(200, json=replies[len(sent) - 1])

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", fake_network)
    monkeypatch.setattr(settings, "OPENAI_API_KEY", "test-key")

    chat = client.post(
        f"/api/v1/ai-agents/{agent.id}/chat",
        headers=superuser_headers,
        json={"message": "Add a task to write tests"},
    )
    assert chat.status_code == 200, chat.text
    body = chat.json()
    assert body["success"] is True, body
    assert body["message"] == "The task is ready for your approval."
    assert "pms_create_task_draft" in [tool["function"]["name"] for tool in sent[0]["tools"]]
    assert (sent[1]["messages"][-1]["role"], sent[1]["messages"][-1]["tool_call_id"]) == ("tool", "call_1")
    assert len(body["approvals"]) == 1
    assert tasks.all() == [], "chat must not create the task before approval"

    approved = client.post(
        f"/api/v1/ai-agents/approvals/{body['approvals'][0]['approval_id']}/approve",
        headers=superuser_headers,
    )
    assert approved.json()["status"] == "approved", approved.text
    assert tasks.all() == [("Write tests", "Cover the chat route")]
