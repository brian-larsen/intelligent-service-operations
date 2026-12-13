import json
import os
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from time import monotonic, sleep
from uuid import uuid4

import psycopg
import pytest
from fastapi.testclient import TestClient
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict, make_conninfo
from psycopg.rows import dict_row


@pytest.fixture
def database_url(monkeypatch):
    base_url = os.environ["TEST_DATABASE_URL"]
    schema = f"test_{uuid4().hex}"
    schema_name = sql.Identifier(schema)
    with psycopg.connect(base_url, autocommit=True) as connection:
        connection.execute(sql.SQL("CREATE SCHEMA {}").format(schema_name))
        try:
            url = make_conninfo(
                base_url, options=f"-c search_path={schema}", application_name=schema
            )
            with psycopg.connect(url) as setup:
                setup.execute(
                    (Path(__file__).resolve().parents[1] / "db/schema.sql").read_text()
                )
            monkeypatch.setenv("DATABASE_URL", url)
            yield url
        finally:
            connection.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(schema_name))


@pytest.fixture
def client(request, monkeypatch):
    if "database_url" in request.fixturenames:
        request.getfixturevalue("database_url")
    else:
        monkeypatch.delenv("DATABASE_URL", raising=False)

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
        **{field: row[field] for field in ("status", "category", "priority")},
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
    assert ["body", field] in [error["loc"] for error in assert_error(response, 422, "VALIDATION_ERROR")["details"]]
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
    assert assert_error(response, 422, "VALIDATION_ERROR")["details"][0]["loc"] == ["body", "title"]


def test_unavailable_database_returns_503(client, monkeypatch):
    missing_socket_dir = f"/tmp/iso-absent-{uuid4().hex}"
    monkeypatch.setenv("DATABASE_URL", make_conninfo(host=missing_socket_dir, dbname="postgres"))

    response = client.post("/tickets", json={"title": "Help", "description": "Request"})

    assert response.status_code == 503
    assert_error(response, 503, "DATABASE_UNAVAILABLE")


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
    assert_error(response, 500, "INTERNAL_ERROR")
    assert "allowed_statuses" not in response.text
    with psycopg.connect(database_url) as connection:
        assert connection.execute("SELECT count(*) FROM tickets").fetchone() == (0,)


def wait_for_classification(client, ticket_id):
    deadline = monotonic() + 5
    while True:
        response = client.get(f"/tickets/{ticket_id}")
        assert response.status_code == 200
        ticket = response.json()
        if ticket["status"] != "pending" or monotonic() >= deadline:
            return ticket
        sleep(0.02)


def test_worker_classifies_committed_ticket(client, database_url, caplog):
    caplog.set_level("INFO")
    title = "Order checkout fails for all customers"
    description = "Confidential storefront details."
    response = client.post("/tickets", json={"title": title, "description": description})
    assert response.status_code == 201
    created = response.json()
    assert (created["status"], created["category"], created["priority"]) == (
        "pending", None, None
    )

    ticket = wait_for_classification(client, created["id"])
    assert (ticket["status"], ticket["category"], ticket["priority"]) == (
        "classified", "bug", "urgent"
    )
    deadline = monotonic() + 5
    while '"trigger": "worker"' not in caplog.text and monotonic() < deadline:
        sleep(0.02)
    assert f'"ticket_id": {ticket["id"]}' in caplog.text
    assert '"trigger": "worker"' in caplog.text
    assert '"category_source": "rule:checkout fails"' in caplog.text
    assert '"priority_source": "rule:all customers"' in caplog.text
    assert title not in caplog.text
    assert description not in caplog.text


