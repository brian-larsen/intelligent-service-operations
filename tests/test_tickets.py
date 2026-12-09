import os
from datetime import datetime
from pathlib import Path
from uuid import uuid4

import psycopg
import pytest
from fastapi.testclient import TestClient
from psycopg import sql
from psycopg.conninfo import make_conninfo
from psycopg.rows import dict_row


@pytest.fixture
def database_url(monkeypatch):
    base_url = os.environ["TEST_DATABASE_URL"]
    schema = f"test_{uuid4().hex}"
    schema_name = sql.Identifier(schema)
    with psycopg.connect(base_url, autocommit=True) as connection:
        connection.execute(sql.SQL("CREATE SCHEMA {}").format(schema_name))
        try:
            url = make_conninfo(base_url, options=f"-c search_path={schema}")
            with psycopg.connect(url) as setup:
                setup.execute(
                    (Path(__file__).resolve().parents[1] / "db/schema.sql").read_text()
                )
            monkeypatch.setenv("DATABASE_URL", url)
            yield url
        finally:
            connection.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(schema_name))


@pytest.fixture
def client():
    from main import app

    with TestClient(app) as test_client:
        yield test_client


def test_creates_pending_ticket_and_returns_committed_details(client, database_url):
    payload = {
        "title": "Can't sign in",
        "description": "The sign-in page returns an error.\n  Try again later.",
        "category_hint": "account",
        "priority_hint": "high",
    }

    response = client.post("/tickets", json=payload)

    assert response.status_code == 201
    ticket = response.json()
    assert ticket == {
        **payload,
        "id": ticket["id"],
        "created_at": ticket["created_at"],
        "category": None,
        "priority": None,
        "status": "pending",
    }
    assert isinstance(ticket["id"], int)
    with psycopg.connect(database_url, row_factory=dict_row) as connection:
        row = connection.execute(
            "SELECT * FROM tickets WHERE id = %s", (ticket["id"],)
        ).fetchone()
    assert row is not None
    assert row == {
        **ticket,
        "created_at": datetime.fromisoformat(ticket["created_at"].replace("Z", "+00:00")),
    }


@pytest.mark.parametrize(
    "hints",
    [
        {},
        {"category_hint": None, "priority_hint": None},
        {"category_hint": "account"},
        {"priority_hint": "high"},
    ],
)
def test_accepts_independently_optional_hints(client, database_url, hints):
    response = client.post(
        "/tickets", json={"title": "Help", "description": "Please assist.", **hints}
    )

    assert response.status_code == 201
    ticket = response.json()
    expected = (hints.get("category_hint"), hints.get("priority_hint"))
    assert (ticket["category_hint"], ticket["priority_hint"]) == expected
    with psycopg.connect(database_url) as connection:
        assert connection.execute(
            "SELECT category_hint, priority_hint FROM tickets WHERE id = %s",
            (ticket["id"],),
        ).fetchone() == expected


@pytest.mark.parametrize(
    ("payload", "field"),
    [
        ({"description": "Missing title"}, "title"),
        ({"title": "Missing description"}, "description"),
        ({"title": " \t", "description": "Blank title"}, "title"),
        ({"title": "Help", "description": "\n "}, "description"),
        ({"title": 42, "description": "Wrong type"}, "title"),
        ({"title": "Help", "description": "Request", "priority_hint": []}, "priority_hint"),
        ({"title": "Help", "description": "Request", "status": "classified"}, "status"),
        ({"title": "Help", "description": "Contains \x00"}, "description"),
    ],
)
def test_invalid_ticket_returns_422_without_inserting(client, database_url, payload, field):
    response = client.post("/tickets", json=payload)

    assert response.status_code == 422
    assert ["body", field] in [error["loc"] for error in response.json()["detail"]]
    with psycopg.connect(database_url) as connection:
        assert connection.execute("SELECT count(*) FROM tickets").fetchone() == (0,)


@pytest.mark.parametrize("title", [r'"\ud800"', "NaN"])
def test_invalid_title_can_be_reported_as_json(client, title):
    response = client.post(
        "/tickets",
        content=f'{{"title":{title},"description":"Request"}}',
        headers={"Content-Type": "application/json"},
    )

    assert response.status_code == 422
    assert response.json()["detail"][0]["loc"] == ["body", "title"]


def test_unavailable_database_returns_503(client, monkeypatch):
    missing_socket_dir = f"/tmp/iso-absent-{uuid4().hex}"
    monkeypatch.setenv("DATABASE_URL", make_conninfo(host=missing_socket_dir, dbname="postgres"))

    response = client.post("/tickets", json={"title": "Help", "description": "Request"})

    assert response.status_code == 503
    assert response.json() == {"detail": "Database unavailable"}


def test_failed_commit_returns_500_without_inserting(client, database_url):
    with psycopg.connect(database_url) as connection:
        connection.execute("CREATE TABLE allowed_statuses (status text PRIMARY KEY)")
        connection.execute(
            """
            ALTER TABLE tickets ADD FOREIGN KEY (status)
            REFERENCES allowed_statuses (status) DEFERRABLE INITIALLY DEFERRED
            """
        )

    response = client.post("/tickets", json={"title": "Help", "description": "Request"})

    assert response.status_code == 500
    assert response.json() == {"detail": "Could not create ticket"}
    with psycopg.connect(database_url) as connection:
        assert connection.execute("SELECT count(*) FROM tickets").fetchone() == (0,)
