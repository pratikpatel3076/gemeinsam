"""Lists that sort on an optional column must also work on MySQL.

MySQL has no NULLS FIRST / NULLS LAST. SQLite accepts both, so these queries
passed the suite while failing with a 500 in production.
"""

from datetime import date, datetime

import pytest
from sqlalchemy import event
from sqlalchemy.dialects import mysql

from app.ai_agents.adapters.pms_ai_adapter import PmsAiAdapter
from app.ai_agents.models import AiConversation
from app.apps.project_management.models import PMSMilestone, PMSProject, PMSTask
from app.models.company import Company, Position
from app.models.document import CompanyPolicy
from app.models.employee import Employee
from app.models.helpdesk import HelpdeskKnowledgeArticle
from app.models.lms import LearningCertification
from app.models.user import User

JAN, FEB, MAR = (datetime(2027, month, 1) for month in (1, 2, 3))


def _add(db, *rows):
    db.add_all(rows)
    db.commit()
    return rows[0]


def _admin(db):
    return db.query(User).filter(User.email == "testadmin@test.com").one()


def _get(client, headers, path, key="title"):
    response = client.get(f"/api/v1{path}", headers=headers)
    assert response.status_code == 200, response.text
    return [row[key] for row in response.json()]


# Each case adds rows in an order that is wrong on purpose, then returns the
# names in the order the list gives them.


def _certifications(client, db, headers):
    employee = _add(
        db, Employee(employee_id="SORT-1", first_name="Asha", last_name="Rao", date_of_joining=date(2024, 1, 1))
    )
    _add(
        db,
        LearningCertification(employee_id=employee.id, title="never expires"),
        LearningCertification(employee_id=employee.id, title="expires second", expires_on=date(2027, 2, 1)),
        LearningCertification(employee_id=employee.id, title="expires first", expires_on=date(2027, 1, 1)),
    )
    return _get(client, headers, f"/lms/certifications?employee_id={employee.id}")


def _recently_edited(model, **required):
    return (
        model(title="never edited, older", created_at=JAN, updated_at=None, **required),
        model(title="never edited, newer", created_at=MAR, updated_at=None, **required),
        model(title="edited first", created_at=JAN, updated_at=JAN, **required),
        model(title="edited last", created_at=JAN, updated_at=FEB, **required),
    )


def _policies(client, db, headers):
    db.query(CompanyPolicy).delete()
    _add(db, *_recently_edited(CompanyPolicy))
    return _get(client, headers, "/documents/policies")


def _knowledge_articles(client, db, headers):
    db.query(HelpdeskKnowledgeArticle).delete()
    _add(db, *_recently_edited(HelpdeskKnowledgeArticle, body="Text", is_published=True))
    return _get(client, headers, "/helpdesk/knowledge")


def _ai_conversations(client, db, headers):
    _add(db, *_recently_edited(AiConversation, module="HRMS", user_id=_admin(db).id))
    return _get(client, headers, "/ai-agents/conversations")


def _org_chart(client, db, headers):
    db.query(Position).delete()
    company = _add(db, Company(name="Sort Corp"))
    head = _add(db, Position(position_code="Z-1", title="head", company_id=company.id))
    _add(
        db,
        Position(position_code="B-1", title="second report", company_id=company.id, manager_position_id=head.id),
        Position(position_code="A-1", title="first report", company_id=company.id, manager_position_id=head.id),
    )
    return _get(client, headers, "/company/org-chart")


def _ai_project_tasks(client, db, headers):
    project = _add(db, PMSProject(name="Sort", project_key="SORT"))
    _add(
        db,
        PMSTask(project_id=project.id, task_key="S-1", title="unranked, older", created_at=JAN),
        PMSTask(project_id=project.id, task_key="S-2", title="unranked, newer", created_at=FEB),
        PMSTask(project_id=project.id, task_key="S-3", title="ranked second", rank=2, created_at=JAN),
        PMSTask(project_id=project.id, task_key="S-4", title="ranked first", rank=1, created_at=JAN),
    )
    result = PmsAiAdapter(db).get_project_tasks(_admin(db), {"project_id": project.id})
    return [task["title"] for task in result["tasks"]]


def _ai_project_milestones(client, db, headers):
    project = _add(db, PMSProject(name="Sort", project_key="SORT"))
    _add(
        db,
        PMSMilestone(project_id=project.id, name="no due date"),
        PMSMilestone(project_id=project.id, name="due second", due_date=date(2027, 2, 1)),
        PMSMilestone(project_id=project.id, name="due first", due_date=date(2027, 1, 1)),
    )
    result = PmsAiAdapter(db).get_milestones(_admin(db), {"project_id": project.id})
    return [milestone["name"] for milestone in result["milestones"]]


EDITED_FIRST = ["edited last", "edited first", "never edited, newer", "never edited, older"]


@pytest.mark.parametrize(
    ("list_names", "expected"),
    [
        (_certifications, ["expires first", "expires second", "never expires"]),
        (_policies, EDITED_FIRST),
        (_knowledge_articles, EDITED_FIRST),
        (_ai_conversations, EDITED_FIRST),
        (_org_chart, ["head", "first report", "second report"]),
        (_ai_project_tasks, ["ranked first", "ranked second", "unranked, newer", "unranked, older"]),
        (_ai_project_milestones, ["due first", "due second", "no due date"]),
    ],
)
def test_empty_values_sort_correctly_with_sql_mysql_accepts(client, db, superuser_headers, list_names, expected):
    mysql_queries = []

    @event.listens_for(db, "do_orm_execute")
    def record(state):
        mysql_queries.append(str(state.statement.compile(dialect=mysql.dialect())))

    assert list_names(client, db, superuser_headers) == expected
    assert mysql_queries
    assert [query for query in mysql_queries if "NULLS " in query.upper()] == []
