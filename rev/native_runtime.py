"""Small single-process application adapter to pinned Agno 3.2.1 durable execution.

Agno owns the queue, claims, leases and attempts. The ledger owns authorization,
SQL/result evidence and user-visible state. No AgentOS HTTP surface is exposed.
"""

import asyncio
import logging
import time
from contextlib import contextmanager, suppress, nullcontext

from agno.agent import Agent
from agno.db.postgres import PostgresDb
from agno.db.schemas.jobs import QueuedJob
from agno.exceptions import RunCancelledException
from agno.os import QueueConfig
from agno.os.job_queue import (
    QueueWorker, acontinue_via_queue, aenqueue_ticket, aprepare_accepted_or_abort, apply_queue_config,
    resolve_queue_store, wake_queue_worker,
)
from agno.run.cancel import acancel_run
from agno.run.concurrency import get_worker_ownership

from rev.app_store import StoreError
from rev.report_query import ReportFailure

log = logging.getLogger("revenue")


class QualificationError(RuntimeError):
    """Controlled diagnostics, never a provider response or credential."""

    def __init__(self, stage, code):
        self.stage, self.code = stage, code
        super().__init__("query_dependencies_unqualified")


def provision_native(database: PostgresDb):
    """Explicit migration only; create the three required native tables, not every Agno surface."""
    database.ensure_jobs_table()
    for kind in ("sessions", "runs"):
        # Pinned release's table resolver; no public selective provisioning API exists.
        if database._get_table(kind, create_table_if_not_found=True) is None:
            raise RuntimeError("Native persistence migration failed")


class RevenueAgent(Agent):
    """Native Agent with a queue-wait-inclusive envelope for non-streaming jobs."""

    def __init__(self, *, ledger, turn_timeout_seconds=120, **options):
        if type(turn_timeout_seconds) is not int or not 1 <= turn_timeout_seconds <= 120:
            raise ValueError("Execution budget must be 1–120 seconds")
        super().__init__(**options)
        self.ledger, self.turn_timeout_seconds = ledger, turn_timeout_seconds
        self.execution_version = None
        self.execution_available = None
        self.stage_telemetry = None

    async def arun(self, input, *, run_id=None, session_id=None, user_id=None,
                   stream=False, background=False, **kwargs):
        return await self._bounded(super().arun, input=input, run_id=run_id, session_id=session_id,
                                   user_id=user_id, stream=stream, background=background, **kwargs)

    async def acontinue_run(self, *, run_id=None, session_id=None, user_id=None, stream=False, **kwargs):
        return await self._bounded(super().acontinue_run, run_id=run_id, session_id=session_id,
                                   user_id=user_id, stream=stream, **kwargs)

    async def _bounded(self, operation, *, run_id=None, session_id=None, user_id=None,
                       stream=False, background=False, **kwargs):
        if stream or background:
            raise ValueError("Application execution uses native non-streaming durable jobs")
        row = await asyncio.to_thread(self.ledger.run, user_id, run_id)
        if row["conversation_id"] != session_id:
            raise StoreError("native_job_mismatch")
        if row["state"] not in ("accepted", "ready"):
            raise RunCancelledException("Application run is no longer executable")
        release, fixed_content = self.execution_version
        if row["release"] != release or fixed_content is not None and row["context_version"] != fixed_content:
            raise StoreError("execution_version_unavailable")
        if fixed_content is None:
            await asyncio.to_thread(self.ledger.content, row["context_version"])
        if self.execution_available is not None and not self.execution_available():
            await asyncio.to_thread(self.ledger.reject_pending, user_id, run_id, "query_dependencies_unqualified")
            raise RunCancelledException("Query dependencies are unavailable")
        if not await asyncio.to_thread(self.ledger.queries_enabled):
            raise RunCancelledException("Query execution is disabled")
        deadline = row["execution_accepted_at"] + self.turn_timeout_seconds
        remaining = deadline - time.time()
        if remaining <= 0:
            await asyncio.to_thread(self.ledger.expire, user_id, run_id, self.turn_timeout_seconds)
            raise TimeoutError("turn_deadline_exceeded")
        kwargs["metadata"] = {**(kwargs.get("metadata") or {}), "execution_deadline_at": deadline}
        loop = asyncio.get_running_loop()
        cutoff = loop.time() + remaining

        def mark_timeout():
            ownership = get_worker_ownership(run_id)
            if ownership is not None:
                ownership.cancellation_cause = "timeout"

        # Attribute the timeout before Agno unwinds cancellation and persists its run.
        timer = loop.call_at(cutoff, mark_timeout)
        try:
            async with asyncio.timeout_at(cutoff):
                with self.stage_telemetry.span("run",run_id,{"traceparent":row["context"]["traceparent"]} if row["context"].get("traceparent") else None) if self.stage_telemetry else nullcontext():
                    return await operation(run_id=run_id, session_id=session_id,
                                              user_id=user_id, stream=False, **kwargs)
        except TimeoutError:
            await asyncio.to_thread(self.ledger.expire, user_id, run_id, self.turn_timeout_seconds)
            raise
        finally:
            timer.cancel()


