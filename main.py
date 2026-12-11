from asyncio import to_thread
from contextlib import asynccontextmanager
from datetime import datetime
from json import dumps
from logging import getLogger
from os import environ
from re import IGNORECASE, compile, escape
from threading import Event, Thread
from typing import Annotated, Literal, Optional

import psycopg
from fastapi import FastAPI, HTTPException, Request, Response, status
from fastapi.exceptions import RequestValidationError
from psycopg.rows import dict_row
from pydantic import BaseModel, ConfigDict, StringConstraints, ValidationError, field_validator

logger = getLogger("uvicorn.error.tickets")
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


class Ticket(BaseModel):
    id: int
    title: str
    description: str
    category_hint: Optional[str]
    priority_hint: Optional[str]
    category: Optional[str]
    priority: Optional[str]
    status: Literal["pending", "classified", "classification_failed"]
    created_at: datetime


class CreatedTicket(Ticket):
    status: Literal["pending"]


def connect():
    return psycopg.connect(
        environ["DATABASE_URL"], connect_timeout=5, row_factory=dict_row
    )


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


app = FastAPI(lifespan=lifespan)


@app.exception_handler(RequestValidationError)
async def invalid_request(_request: Request, error: RequestValidationError) -> Response:
    # Rejected inputs can contain values that cannot be serialized as JSON.
    detail = [
        {"loc": item["loc"], "msg": item["msg"], "type": item["type"]}
        for item in error.errors()
    ]
    return Response(
        dumps({"detail": detail}),
        status_code=422,
        media_type="application/json",
    )


@app.post("/tickets", status_code=status.HTTP_201_CREATED)
def create_ticket(ticket: TicketCreate) -> CreatedTicket:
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
        logger.exception("Could not create ticket")
        raise ticket_database_error(error, "Could not create ticket") from error
    return created_ticket


@app.get("/tickets/{ticket_id}")
def read_ticket(ticket_id: int) -> Ticket:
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


def classify_ticket(ticket_id: Optional[int], force: bool = False) -> Optional[Ticket]:
    decision: dict[str, object] = {}
    trigger = "forced" if force else ("worker" if ticket_id is None else "manual")
    try:
        with connect() as connection:
            if ticket_id is None:
                connection.execute("SET LOCAL statement_timeout = '5s'")
                row = connection.execute(
                    """
                    SELECT * FROM tickets WHERE status = 'pending'
                    ORDER BY id LIMIT 1 FOR UPDATE SKIP LOCKED
                    """
                ).fetchone()
            else:
                row = connection.execute(
                    "SELECT * FROM tickets WHERE id = %s FOR UPDATE", (ticket_id,)
                ).fetchone()
            if row is None:
                return None

            ticket = Ticket.model_validate(row)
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
                    updated = connection.execute(
                        """
                        UPDATE tickets SET category = %s, priority = %s, status = 'classified'
                        WHERE id = %s RETURNING *
                        """,
                        (category, priority, ticket.id),
                    ).fetchone()
                    ticket = Ticket.model_validate(updated)
                    # Check deferred constraints while the changes can still be rolled back
                    # to the savepoint without releasing the Ticket lock.
                    connection.execute("SET CONSTRAINTS ALL IMMEDIATE")
            except Exception as error:
                if not previously_classified:
                    connection.execute(
                        "UPDATE tickets SET status = 'classification_failed' WHERE id = %s",
                        (decision["ticket_id"],),
                    )
                decision.update(outcome="classification_failed", error_type=type(error).__name__)
            else:
                decision.update(outcome="classified", category=category, priority=priority)
    except psycopg.Error as error:
        if decision:
            decision.pop("category", None)
            decision.pop("priority", None)
            decision.update(outcome="transaction_failed", error_type=type(error).__name__)
            logger.warning("Ticket classification %s", dumps(decision))
        raise

    if decision["outcome"] == "classification_failed":
        logger.warning("Ticket classification %s", dumps(decision))
        raise ClassificationFailed
    logger.info("Ticket classification %s", dumps(decision))
    return ticket


def classify_pending_tickets(stop: Event) -> None:
    while not stop.is_set():
        if "DATABASE_URL" in environ:
            try:
                if classify_ticket(None) is not None:
                    continue
            except ClassificationFailed:
                continue
            except psycopg.Error as error:
                logger.warning("Ticket worker database error (%s)", type(error).__name__)
        stop.wait(0.25)


@app.post("/tickets/{ticket_id}/classify")
def classify_ticket_on_demand(ticket_id: int, force: bool = False) -> Ticket:
    try:
        ticket = classify_ticket(ticket_id, force)
    except ClassificationFailed as error:
        raise HTTPException(500, "Ticket classification failed") from error
    except (psycopg.Error, KeyError) as error:
        raise ticket_database_error(error, "Could not classify ticket") from error
    if ticket is None:
        raise HTTPException(404, "Ticket not found")
    return ticket


def ticket_database_error(error: Exception, detail: str) -> HTTPException:
    if isinstance(error, psycopg.OperationalError) and (
        error.sqlstate is None
        or error.sqlstate.startswith("08")
        or error.sqlstate in {"57P01", "57P02", "57P03", "53300"}
    ):
        return HTTPException(503, "Database unavailable")
    return HTTPException(500, detail)
