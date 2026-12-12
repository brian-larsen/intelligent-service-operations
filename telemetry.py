import logging
import sys
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Callable, Iterator, Optional
from datetime import datetime, timezone
from json import dumps
from os import getenv
from time import perf_counter

from fastapi import Request
from fastapi.responses import JSONResponse
from opentelemetry import trace
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider, ReadableSpan
from opentelemetry.sdk.trace.export import BatchSpanProcessor

SERVICE = "ticket-service"
provider = TracerProvider(resource=Resource.create({"service.name": SERVICE}))

# Child spans finish before we know whether the probe or poll was routine.
pending: ContextVar[Optional[list[ReadableSpan]]] = ContextVar("pending", default=None)


class SafeBatchProcessor(BatchSpanProcessor):
    def on_end(self, span):
        batch = pending.get()
        if batch is None:
            return
        # SDK exception events and status descriptions may contain rejected rows.
        allowed = {"http.route", "http.request.method", "http.response.status_code",
                   "db.system", "db.system.name", "ticket.id"}
        batch.append(ReadableSpan(
            name=span.name, context=span.context, parent=span.parent, kind=span.kind,
            resource=span.resource, instrumentation_scope=span.instrumentation_scope,
            start_time=span.start_time, end_time=span.end_time,
            status=trace.Status(span.status.status_code),
            attributes={k: v for k, v in (span.attributes or {}).items() if k in allowed},
        ))

    def submit(self, batch):
        for span in batch:
            super().on_end(span)


processor = None
if getenv("OTEL_EXPORTER_OTLP_ENDPOINT") or getenv("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT"):
    from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter

    processor = SafeBatchProcessor(OTLPSpanExporter())
    provider.add_span_processor(processor)


@contextmanager
def capture() -> Iterator[Callable[[], None]]:
    batch: list[ReadableSpan] = []
    token = pending.set(batch)
    discard = False

    def suppress():
        nonlocal discard
        discard = True

    try:
        yield suppress
    finally:
        pending.reset(token)
        if processor and not discard:
            processor.submit(batch)


tracer = provider.get_tracer(SERVICE)
logger = logging.getLogger("tickets")
logger.setLevel(logging.INFO)
logger.addHandler(logging.StreamHandler(sys.stdout))
logging.getLogger("uvicorn.access").disabled = True


def trace_id():
    return format(trace.get_current_span().get_span_context().trace_id, "032x")


def event(name, level=logging.INFO, **fields):
    context = trace.get_current_span().get_span_context()
    logger.log(level, dumps(dict(
        timestamp=datetime.now(timezone.utc).isoformat(),
        level=logging.getLevelName(level), event=name, service=SERVICE,
        trace_id=trace_id(), span_id=format(context.span_id, "016x"), **fields
    )))


def failure(status, code, message, **fields):
    return JSONResponse({"error": dict(code=code, message=message, trace_id=trace_id(),
                                       **fields)}, status_code=status)


def database_unavailable():
    return failure(503, "DATABASE_UNAVAILABLE", "Database unavailable")


def internal_error():
    return failure(500, "INTERNAL_ERROR", "Internal server error")


async def observe(request: Request, call_next):
    start = perf_counter()
    with capture() as suppress, tracer.start_as_current_span("HTTP", kind=trace.SpanKind.SERVER) as span:
        try:
            response = await call_next(request)
        except Exception as error:
            request.state.error_type = type(error).__name__
            response = internal_error()
        route = getattr(request.scope.get("route"), "path", "unmatched")
        method = request.method
        status = response.status_code
        span.update_name(f"{method} {route}")
        span.set_attributes({"http.route": route, "http.request.method": method,
                             "http.response.status_code": status})
        response.headers["X-Trace-ID"] = trace_id()
        if status >= 500:
            span.set_status(trace.StatusCode.ERROR)
        if status != 200 or route not in ("/health/live", "/health/ready"):
            ticket_id = getattr(request.state, "ticket_id", None)
            raw_id = request.path_params.get("ticket_id", "")
            if ticket_id is None and len(raw_id) <= 11 and raw_id.removeprefix("-").isdecimal():
                ticket_id = int(raw_id)
            fields = {}
            if hasattr(request.state, "error_type"):
                fields["error_type"] = request.state.error_type
            if ticket_id is not None:
                fields["ticket_id"] = ticket_id
            event("http.request.completed", logging.ERROR if status >= 500 else logging.INFO,
                  method=method, route=route, status_code=status,
                  duration_ms=round((perf_counter() - start) * 1000, 3), **fields)
        else:
            suppress()
        return response
