"""An ordinary employee must not read or change other people's HR records."""
import pytest

from app.db.init_db import init_db
from app.models.employee import Employee
from app.models.helpdesk import HelpdeskReply, HelpdeskTicket
from app.models.performance import AppraisalCycle, PerformanceGoal
from app.models.user import User


def _login(client, email, password):
    response = client.post("/api/v1/auth/login", json={"email": email, "password": password})
    assert response.status_code == 200, response.text
    return {"Authorization": f"Bearer {response.json()['access_token']}"}


@pytest.fixture
def people(client, db):
    init_db(db)
    return {
        "admin": _login(client, "admin@gemeinsam.example", "Admin@123456"),
        "hr": _login(client, "hr@gemeinsam.example", "HR@123456"),
        "manager": _login(client, "manager@gemeinsam.example", "Manager@123456"),
        "employee": _login(client, "employee@gemeinsam.example", "Employee@123456"),
    }


@pytest.fixture
def private_ticket(client, people):
    response = client.post(
        "/api/v1/helpdesk/tickets",
        params={"subject": "Harassment complaint", "description": "Confidential details"},
        headers=people["manager"],
    )
    assert response.status_code == 201, response.text
    return response.json()["id"]


def test_employee_cannot_list_or_read_someone_elses_ticket(client, people, private_ticket):
    own = client.post("/api/v1/helpdesk/tickets", params={"subject": "Mine", "description": "x"}, headers=people["employee"])
    listed = client.get("/api/v1/helpdesk/tickets", headers=people["employee"]).json()
    assert [t["id"] for t in listed] == [own.json()["id"]]
    assert client.get(f"/api/v1/helpdesk/tickets/{private_ticket}", headers=people["employee"]).status_code == 403


def test_employee_cannot_read_or_post_replies_on_someone_elses_ticket(client, db, people, private_ticket):
    url = f"/api/v1/helpdesk/tickets/{private_ticket}"
    assert client.post(f"{url}/reply", params={"message": "We need your address"}, headers=people["hr"]).status_code == 201
    assert client.get(f"{url}/replies", headers=people["employee"]).status_code == 403
    assert client.post(f"{url}/reply", params={"message": "fake HR reply"}, headers=people["employee"]).status_code == 403
    assert db.query(HelpdeskReply).filter(HelpdeskReply.ticket_id == private_ticket).count() == 1


def test_requester_assignee_and_helpdesk_staff_keep_access(client, db, people, private_ticket):
    url = f"/api/v1/helpdesk/tickets/{private_ticket}"
    for who in ("manager", "hr", "admin"):
        assert client.get(url, headers=people[who]).status_code == 200
        assert client.get(f"{url}/replies", headers=people[who]).status_code == 200
        assert private_ticket in [t["id"] for t in client.get("/api/v1/helpdesk/tickets", headers=people[who]).json()]
    employee_user = db.query(User).filter(User.email == "employee@gemeinsam.example").one()
    db.query(HelpdeskTicket).filter(HelpdeskTicket.id == private_ticket).update({"assigned_to": employee_user.id})
    db.commit()
    assert client.get(url, headers=people["employee"]).status_code == 200


def test_employee_cannot_change_or_read_someone_elses_goal(client, db, people):
    from datetime import date

    manager = db.query(Employee).join(User, Employee.user_id == User.id).filter(User.email == "manager@gemeinsam.example").one()
    cycle = AppraisalCycle(name="FY", cycle_type="Annual", start_date=date(2026, 4, 1), end_date=date(2027, 3, 31))
    db.add(cycle)
    db.flush()
    goal = PerformanceGoal(employee_id=manager.id, cycle_id=cycle.id, title="Ship it", status="Active")
    db.add(goal)
    db.commit()
    url = f"/api/v1/performance/goals/{goal.id}"
    assert client.put(url, json={"status": "Cancelled"}, headers=people["employee"]).status_code == 403
    db.refresh(goal)
    assert goal.status == "Active"
    assert client.get(f"{url}/check-ins", headers=people["employee"]).status_code == 403
    for who in ("manager", "hr"):
        assert client.put(url, json={"status": "Active"}, headers=people[who]).status_code == 200
        assert client.get(f"{url}/check-ins", headers=people[who]).status_code == 200


def test_requester_cannot_approve_their_own_workflow_task(client, people):
    definition = client.post(
        "/api/v1/workflow-engine/definitions",
        json={
            "name": "Expense", "module": "expense", "trigger_event": "submitted",
            "steps": [{"step_order": 1, "approver_type": "Role", "approver_value": "hr_manager"}],
        },
        headers=people["admin"],
    )
    assert definition.status_code == 201, definition.text
    instance = client.post(
        "/api/v1/workflow-engine/instances",
        json={"workflow_id": definition.json()["id"], "module": "expense", "entity_type": "claim", "entity_id": 1, "context_json": {}},
        headers=people["employee"],
    )
    assert instance.status_code == 201, instance.text
    task_id = client.get("/api/v1/workflow-engine/tasks", headers=people["hr"]).json()[0]["id"]
    url = f"/api/v1/workflow-engine/tasks/{task_id}/decision"
    assert client.put(url, json={"decision": "approve"}, headers=people["employee"]).status_code == 403
    assert client.put(url, json={"decision": "approve"}, headers=people["hr"]).status_code == 200


def test_only_crm_staff_can_search_the_user_list(client, people):
    url = "/api/v1/users/search"
    assert client.get(url, headers=people["employee"]).status_code == 403
    found = client.get(url, params={"q": "employee@"}, headers=people["admin"])
    assert [user["email"] for user in found.json()["items"]] == ["employee@gemeinsam.example"]
