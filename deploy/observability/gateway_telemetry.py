"""Pinned LiteLLM native tracing with a metadata-only OTLP export boundary."""
import logging
import os

from litellm.integrations.opentelemetry import OpenTelemetry
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import ReadableSpan
from opentelemetry.sdk.trace.export import BatchSpanProcessor, SpanExporter, SpanExportResult
from opentelemetry.trace import Status
from prometheus_client import Counter

EXPORTED = Counter('rev_gateway_trace_exported_spans', 'Successfully exported metadata-only spans')
FAILED = Counter('rev_gateway_trace_failed_spans', 'Spans lost during failed export')
CREATED = Counter('rev_gateway_trace_created_spans', 'Ended spans submitted to bounded export')
NAMES = frozenset({'auth', 'router', 'self', 'postgres', 'proxy_pre_call', 'litellm_request',
    'Received Proxy Server Request', 'Failed Proxy Server Request', 'generate_key_fn',
    'MCP send initialize', 'MCP send tools/list', 'MCP send tools/call exec_query'})


def metadata_span(span):
    # Free-form metadata can contain SQL even with native message capture disabled.
    name = 'gateway.mcp' if (span.attributes or {}).get('metadata.mcp_tool_call_metadata') else (
        span.name if span.name in NAMES else 'gateway.operation')
    return ReadableSpan(name=name, context=span.context, parent=span.parent,
        resource=Resource({'service.name': 'rev-gateway', 'service.version': '1.108.23'}),
        attributes={}, events=(), links=(), kind=span.kind, status=Status(span.status.status_code),
        start_time=span.start_time, end_time=span.end_time)


class MetadataExporter(SpanExporter):
    def __init__(self):
        auth = os.getenv('REVENUE_OTLP_AUTH', '')
        self.target = OTLPSpanExporter(endpoint=os.environ['OTEL_ENDPOINT'], timeout=2,
            certificate_file=os.environ['OTEL_EXPORTER_OTLP_CERTIFICATE'],
            headers={'Authorization': 'Bearer '+auth} if auth else {})

    def export(self, spans):
        try:
            result = self.target.export([metadata_span(span) for span in spans])
        except Exception:
            result = SpanExportResult.FAILURE
        (EXPORTED if result == SpanExportResult.SUCCESS else FAILED).inc(len(spans))
        return result

    def shutdown(self):
        self.target.shutdown()


class MetadataTelemetry(OpenTelemetry):
    def _get_span_processor(self, dynamic_headers=None, config_override=None):
        # Pinned 1.108.23 hook: keep native instrumentation and correlation intact.
        return MetadataProcessor(MetadataExporter(), max_queue_size=256,
            max_export_batch_size=32, schedule_delay_millis=1000)


class MetadataProcessor(BatchSpanProcessor):
    def on_end(self, span):
        CREATED.inc()
        super().on_end(span)


logging.getLogger('opentelemetry').setLevel(logging.CRITICAL + 1)
callback = MetadataTelemetry()