@pytest.mark.parametrize(
    ("title", "description", "hints", "expected"),
    [
        ("Password reset", "ADMINISTRATOR  INVITATION for all agents and all customers.",
         {"category_hint": "billing", "priority_hint": "low"}, ("security", "urgent")),
        ("Refund", "A duplicate payment.",
         {"priority_hint": " HIGH "}, ("billing", "high")),
        ("Help", "This affects all agents.",
         {"category_hint": "integration"}, ("integration", "high")),
        ("Webhookish", "Refundable for small customers.",
         {"category_hint": "unknown"}, ("other", "normal")),
        ("Dark mode", "Please add it.", {}, ("feature request", "normal")),
    ],
)
def test_classification_rules_and_fallbacks(client, database_url, title, description,
                                            hints, expected):
    created = client.post("/tickets", json={
        "title": title, "description": description, **hints
    }).json()
    ticket = wait_for_classification(client, created["id"])
    assert (ticket["category"], ticket["priority"]) == expected


def test_worker_recovers_pending_row_after_restart(database_url):
    from main import app

    with TestClient(app):
        pass
    with psycopg.connect(database_url) as connection:
        connection.execute(
            "INSERT INTO tickets (id, title, description) VALUES (1, 'Webhook', 'Help')"
        )
    with psycopg.connect(database_url) as connection:
        connection.execute(
            "UPDATE tickets SET status = 'classified', category = 'other', priority = 'low'"
        )
        connection.rollback()

    with TestClient(app) as restarted:
        ticket = wait_for_classification(restarted, 1)
        assert (ticket["category"], ticket["priority"]) == ("integration", "normal")


def set_classification_failure(database_url, enabled):
    with psycopg.connect(database_url) as connection:
        if enabled:
            connection.execute(
                """
                ALTER TABLE tickets ADD CONSTRAINT reject_classification
                CHECK (status <> 'classified' OR category = 'security') NOT VALID
                """
            )
        else:
            connection.execute("ALTER TABLE tickets DROP CONSTRAINT reject_classification")


def test_failed_classification_requires_manual_retry(client, database_url, caplog):
    caplog.set_level("INFO")
    set_classification_failure(database_url, True)
    created = client.post("/tickets", json={"title": "Refund", "description": "Help"}).json()
    path = f'/tickets/{created["id"]}'
    failed = wait_for_classification(client, created["id"])
    assert (failed["status"], failed["category"], failed["priority"]) == (
        "classification_failed", None, None
    )

    set_classification_failure(database_url, False)
    with psycopg.connect(database_url) as connection:
        connection.execute(
            "INSERT INTO tickets (id, title, description) VALUES (100, 'Help', 'Control')"
        )
    assert wait_for_classification(client, 100)["status"] == "classified"
    assert client.get(path).json() == failed
    response = client.post(f"{path}/classify")
    assert response.status_code == 200
    assert (response.json()["category"], response.json()["priority"]) == ("billing", "normal")
    assert client.get(path).json() == response.json()
    assert '"outcome": "classification_failed"' in caplog.text
    assert '"trigger": "manual"' in caplog.text


def test_force_reclassifies_and_preserves_last_result_on_failure(client, database_url, caplog):
    caplog.set_level("INFO")
    with psycopg.connect(database_url) as connection:
        connection.execute(
            """
            INSERT INTO tickets (id, title, description, status, category, priority)
            VALUES (1, 'Refund', 'Help', 'classified', 'other', 'low')
            """
        )

    stored = client.get("/tickets/1").json()
    assert client.post("/tickets/1/classify").json() == stored
    assert "ticket.classification" not in caplog.text

    updated = client.post("/tickets/1/classify?force=true")
    assert updated.status_code == 200
    assert (updated.json()["category"], updated.json()["priority"]) == ("billing", "normal")
    assert '"previous_category": "other"' in caplog.text
    assert '"previous_priority": "low"' in caplog.text

    caplog.clear()
    set_classification_failure(database_url, True)
    assert_error(client.post("/tickets/1/classify?force=true"), 500, "CLASSIFICATION_FAILED")
    assert client.get("/tickets/1").json() == updated.json()
    assert '"trigger": "forced"' in caplog.text
    assert '"outcome": "classification_failed"' in caplog.text
    assert '"previous_category": "billing"' in caplog.text


