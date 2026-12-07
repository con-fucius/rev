"""Metadata-only stages, official bounded OTel export, and protected scrape data."""
import logging
import os
import threading
import time
from collections import Counter, deque
from contextlib import contextmanager
from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator

from rev.app_config import RELEASE


def trace_headers():
    values = {}
    TraceContextTextMapPropagator().inject(values)
    return values


class Telemetry:
    def __init__(self, settings):
        self.lock = threading.Lock()
        self.counts, self.seconds = Counter(), Counter()
        self.http_responses = Counter()
        self.observations = deque(maxlen=100)
        self.exported = self.failed = self.created = self.shutdown_unconfirmed = 0
        self.closed = False
        self.provider = self.reader = self.processor = None
        # Native exceptions can contain prompts, SQL, financial data and HTTP bodies.
        # Safe app audit/stage metadata replaces those general-purpose log streams.
        for name in ("agno", "agno-team", "agno-workflow", "openai", "httpx", "httpcore", "opentelemetry"):
            logger = logging.getLogger(name)
            logger.handlers = [logging.NullHandler()]
            logger.propagate = False
            logger.setLevel(logging.CRITICAL + 1)
        if settings.otlp_endpoint:
            from opentelemetry.sdk.resources import Resource
            from opentelemetry.sdk.trace import TracerProvider
            from opentelemetry.sdk.trace.export import BatchSpanProcessor, SpanExporter, SpanExportResult
            from opentelemetry.sdk.metrics import MeterProvider
            from opentelemetry.sdk.metrics.export import InMemoryMetricReader
            from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
            self.reader = InMemoryMetricReader()
            self.meter_provider = MeterProvider(metric_readers=[self.reader])
            headers = {"X-Revenue-Telemetry":"metadata-only"}
            if settings.otlp_auth:
                headers["Authorization"] = "Bearer " + settings.otlp_auth
            exporter = OTLPSpanExporter(endpoint=settings.otlp_endpoint,headers=headers,timeout=2,
                certificate_file=str(settings.ca_bundle) if settings.ca_bundle else None)
            parent = self

            class CountedExporter(SpanExporter):
                def export(self, spans):
                    try:
                        result = exporter.export(spans)
                    except Exception:
                        result = SpanExportResult.FAILURE
                    with parent.lock:
                        if result == SpanExportResult.SUCCESS:
                            parent.exported += len(spans)
                        else:
                            parent.failed += len(spans)
                    return result

                def shutdown(self):
                    exporter.shutdown()

            class BoundedProcessor(BatchSpanProcessor):
                def shutdown(self):
                    # Pinned SDK1.46 exposes this deadline on its shared processor.
                    # Public BatchSpanProcessor.shutdown otherwise waits30s.
                    self._batch_processor.shutdown(timeout_millis=1500)
                    pending = len(self._batch_processor._queue)
                    if pending:
                        self._batch_processor._queue.clear()
                        self._batch_processor._metrics.drop_items(pending,"already_shutdown")

            os.environ["OTEL_PYTHON_SDK_INTERNAL_METRICS_ENABLED"] = "true"
            self.processor = BoundedProcessor(CountedExporter(),max_queue_size=256,max_export_batch_size=32,
                schedule_delay_millis=1000,meter_provider=self.meter_provider)
            self.provider = TracerProvider(resource=Resource({"service.name":"revenue-agent","service.version":RELEASE,
                "deployment.environment.name":settings.environment}),shutdown_on_exit=False)
            self.provider.add_span_processor(self.processor)
            self.tracer = self.provider.get_tracer("revenue",RELEASE)

    @contextmanager
    def span(self, stage, run_id=None, carrier=None):
        if stage not in {"http","run","model","query","qualification","queue_accept","recovery",
                         "model_route","mcp_route","doris_contract"}:
            raise ValueError("Unknown telemetry stage")
        began, outcome, manager, span = time.monotonic(), "returned", None, None
        if self.provider is not None:
            try:
                manager = self.tracer.start_as_current_span(stage,
                    context=TraceContextTextMapPropagator().extract(carrier) if carrier else None,
                    attributes={"revenue.release":RELEASE,**({"revenue.run_id":run_id} if run_id else {})},
                    record_exception=False,set_status_on_exception=False)
                span = manager.__enter__()
            except Exception:
                manager = None
                with self.lock:
                    self.failed += 1
        try:
            yield span
        except BaseException:
            outcome = "failed"
            raise
        finally:
            elapsed = time.monotonic()-began
            with self.lock:
                self.counts[stage,outcome] += 1
                self.seconds[stage,outcome] += elapsed
                if stage not in {"http", "recovery"} or outcome == "failed":
                    self.observations.append({"stage": stage, "run_id": run_id, "outcome": outcome,
                        "duration_ms": round(elapsed*1000), "finished_at": int(time.time())})
            if manager is not None:
                try:
                    span.set_attribute("revenue.outcome",outcome)
                    manager.__exit__(None,None,None)
                    with self.lock:
                        self.created += 1
                except Exception:
                    with self.lock:
                        self.failed += 1

    def status(self):
        dropped = queued = 0
        if self.reader is not None:
            try:
                data = self.reader.get_metrics_data()
                for resource in data.resource_metrics if data else []:
                    for scope in resource.scope_metrics:
                        for metric in scope.metrics:
                            if "queue.size" in metric.name:
                                queued += sum(point.value for point in metric.data.data_points)
                            elif "processed" in metric.name:
                                dropped += sum(point.value for point in metric.data.data_points
                                    if point.attributes.get("error.type") in ("queue_full","already_shutdown","recursion"))
            except Exception:
                with self.lock:
                    self.failed += 1
        with self.lock:
            return {"enabled":self.provider is not None,"exported_spans":self.exported,"failed_spans":self.failed,
                    "dropped_spans":dropped,"queued_spans":queued,"queue_capacity":256,
                    "shutdown_unconfirmed_spans":self.shutdown_unconfirmed}

    def prometheus(self):
        status = self.status()
        rows = [f"revenue_trace_{key} {int(status[key])}" for key in
            ("enabled","exported_spans","failed_spans","dropped_spans","queued_spans","queue_capacity","shutdown_unconfirmed_spans")]
        with self.lock:
            rows.extend(f'revenue_http_responses_total{{status_class="{key}xx"}} {value}' for key,value in self.http_responses.items())
            for (stage,outcome),count in self.counts.items():
                labels = f'{{stage="{stage}",outcome="{outcome}"}}'
                rows.extend([f"revenue_operations_total{labels} {count}",
                    f"revenue_operation_seconds_sum{labels} {self.seconds[stage,outcome]:.6f}"])
        return "\n".join(rows)+"\n"

    def recent(self):
        """Bounded metadata since process start; durable evidence remains in PostgreSQL."""
        with self.lock:
            return list(self.observations)[-30:]

    def response(self, status):
        with self.lock:
            self.http_responses[status//100] += 1

    def carrier(self):
        value = {}
        TraceContextTextMapPropagator().inject(value)
        return value.get("traceparent")

    def shutdown(self):
        if self.provider is not None and not self.closed:
            self.provider.shutdown()
            status = self.status()
            with self.lock:
                self.shutdown_unconfirmed = max(0,self.created-self.exported-self.failed-status["dropped_spans"])
            if self.shutdown_unconfirmed:
                logging.getLogger("revenue").warning("telemetry_shutdown_unconfirmed count=%d",self.shutdown_unconfirmed)
            self.meter_provider.shutdown()
        self.closed = True
