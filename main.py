from datetime import datetime
from json import dumps
from logging import getLogger
from os import environ
from typing import Annotated, Literal, Optional

import psycopg
from fastapi import FastAPI, HTTPException, Request, Response, status
from fastapi.exceptions import RequestValidationError
from psycopg.rows import dict_row
from pydantic import BaseModel, ConfigDict, StringConstraints, ValidationError, field_validator

logger = getLogger(__name__)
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


class CreatedTicket(BaseModel):
    id: int
    title: str
    description: str
    category_hint: Optional[str]
    priority_hint: Optional[str]
    category: Optional[str]
    priority: Optional[str]
    status: Literal["pending"]
    created_at: datetime


app = FastAPI()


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
        with psycopg.connect(
            environ["DATABASE_URL"], connect_timeout=5, row_factory=dict_row
        ) as connection:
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
        if isinstance(error, psycopg.OperationalError) and (
            error.sqlstate is None
            or error.sqlstate.startswith("08")
            or error.sqlstate in {"57P01", "57P02", "57P03", "53300"}
        ):
            raise HTTPException(
                status.HTTP_503_SERVICE_UNAVAILABLE, "Database unavailable"
            ) from error
        raise HTTPException(
            status.HTTP_500_INTERNAL_SERVER_ERROR, "Could not create ticket"
        ) from error
    return created_ticket