def wait_for_blocked_connections(connection, application_name, count):
    deadline = monotonic() + 3
    while monotonic() < deadline:
        row = connection.execute(
            """
            SELECT count(*) FROM pg_stat_activity
            WHERE application_name = %s AND wait_event_type = 'Lock'
            """,
            (application_name,),
        ).fetchone()
        if row == (count,):
            return
        sleep(0.01)
    pytest.fail(f"Expected {count} connections to block on PostgreSQL locks")


def test_worker_and_manual_request_share_one_initial_decision(database_url, caplog):
    from main import app

    caplog.set_level("INFO")
    application_name = conninfo_to_dict(database_url)["application_name"]
    with psycopg.connect(database_url, autocommit=True) as connection:
        # Pause a Classification write while the competing HTTP request arrives.
        connection.execute(
            """
            CREATE FUNCTION pause_classification() RETURNS trigger LANGUAGE plpgsql AS $$
            BEGIN
                PERFORM pg_advisory_xact_lock(1, TG_RELID::integer);
                RETURN NEW;
            END
            $$;
            CREATE TRIGGER pause_classification BEFORE UPDATE ON tickets
                FOR EACH ROW EXECUTE FUNCTION pause_classification();
            """
        )
        lock_sql = "(1, 'tickets'::regclass::integer)"
        with TestClient(app) as client, ThreadPoolExecutor() as requests:
            connection.execute(f"SELECT pg_advisory_lock{lock_sql}")
            try:
                connection.execute(
                    "INSERT INTO tickets (id, title, description) VALUES (1, 'Blank screen', 'Help')"
                )
                wait_for_blocked_connections(connection, application_name, 1)
                manual = requests.submit(client.post, "/tickets/1/classify")
                wait_for_blocked_connections(connection, application_name, 2)
            finally:
                connection.execute(f"SELECT pg_advisory_unlock{lock_sql}")
            response = manual.result(timeout=5)
            assert response.status_code == 200
            assert response.json() == client.get("/tickets/1").json()
            assert (response.json()["category"], response.json()["priority"]) == (
                "bug", "normal"
            )

    decisions = [record for record in caplog.records
                 if record.name == "tickets" and json.loads(record.getMessage())["event"] == "ticket.classification"]
    assert len(decisions) == 1
    assert '"outcome": "classified"' in decisions[0].getMessage()


def test_missing_ticket_returns_404(client, database_url):
    assert_error(client.get("/tickets/1"), 404, "TICKET_NOT_FOUND")
    assert_error(client.post("/tickets/1/classify"), 404, "TICKET_NOT_FOUND")


def assert_error(response, status, code):
    assert response.status_code == status
    error = response.json()["error"]
    assert error["code"] == code
    assert error["message"]
    assert error["trace_id"] == response.headers["x-trace-id"]
    assert len(error["trace_id"]) == 32
    return error


def test_health_tracks_database_access(client, database_url, monkeypatch):
    assert client.get("/health/ready").status_code == 200
    monkeypatch.setenv("DATABASE_URL", "host=/tmp/iso-missing")
    assert_error(client.get("/health/ready"), 503, "DATABASE_UNAVAILABLE")
    assert client.get("/health/live").status_code == 200