class NativeRuntime:
    def __init__(self, agent: RevenueAgent, *, release, context_version, queue=None, on_pause=None, preflight=None,telemetry=None):
        if not isinstance(agent, RevenueAgent) or not isinstance(agent.db, PostgresDb) or not agent.id:
            raise ValueError("A bounded native Agent and PostgreSQL persistence are required")
        self.agent, self.ledger = agent, agent.ledger
        self.on_pause = on_pause
        self.preflight = preflight
        self.telemetry = agent.stage_telemetry = telemetry
        self.release, self.context_version = release, context_version
        agent.execution_version = (release, context_version)
        config = queue or QueueConfig(durable=True, max_attempts=1, max_concurrency=2,
            max_queue_depth=8, timeout_seconds=agent.turn_timeout_seconds,
            lock_grace_seconds=15, stop_timeout_seconds=5, poll_interval=.5)
        if not config.durable or config.max_attempts != 1 or config.timeout_seconds != agent.turn_timeout_seconds:
            raise ValueError("Native execution must be durable, bounded and never automatically replayed")
        apply_queue_config(config)
        self.worker = QueueWorker(store=resolve_queue_store(config, agent.db), config=config,
            stop_timeout=config.stop_timeout_seconds or 5, auto_provision=False,
            resolve_component=lambda kind, identifier, scope=None:
                agent if kind == "agent" and identifier == agent.id else None)
        self._monitor = None
        self.ready = False
        self._worker_started = self._qualified = self._qualification_attempted = self._qualifying = False
        self._stopping = False
        self._qualification_lock = asyncio.Lock()
        self._qualification_problem = None
        self._qualification_checked_at = None
        self.surface_checks = {}
        agent.execution_available = lambda: self.ready and not self._stopping

    def qualification_status(self):
        return {"state": "checking" if self._qualifying else "qualified" if self._qualified else "unavailable",
                "problem": self._qualification_problem, "checked_at": self._qualification_checked_at}

    @contextmanager
    def check_surface(self, name):
        if name not in ("model_route", "mcp_route", "doris_contract"):
            raise ValueError("Unknown service surface")
        began = time.monotonic()
        self.surface_checks[name] = {"state": "checking", "checked_at": int(time.time())}
        try:
            with self.telemetry.span(name) if self.telemetry else nullcontext():
                yield
        except BaseException as error:
            self.surface_checks[name].update(state="failed", error_class=type(error).__name__)
            if isinstance(error, (QualificationError, ReportFailure)):
                self.surface_checks[name]["error_code"] = error.code
            raise
        else:
            self.surface_checks[name]["state"] = "passed"
        finally:
            self.surface_checks[name].update(checked_at=int(time.time()), duration_ms=round((time.monotonic()-began)*1000))

    def unavailable(self, stage, code):
        self._qualified = self.ready = False
        self._qualification_problem = {"stage": stage, "code": code}
        self._qualification_checked_at = int(time.time())

    async def qualify(self, *, force=False):
        """One bounded owner; only an explicit admin check repeats a failed qualification."""
        async with self._qualification_lock:
            if self._stopping:
                raise QualificationError("runtime", "stopping")
            if self._qualification_attempted and not force:
                return self.ready
            self._qualification_attempted = self._qualifying = True
            self._qualified = self.ready = False
            starting_worker = False
            try:
                async with asyncio.timeout(40):
                    await asyncio.to_thread(self.ledger.ping)
                    for name in (self.agent.db.job_table_name, self.agent.db.session_table_name, self.agent.db.runs_table_name):
                        if not await asyncio.to_thread(self.agent.db.table_exists, name):
                            raise QualificationError("queue", "migration_required")
                    if self.preflight is not None:
                        with self.telemetry.span("qualification") if self.telemetry else nullcontext():
                            await self.preflight()
                    if self._stopping:
                        raise QualificationError("runtime", "stopping")
                    if not self._worker_started:
                        starting_worker = True
                        await self.worker.start()
                        self._worker_started = True
                    if self._stopping:
                        raise QualificationError("runtime", "stopping")
                    self._qualified = self.ready = True
                    self._qualification_problem = None
            except BaseException as error:
                self._qualified = self.ready = False
                self._qualification_problem = ({"stage": error.stage, "code": error.code}
                    if isinstance(error, QualificationError) else {"stage": "doris_contract", "code": error.code}
                    if isinstance(error, ReportFailure) else {"stage": "check",
                    "code": "timeout" if isinstance(error, TimeoutError) else
                    "interrupted" if isinstance(error, asyncio.CancelledError) else "unavailable"})
                if starting_worker:
                    await self.worker.stop()
                    self._worker_started = False
                log.error("query_qualification_unavailable stage=%s code=%s",
                          self._qualification_problem["stage"], self._qualification_problem["code"])
                raise
            finally:
                self._qualifying = False
                self._qualification_checked_at = int(time.time())
            return self.ready

    async def start(self):
        if self._monitor is not None:
            raise RuntimeError("Native runtime already started")
        await asyncio.to_thread(self.ledger.ping)
        if self.preflight is None:
            await self.qualify()
        self._monitor = asyncio.create_task(self._reconcile_loop())

    async def stop(self):
        self._stopping = True
        self.ready = False
        if self._monitor is not None:
            self._monitor.cancel()
            with suppress(asyncio.CancelledError):
                await self._monitor
            self._monitor = None
        async with self._qualification_lock:
            if self._worker_started:
                await self.worker.stop()
                self._worker_started = False
        if hasattr(self, "transport"):
            await self.transport.aclose()
        if self.telemetry is not None:
            self.telemetry.shutdown()

    async def accept(self, owner, conversation_id, request_id, message, *, blocked_reason):
        enabled = self.ready and await asyncio.to_thread(self.ledger.queries_enabled)
        with self.telemetry.span("queue_accept") if self.telemetry else nullcontext():
            row = await asyncio.to_thread(self.ledger.submit, owner, conversation_id, request_id, message,
                release=self.release, context_version=self.context_version,
                blocked_reason=None if enabled else blocked_reason,
                traceparent=self.telemetry.carrier() if self.telemetry else None)
            if self.ready and row["state"] in ("accepted", "ready"):
                await self._ensure_ticket(row)
        return await asyncio.to_thread(self.ledger.run, owner, row["id"])

    async def _ensure_ticket(self, row):
        row = await asyncio.to_thread(self.ledger.expire, row["owner"], row["id"], self.agent.turn_timeout_seconds)
        if row["state"] not in ("accepted", "ready"):
            return
        if row["release"] != self.release or self.context_version is not None and row["context_version"] != self.context_version:
            await asyncio.to_thread(self.ledger.reject_pending, row["owner"], row["id"], "execution_version_unavailable")
            return
        if self.context_version is None:
            await asyncio.to_thread(self.ledger.content, row["context_version"])
        job = QueuedJob(id=row["id"], component_type="agent", component_id=self.agent.id,
            session_id=row["conversation_id"], user_id=row["owner"], max_attempts=1,
            created_at=row["execution_accepted_at"], idempotency_key=row["id"],
            payload={"input": row["original_request"]}).to_dict()
        accepted = await aenqueue_ticket(self.worker, job, self.agent)
        if accepted["reason"] == "queue_full":
            await asyncio.to_thread(self.ledger.reject_pending, row["owner"], row["id"], "native_queue_full")
            raise StoreError("native_queue_full", 429)
        ticket = accepted["job"]
        if (ticket["id"], ticket["session_id"], ticket["user_id"], ticket["component_id"]) != (
                row["id"], row["conversation_id"], row["owner"], self.agent.id):
            raise StoreError("native_job_mismatch")
        if accepted["accepted"]:
            await aprepare_accepted_or_abort(self.worker, self.agent, "agent", row["id"],
                                            row["conversation_id"], row["owner"], row["original_request"])
            wake_queue_worker(self.worker)

    async def clarify(self, owner, run_id, clarification_id, answer, revision):
        if not self.ready or not await asyncio.to_thread(self.ledger.queries_enabled):
            raise StoreError("query_dependencies_unqualified", 503)
        row = await asyncio.to_thread(self.ledger.clarify, owner, run_id, clarification_id, answer, revision)
        await self._continue(row)
        return await asyncio.to_thread(self.ledger.run, owner, run_id)

    async def _continue(self, row):
        output = await self.agent.aget_run_output(row["id"], row["conversation_id"], user_id=row["owner"])
        requirements = getattr(output, "requirements", None) or []
        if len(requirements) != 1 or not requirements[0].needs_user_input:
            raise StoreError("native_clarification_unavailable", 503)
        requirement = requirements[0]
        if requirement.tool_execution.tool_name != "clarify_report":
            raise StoreError("native_clarification_unavailable", 503)
        requirement.provide_user_input({"selection": row["clarification"]["answer"]})
        accepted = await acontinue_via_queue(self.worker, row["id"],
            {"updated_tools": [requirement.tool_execution.to_dict()]},
            component_type="agent", component_id=self.agent.id)
        if accepted is None or accepted["outcome"] not in ("queued", "attach"):
            raise StoreError("native_clarification_unavailable", 503)

    async def cancel(self, owner, run_id):
        # Persist intent before signalling native execution; dispatch shares this row lock.
        row = await asyncio.to_thread(self.ledger.stop, owner, run_id)
        if row["state"] in ("cancelled", "stopping") or row["state"] == "completed" and row["result"]:
            await self.worker.acancel_queued(run_id)
            await acancel_run(run_id)
        return row

    async def _reconcile_loop(self):
        while True:
            if not self._qualification_attempted:
                try:
                    await self.qualify()
                except Exception:
                    pass  # Core service stays available; safe diagnostics are retained above.
            try:
                for row in await asyncio.to_thread(self.ledger.native_pending):
                    current = await asyncio.to_thread(self.ledger.expire, row["owner"], row["id"],
                                                      self.agent.turn_timeout_seconds)
                    job = await self.worker.store.get_job(row["id"])
                    if job is None:
                        if self.ready and current["state"] in ("accepted", "ready"):
                            await self._ensure_ticket(current)  # Repair only the ledger -> native acceptance gap.
                        continue
                    if (job["id"], job["session_id"], job["user_id"], job["component_id"]) != (
                            row["id"], row["conversation_id"], row["owner"], self.agent.id):
                        raise StoreError("native_job_mismatch")
                    if current["error_code"] == "turn_deadline_exceeded" and job["status"] in ("queued", "running"):
                        await self.worker.acancel_queued(row["id"])
                        await acancel_run(row["id"])
                    if job["status"] == "paused" and self.on_pause is not None:
                        if current["state"] == "result_saved":
                            # Clarify before querying; never renew a completed query's budget.
                            await asyncio.to_thread(self.ledger.present_result, row["owner"], row["id"], interrupted=True)
                            await self.worker.acancel_queued(row["id"])
                            await acancel_run(row["id"])
                            continue
                        if current["state"] in ("accepted", "clarifying"):
                            if current["state"] == "accepted":
                                output = await self.agent.aget_run_output(row["id"], row["conversation_id"], user_id=row["owner"])
                                await self.on_pause(current, output)
                            continue
                        if self.ready and current["state"] == "ready":
                            await self._continue(current)
                            continue
                    with self.telemetry.span("recovery",row["id"]) if self.telemetry else nullcontext():
                        await asyncio.to_thread(self.ledger.reconcile_native, row["owner"], row["id"], job)
                self.ready = self._qualified and self._worker_started and not self._stopping
            except Exception:
                self.ready = False
                log.error("native_reconciliation_unavailable")  # Never log driver/provider exception strings.
            await asyncio.sleep(.5)
