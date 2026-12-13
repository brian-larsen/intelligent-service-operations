from asyncio import to_thread
from contextlib import asynccontextmanager
from datetime import datetime
import logging
from os import environ
from pathlib import Path
from re import IGNORECASE, compile, escape
from threading import Event, Thread
from typing import Annotated, Literal, Optional, Union

import psycopg
from fastapi import FastAPI, HTTPException, Request, Response, status
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from opentelemetry import trace
from opentelemetry.instrumentation.psycopg import PsycopgInstrumentor
from starlette.exceptions import HTTPException as HTTPError
from psycopg.rows import dict_row
from pydantic import BaseModel, ConfigDict, StringConstraints, ValidationError, field_validator


from telemetry import capture, database_unavailable, event, failure, internal_error, observe, provider, tracer

TicketText = Annotated[str, StringConstraints(pattern=r"^[^\x00]*$")]


class TicketCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: TicketText
    description: TicketText
    category_hint: Optional[TicketText] = None
    priority_hint: Optional[TicketText] = None

    @field_validator("title", "description")
    @classmethod
    def require_nonblank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("Must be nonblank")
        return value


class ClassificationInput(BaseModel):
    id: int
    title: str
    description: str
    category_hint: Optional[str]
    priority_hint: Optional[str]
    category: Optional[str]
    priority: Optional[str]
    status: Literal["pending", "classified", "classification_failed"]


class Ticket(ClassificationInput):
    created_at: datetime


class CreatedTicket(Ticket):
    status: Literal["pending"]


def connect():
    connection = psycopg.connect(
        environ["DATABASE_URL"], connect_timeout=5, row_factory=dict_row
    )
    return PsycopgInstrumentor.instrument_connection(connection, tracer_provider=provider)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    stop = Event()
    worker = Thread(target=classify_pending_tickets, args=(stop,))
    worker.start()
    try:
        yield
    finally:
        stop.set()
        await to_thread(worker.join)


class FieldError(BaseModel):
    loc: list[Union[str, int]]
    msg: str
    type: str


class ErrorBody(BaseModel):
    code: str
    message: str
    trace_id: str
    details: Optional[list[FieldError]] = None


class ErrorResponse(BaseModel):
    error: ErrorBody


app = FastAPI(lifespan=lifespan, responses={
    500: {"model": ErrorResponse, "description": "INTERNAL_ERROR or CLASSIFICATION_FAILED"},
    503: {"model": ErrorResponse, "description": "DATABASE_UNAVAILABLE"},
})
ticket_errors: dict[Union[int, str], dict] = {
    422: {"model": ErrorResponse, "description": "VALIDATION_ERROR"},
    404: {"model": ErrorResponse, "description": "TICKET_NOT_FOUND"},
}

app.middleware("http")(observe)


@app.get("/health/live")
def live():
    return {"status": "live"}


@app.get("/health/ready")
def ready(request: Request):
    try:
        with connect() as connection:
            connection.execute("SELECT 1")
    except (psycopg.Error, KeyError) as error:
        request.state.error_type = type(error).__name__
        return database_unavailable()
    return {"status": "ready"}


@app.exception_handler(HTTPError)
async def http_error(request: Request, error: HTTPError):
    if error.__cause__:
        request.state.error_type = type(error.__cause__).__name__
    if error.status_code == 503:
        return database_unavailable()
    if error.status_code == 404 and "ticket_id" in request.path_params:
        return failure(404, "TICKET_NOT_FOUND", "Ticket not found")
    if isinstance(error.__cause__, ClassificationFailed):
        return failure(500, "CLASSIFICATION_FAILED", "Ticket classification failed")
    if error.status_code >= 500:
        return internal_error()
    return failure(error.status_code, "HTTP_ERROR", "Request failed")


@app.exception_handler(RequestValidationError)
async def invalid_request(_request: Request, error: RequestValidationError) -> Response:
    # Rejected inputs can contain values that cannot be serialized as JSON.
    detail = [
        {"loc": item["loc"], "msg": item["msg"], "type": item["type"]}
        for item in error.errors()
    ]
    return failure(422, "VALIDATION_ERROR", "Invalid request", details=detail)


