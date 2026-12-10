"""OpenTelemetry tracing. Exports over OTLP/HTTP only when
OTEL_EXPORTER_OTLP_ENDPOINT is set; otherwise spans are created but dropped,
which still gives logs a trace_id."""

from __future__ import annotations

import os

from fastapi import FastAPI
from opentelemetry import trace
from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor

_configured = False

tracer = trace.get_tracer("rate_limiter")


def configure_tracing() -> None:
  global _configured
  if _configured:
    return
  _configured = True
  provider = TracerProvider(
    resource=Resource.create({"service.name": os.getenv("OTEL_SERVICE_NAME", "rate-limiter")})
  )
  if os.getenv("OTEL_EXPORTER_OTLP_ENDPOINT"):
    from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter

    provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter()))
  trace.set_tracer_provider(provider)


def instrument_app(app: FastAPI) -> None:
  configure_tracing()
  FastAPIInstrumentor.instrument_app(app, excluded_urls="healthz,readyz,health,metrics")


def shutdown_tracing() -> None:
  provider = trace.get_tracer_provider()
  if isinstance(provider, TracerProvider):
    provider.force_flush(timeout_millis=2000)


def current_trace_id() -> str | None:
  ctx = trace.get_current_span().get_span_context()
  return format(ctx.trace_id, "032x") if ctx.is_valid else None