def test_request_and_worker_correlation(client, database_url, caplog):
    client.get("/health/live")
    client.get("/health/ready")
    invalid = client.get("/tickets/private-path?secret=private-query",
                         headers={"Authorization": "private-token"})
    assert_error(invalid, 422, "VALIDATION_ERROR")
    bad_force = client.post("/tickets/42/classify?force=private-force")
    assert_error(bad_force, 422, "VALIDATION_ERROR")
    created = client.post("/tickets", json={"title": "private-title", "description": "private-body"})
    ticket_id = created.json()["id"]
    wait_for_classification(client, ticket_id)
    events = [json.loads(r.getMessage()) for r in caplog.records if r.name == "tickets"]
    requests = [e for e in events if e["event"] == "http.request.completed"]
    assert requests[0]["route"] == "/tickets/{ticket_id}"
    assert requests[0]["trace_id"] == invalid.headers["x-trace-id"]
    assert requests[1]["ticket_id"] == 42
    creation, = [e for e in requests if e["trace_id"] == created.headers["x-trace-id"]]
    decision, = [e for e in events if e["event"] == "ticket.classification"]
    assert decision["ticket_id"] == creation["ticket_id"] == ticket_id
    assert int(decision["trace_id"], 16) and decision["trace_id"] != creation["trace_id"]
    assert creation["duration_ms"] >= 0 and creation["status_code"] == 201
    assert "private-" not in json.dumps(events)


def test_optional_export(database_url):
    import subprocess
    import sys
    from http.server import BaseHTTPRequestHandler, HTTPServer
    from threading import Thread
    from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import ExportTraceServiceRequest

    payloads = []

    class Receiver(BaseHTTPRequestHandler):
        def do_POST(self):
            payloads.append(self.rfile.read(int(self.headers["Content-Length"])))
            self.send_response(200)
            self.end_headers()

    with HTTPServer(("127.0.0.1", 0), Receiver) as server:
        endpoint = f"http://127.0.0.1:{server.server_port}"
        thread = Thread(target=server.serve_forever)
        thread.start()
        try:
            subprocess.run([sys.executable, "-c", """
from fastapi.testclient import TestClient
from main import app
from time import monotonic, sleep
import os
with TestClient(app) as client:
    client.get('/health/ready')
    client.get('/tickets/private-path?q=private-query', headers={'Authorization':'private-header'})
    r = client.post('/tickets', json={'title':'private-title','description':'private-body'})
    assert r.status_code == 201
    deadline = monotonic() + 5
    while client.get('/tickets/' + str(r.json()['id'])).json()['status'] != 'classified':
        assert monotonic() < deadline
        sleep(0.05)
# Exercise the failed probe after stopping the worker.
client = TestClient(app)
os.environ['DATABASE_URL'] = 'host=/tmp/iso-missing'
assert client.get('/health/ready').status_code == 503
"""], check=True, timeout=20, env=dict(os.environ, OTEL_EXPORTER_OTLP_ENDPOINT=endpoint))
        finally:
            server.shutdown()
            thread.join()
    assert payloads and b"private-" not in b"".join(payloads)
    spans = [span for data in payloads
             for resource in ExportTraceServiceRequest.FromString(data).resource_spans
             for scope in resource.scope_spans for span in scope.spans]
    names = [s.name for s in spans]
    assert names.count("GET /health/ready") == names.count("ticket.process") == 1
    assert {"POST /tickets", "ticket.create", "ticket.classify"} <= set(names)
    assert any(s.name.startswith("INSERT") for s in spans)
    traces = {s.name: s.trace_id for s in spans}
    assert traces["POST /tickets"] == traces["ticket.create"] != traces["ticket.process"]
    assert traces["ticket.process"] == traces["ticket.classify"]


def test_worker_classifies_direct_inserts_without_decoding_creation_time(database_url):
    from main import app

    with psycopg.connect(database_url) as connection:
        connection.execute("""
            INSERT INTO tickets (id, title, description, created_at) VALUES
              (1, 'Refund', 'Help', 'infinity'), (2, 'Webhook', 'Help', now())
        """)
    with TestClient(app) as client:
        assert wait_for_classification(client, 2)["status"] == "classified"
    with psycopg.connect(database_url) as connection:
        assert connection.execute("SELECT category FROM tickets WHERE id=1").fetchone() == ("billing",)


def test_classification_options_publish_supported_values_only(client):
    response = client.get("/classification-options")
    assert response.status_code == 200
    assert response.json() == {
        "categories": [
            "security", "account access", "billing", "integration", "bug", "feature request", "other"
        ],
        "priorities": ["urgent", "high", "normal", "low"],
    }