@app.post("/tickets", status_code=status.HTTP_201_CREATED, responses={422: ticket_errors[422]})
@tracer.start_as_current_span("ticket.create", record_exception=False)
def create_ticket(ticket: TicketCreate, request: Request) -> CreatedTicket:
    try:
        with connect() as connection:
            row = connection.execute(
                """
                INSERT INTO tickets (title, description, category_hint, priority_hint)
                VALUES (%(title)s, %(description)s, %(category_hint)s, %(priority_hint)s)
                RETURNING id, title, description, category_hint, priority_hint,
                          category, priority, status, created_at
                """,
                ticket.model_dump(),
            ).fetchone()
            created_ticket = CreatedTicket.model_validate(row)
    except (psycopg.Error, KeyError, ValidationError) as error:
        raise ticket_database_error(error, "Could not create ticket") from error
    request.state.ticket_id = created_ticket.id
    return created_ticket


@app.get("/tickets/{ticket_id}", responses=ticket_errors)
def read_ticket(ticket_id: int, request: Request) -> Ticket:
    request.state.ticket_id = ticket_id
    try:
        with connect() as connection:
            row = connection.execute(
                "SELECT * FROM tickets WHERE id = %s", (ticket_id,)
            ).fetchone()
    except (psycopg.Error, KeyError) as error:
        raise ticket_database_error(error, "Could not read ticket") from error
    if row is None:
        raise HTTPException(404, "Ticket not found")
    return Ticket.model_validate(row)


CATEGORY_RULES = (
    ("security", ("administrator invitation",)),
    ("account access", ("password reset", "sign-in codes", "remove access")),
    ("billing", ("charged twice", "refund", "billing address")),
    ("integration", ("webhook",)),
    ("bug", ("blank screen", "checkout fails", "export is missing rows", "app closes")),
    ("feature request", ("dark mode",)),
    ("other", ()),
)
PRIORITY_RULES = (
    ("urgent", ("all customers",)),
    ("high", ("all agents",)),
    ("normal", ()),
    ("low", ()),
)


class ClassificationRules:
    def __init__(self, rules: tuple[tuple[str, tuple[str, ...]], ...], default: str):
        self.default = default
        self.values = {value for value, _ in rules}
        self.matchers = []
        for value, phrases in rules:
            for phrase in phrases:
                words = r"\s+".join(map(escape, phrase.split()))
                pattern = compile(rf"(?<!\w){words}(?!\w)", IGNORECASE)
                self.matchers.append((value, phrase, pattern))

    def choose(self, hint: Optional[str], texts: tuple[str, str]) -> tuple[str, str]:
        for value, phrase, pattern in self.matchers:
            if any(pattern.search(text) for text in texts):
                return value, f"rule:{phrase}"
        if hint is not None:
            normalized = hint.strip().casefold()
            if normalized in self.values:
                return normalized, "hint"
        return self.default, "default"


CATEGORY_CLASSIFICATION = ClassificationRules(CATEGORY_RULES, "other")
PRIORITY_CLASSIFICATION = ClassificationRules(PRIORITY_RULES, "normal")


class ClassificationFailed(Exception):
    pass


@tracer.start_as_current_span("ticket.classify", record_exception=False)
def classify_ticket(ticket_id: Optional[int], force: bool = False) -> Optional[ClassificationInput]:
    failed = False
    decision: dict[str, object] = {}
    trigger = "forced" if force else ("worker" if ticket_id is None else "manual")
    try:
        with connect() as connection:
            if ticket_id is None:
                connection.execute("SET LOCAL statement_timeout = '5s'")
                row = connection.execute(
                    """
                    SELECT id, title, description, category_hint, priority_hint, category, priority, status
                    FROM tickets WHERE status = 'pending'
                    ORDER BY id LIMIT 1 FOR UPDATE SKIP LOCKED
                    """
                ).fetchone()
            else:
                row = connection.execute(
                    "SELECT * FROM tickets WHERE id = %s FOR UPDATE", (ticket_id,)
                ).fetchone()
            if row is None:
                return None

            ticket = (ClassificationInput if ticket_id is None else Ticket).model_validate(row)
            previously_classified = ticket.status == "classified"
            if previously_classified and not force:
                return ticket

            decision.update(ticket_id=ticket.id, trigger=trigger)
            if force:
                decision.update(previous_category=ticket.category, previous_priority=ticket.priority)
            try:
                with connection.transaction():
                    texts = (ticket.title, ticket.description)
                    category, category_source = CATEGORY_CLASSIFICATION.choose(
                        ticket.category_hint, texts
                    )
                    priority, priority_source = PRIORITY_CLASSIFICATION.choose(
                        ticket.priority_hint, texts
                    )
                    decision.update(category_source=category_source, priority_source=priority_source)
                    cursor = connection.execute(
                        """
                        UPDATE tickets SET category = %s, priority = %s, status = 'classified'
                        WHERE id = %s RETURNING *
                        """,
                        (category, priority, ticket.id),
                    )
                    if ticket_id is not None:
                        ticket = Ticket.model_validate(cursor.fetchone())
                    # Check deferred constraints while the changes can still be rolled back
                    # to the savepoint without releasing the Ticket lock.
                    connection.execute("SET CONSTRAINTS ALL IMMEDIATE")
            except Exception as error:
                failed = True
                if not previously_classified:
                    connection.execute(
                        "UPDATE tickets SET status = 'classification_failed' WHERE id = %s",
                        (ticket.id,),
                    )
                decision.update(outcome="classification_failed", error_type=type(error).__name__)
            else:
                decision.update(outcome="classified", category=category, priority=priority)
    except psycopg.Error as error:
        if decision:
            decision.pop("category", None)
            decision.pop("priority", None)
            decision.update(outcome="transaction_failed", error_type=type(error).__name__)
            event("ticket.classification", logging.WARNING, **decision)
        raise

    if failed:
        event("ticket.classification", logging.WARNING, **decision)
        raise ClassificationFailed
    event("ticket.classification", logging.INFO, **decision)
    return ticket


def classify_pending_tickets(stop: Event) -> None:
    while not stop.is_set():
        if "DATABASE_URL" in environ:
            with capture() as suppress:
                with tracer.start_as_current_span("ticket.process") as span:
                    try:
                        ticket = classify_ticket(None)
                    except ClassificationFailed:
                        span.set_status(trace.StatusCode.ERROR)
                        continue
                    except psycopg.Error as error:
                        span.set_status(trace.StatusCode.ERROR)
                        event("worker.database_error", logging.WARNING, error_type=type(error).__name__)
                    else:
                        if ticket is not None:
                            span.set_attribute("ticket.id", ticket.id)
                            continue
                        suppress()
        stop.wait(0.25)


@app.post("/tickets/{ticket_id}/classify", responses=ticket_errors)
def classify_ticket_on_demand(ticket_id: int, request: Request, force: bool = False) -> Ticket:
    request.state.ticket_id = ticket_id
    try:
        ticket = classify_ticket(ticket_id, force)
    except ClassificationFailed as error:
        raise HTTPException(500, "Ticket classification failed") from error
    except (psycopg.Error, KeyError) as error:
        raise ticket_database_error(error, "Could not classify ticket") from error
    if ticket is None:
        raise HTTPException(404, "Ticket not found")
    assert isinstance(ticket, Ticket)
    return ticket


def ticket_database_error(error: Exception, detail: str) -> HTTPException:
    if isinstance(error, KeyError):
        return HTTPException(503, "Database unavailable")
    if isinstance(error, psycopg.OperationalError) and (
        error.sqlstate is None
        or error.sqlstate.startswith("08")
        or error.sqlstate in {"57P01", "57P02", "57P03", "53300"}
    ):
        return HTTPException(503, "Database unavailable")
    return HTTPException(500, detail)


@app.get("/classification-options")
def classification_options() -> dict[str, list[str]]:
    return {
        "categories": [value for value, _ in CATEGORY_RULES],
        "priorities": [value for value, _ in PRIORITY_RULES],
    }


STATIC = Path(__file__).parent / "static"
app.mount("/static", StaticFiles(directory=STATIC), name="static")


@app.get("/", include_in_schema=False)
def landing_page() -> FileResponse:
    return FileResponse(STATIC / "index.html")
