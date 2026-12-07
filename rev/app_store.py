"""Application-owned authorization, submission and evidence ledger, not a work queue.

Agno owns inference execution and its sessions. This ledger supplies the atomic
ownership/idempotency and pre-dispatch evidence the external executor cannot supply.
"""

import hashlib
import json
import re
import secrets
import time
from contextlib import contextmanager
from datetime import date, datetime, timezone
from decimal import Decimal, InvalidOperation
from uuid import UUID, uuid4

from rev.answers import MAX_ANALYSES, REFERENCE, bind_answer, format_cell, saved_results
from rev.business_context import deployment_contract, load_package, validate_package
from sqlalchemy.dialects.postgresql import insert as pg_insert

from sqlalchemy import (
    JSON, BigInteger, Boolean, Column, ForeignKey, Index, Integer, MetaData, String,
    Table, Text, UniqueConstraint, case, create_engine, delete, insert, select, text, update,
)

def decimal_value(value: str | int | Decimal) -> Decimal:
    """Accept exact, finite financial values only."""
    if isinstance(value, bool) or not isinstance(value, (str, int, Decimal)):
        raise TypeError("Financial values must be decimal strings, integers or Decimal")
    try:
        result = Decimal(value)
    except InvalidOperation as exc:
        raise ValueError("Invalid decimal value") from exc
    if not result.is_finite():
        raise ValueError("Financial values must be finite")
    return result

ACTIVE = ("accepted", "clarifying", "ready", "dispatching", "uncertain", "result_saved", "stopping")
TERMINAL = ("completed", "failed", "cancelled", "blocked")
metadata = MetaData()
schema = Table("revenue_schema", metadata, Column("version", Integer, primary_key=True))
conversations = Table(
    "revenue_conversations", metadata,
    Column("id", String(36), primary_key=True), Column("owner", String(200), nullable=False, index=True),
    Column("title", String(160), nullable=False), Column("created_at", BigInteger, nullable=False),
    Column("revision", Integer, nullable=False, default=0), Column("context", JSON, nullable=False),
)
runs = Table(
    "revenue_runs", metadata,
    Column("id", String(36), primary_key=True),
    Column("conversation_id", String(36), ForeignKey(conversations.c.id), nullable=False),
    Column("owner", String(200), nullable=False), Column("request_id", String(100), nullable=False),
    Column("payload_hash", String(64), nullable=False), Column("original_request", Text, nullable=False),
    Column("state", String(30), nullable=False), Column("revision", Integer, nullable=False, default=0),
    Column("turn_index", Integer, nullable=False),
    Column("created_at", BigInteger, nullable=False), Column("updated_at", BigInteger, nullable=False),
    Column("execution_accepted_at", BigInteger, nullable=False),
    Column("release", String(100), nullable=False), Column("context_version", String(100), nullable=False),
    Column("context", JSON, nullable=False), Column("clarification", JSON), Column("result", JSON),
    Column("answer", Text), Column("error_code", String(80)), Column("message", Text),
    Column("query_fingerprint", String(64)), Column("external_query_id", String(200)),
    UniqueConstraint("owner", "request_id", name="revenue_owner_request"),
)
Index("revenue_one_active_turn", runs.c.conversation_id, unique=True,
      postgresql_where=runs.c.state.in_(ACTIVE))
events = Table(
    "revenue_events", metadata,
    Column("run_id", String(36), ForeignKey(runs.c.id), primary_key=True),
    Column("sequence", Integer, primary_key=True), Column("kind", String(60), nullable=False),
    Column("data", JSON, nullable=False), Column("created_at", BigInteger, nullable=False),
)
audit = Table(
    "revenue_audit", metadata,
    Column("id", String(36), primary_key=True), Column("owner", String(200), nullable=False),
    Column("action", String(80), nullable=False), Column("resource", String(100), nullable=False),
    Column("created_at", BigInteger, nullable=False), Column("details", JSON, nullable=False),
)
sessions = Table(
    "revenue_sessions", metadata,
    Column("token_hash", String(64), primary_key=True), Column("owner", String(200), nullable=False),
    Column("csrf", String(100), nullable=False), Column("expires_at", BigInteger, nullable=False),
)
content_versions = Table("revenue_content", metadata,
    Column("version", String(100), primary_key=True), Column("checksum", String(64), nullable=False, unique=True),
    Column("package", JSON, nullable=False), Column("created_at", BigInteger, nullable=False),
    Column("created_by", String(200), nullable=False), Column("seed", Boolean, nullable=False))
controls = Table("revenue_controls", metadata, Column("id", Integer, primary_key=True),
                 Column("queries_enabled", Boolean, nullable=False),
                 Column("query_revision", BigInteger, nullable=False, server_default=text("0")),
                 Column("active_content_version", String(100), ForeignKey(content_versions.c.version)))


class StoreError(Exception):
    def __init__(self, code, status=409):
        self.code, self.status = code, status
        super().__init__(code)


def fingerprint(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"),
                                     ensure_ascii=False, allow_nan=False).encode()).hexdigest()


def now():
    return int(time.time())


class Store:
    def __init__(self, url, *, testing=False, schema_name=None, content_root=None):
        if not url.startswith("postgresql+psycopg://"):
            raise ValueError("Runtime persistence requires PostgreSQL through psycopg")
        options = {"connect_timeout": 3}
        if schema_name:
            if not testing or not schema_name.isascii() or not schema_name.replace("_", "a").isalnum():
                raise ValueError("Schema overrides are for isolated integration tests only")
            options["options"] = f"-c search_path={schema_name}"
        self.engine = create_engine(url, pool_pre_ping=True, hide_parameters=True, connect_args=options)
        self.schema_name = schema_name or "public"
        self.content_root = content_root

    def migrate(self):
        """Explicit first migration; web startup must never run schema changes."""
        with self.engine.begin() as db:
            db.execute(text("SELECT pg_advisory_xact_lock(8150040501)"))
            metadata.create_all(db)
            version = db.execute(select(schema.c.version)).scalar_one_or_none()
            if version is None:
                db.execute(insert(schema).values(version=3))
                db.execute(insert(controls).values(id=1, queries_enabled=False))
            elif version == 1:
                db.execute(text("ALTER TABLE revenue_runs ADD COLUMN execution_accepted_at BIGINT"))
                db.execute(update(runs).values(execution_accepted_at=case(
                    (runs.c.state == "ready", runs.c.updated_at), else_=runs.c.created_at)))
                db.execute(text("ALTER TABLE revenue_runs ALTER COLUMN execution_accepted_at SET NOT NULL"))
                db.execute(update(schema).values(version=2))
            elif version not in (2, 3):
                raise RuntimeError("Incompatible application schema")
            db.execute(text("ALTER TABLE revenue_controls ADD COLUMN IF NOT EXISTS "
                            "active_content_version VARCHAR(100) REFERENCES revenue_content(version)"))
            db.execute(text("ALTER TABLE revenue_controls ADD COLUMN IF NOT EXISTS query_revision BIGINT NOT NULL DEFAULT 0"))
            active = db.execute(select(controls.c.active_content_version).where(controls.c.id == 1)).scalar_one()
            if active is None:
                package, seed_version = load_package(self.content_root) if self.content_root is not None else load_package()
                _, checksum = validate_package(package)
                db.execute(insert(content_versions).values(version=seed_version, checksum=checksum, package=package,
                    created_at=now(), created_by="migration", seed=True))
                db.execute(update(controls).where(controls.c.id == 1).values(active_content_version=seed_version))
                self._audit(db, "migration", "content_seeded", seed_version)
            db.execute(update(schema).values(version=3))

    def ping(self):
        with self.engine.connect() as db:
            if db.execute(select(schema.c.version)).scalar_one() != 3:
                raise RuntimeError("Database migration required")

    @staticmethod
    def _checked_content(row):
        if row is None:
            raise StoreError("content_version_unavailable", 503)
        try:
            package, checksum = validate_package(row["package"])
        except (ValueError, TypeError):
            raise StoreError("content_integrity_failure", 503) from None
        if checksum != row["checksum"]:
            raise StoreError("content_integrity_failure", 503)
        return {**dict(row), "package": package}

    def content(self, version=None):
        with self.engine.connect() as db:
            if version is None:
                version = db.execute(select(controls.c.active_content_version).where(controls.c.id == 1)).scalar_one()
            return self._checked_content(db.execute(select(content_versions).where(
                content_versions.c.version == version)).mappings().first())

    def list_content(self):
        with self.engine.connect() as db:
            active = db.execute(select(controls.c.active_content_version).where(controls.c.id == 1)).scalar_one()
            versions = [dict(r) for r in db.execute(select(content_versions.c.version, content_versions.c.created_at,
                content_versions.c.created_by).order_by(content_versions.c.created_at.desc(),
                content_versions.c.version).limit(100)).mappings()]
            if active not in {v["version"] for v in versions}:
                versions.append(dict(db.execute(select(content_versions.c.version, content_versions.c.created_at,
                    content_versions.c.created_by).where(content_versions.c.version == active)).mappings().one()))
            return {"active": active, "versions": versions}

    def import_content(self, owner, package):
        package, checksum = validate_package(package)
        version = package["context"]["version"] + ":" + checksum
        with self.engine.begin() as db:
            seed = self._checked_content(db.execute(select(content_versions).where(content_versions.c.seed.is_(True))).mappings().one())
            if deployment_contract(package) != deployment_contract(seed["package"]):
                raise ValueError("deployment_contract_change_requires_requalification")
            created = db.execute(pg_insert(content_versions).values(version=version, checksum=checksum,
                package=package, created_at=now(), created_by=owner, seed=False)
                .on_conflict_do_nothing().returning(content_versions.c.version)).scalar_one_or_none()
            version = created or db.execute(select(content_versions.c.version).where(
                content_versions.c.checksum == checksum)).scalar_one()
            if created:
                self._audit(db, owner, "content_imported", version)
            return version

    def activate_content(self, owner, version, expected_active):
        with self.engine.begin() as db:
            active = db.execute(select(controls.c.active_content_version).where(
                controls.c.id == 1).with_for_update()).scalar_one()
            if active != expected_active:
                raise StoreError("content_activation_conflict")
            candidate = self._checked_content(db.execute(select(content_versions).where(
                content_versions.c.version == version)).mappings().first())
            seed = self._checked_content(db.execute(select(content_versions).where(content_versions.c.seed.is_(True))).mappings().one())
            if deployment_contract(candidate["package"]) != deployment_contract(seed["package"]):
                raise ValueError("deployment_contract_change_requires_requalification")
            if version != active:
                db.execute(update(controls).where(controls.c.id == 1).values(active_content_version=version))
                self._audit(db, owner, "content_activated", version, previous=active)
            return version

    def queries_enabled(self):
        with self.engine.connect() as db:
            return db.execute(select(controls.c.queries_enabled).where(controls.c.id == 1)).scalar_one()

    def query_control(self):
        with self.engine.connect() as db:
            row = db.execute(select(controls.c.queries_enabled, controls.c.query_revision).where(controls.c.id == 1)).one()
            return {"enabled": row.queries_enabled, "revision": row.query_revision}

    def set_queries_enabled(self, owner, enabled, *, expected_revision=None):
        if type(enabled) is not bool:
            raise ValueError("A boolean query control is required")
        with self.engine.begin() as db:
            statement = update(controls).where(controls.c.id == 1)
            if expected_revision is not None:
                statement = statement.where(controls.c.query_revision == expected_revision)
            revision = db.execute(statement.values(queries_enabled=enabled,
                query_revision=controls.c.query_revision + 1).returning(controls.c.query_revision)).scalar_one_or_none()
            if revision is None:
                raise StoreError("query_control_conflict")
            self._audit(db, owner, "queries_enabled" if enabled else "queries_disabled", "application", revision=revision)
            return {"enabled": enabled, "revision": revision}

    def native_pending(self):
        """Evidence awaiting native acceptance/projection; Agno alone claims and executes jobs."""
        with self.engine.connect() as db:
            return [dict(r) for r in db.execute(select(runs).where(runs.c.state.in_(
                ("accepted", "ready", "clarifying", "dispatching", "result_saved", "stopping")))
                .order_by(runs.c.updated_at, runs.c.id).limit(100)).mappings()]

    def _audit(self, db, owner, action, resource, **details):
        db.execute(insert(audit).values(id=str(uuid4()), owner=owner, action=action,
                                       resource=resource, created_at=now(), details=details))

    def record_denial(self, owner, code, resource_fingerprint):
        with self.engine.begin() as db:
            self._audit(db, owner, "access_denied", resource_fingerprint, code=code)

    def diagnostic_access(self, subject, run_id, *, actor=None, seconds=None, reason=""):
        """Deployment operator grants one run; every protected read is durably audited."""
        if (str(UUID(run_id)) != run_id or not isinstance(subject,str) or not subject.strip() or len(subject)>200
                or seconds is not None and (type(seconds) is not int or not 0 <= seconds <= 1800 or not actor
                    or not isinstance(reason,str) or not 1 <= len(reason) <= 200)):
            raise ValueError("Invalid scoped diagnostic access")
        with self.engine.begin() as db:
            lock_id = int(fingerprint(["diagnostic",subject,run_id])[:15],16)
            db.execute(text("SELECT pg_advisory_xact_lock(:key)"),{"key":lock_id})
            row = db.execute(select(runs).where(runs.c.id==run_id)).mappings().first()
            if row is None:
                raise StoreError("not_found",404)
            grants = list(db.execute(select(audit.c.details).where(audit.c.owner==subject,audit.c.resource==run_id,
                audit.c.action=="diagnostic_granted",audit.c.details["expires_at"].as_integer()>now())).scalars())
            revoked = set(db.execute(select(audit.c.details["grant_id"].as_string()).where(audit.c.owner==subject,
                audit.c.resource==run_id,audit.c.action=="diagnostic_revoked")).scalars())
            active = [g for g in grants if g["grant_id"] not in revoked]
            if seconds is not None:
                for grant in active:
                    self._audit(db,subject,"diagnostic_revoked",run_id,grant_id=grant["grant_id"],requested_by=actor)
                if seconds:
                    self._audit(db,subject,"diagnostic_granted",run_id,grant_id=str(uuid4()),expires_at=now()+seconds,
                                requested_by=actor,reason=reason)
                return {"run_id":run_id,"subject":subject,"expires_in_seconds":seconds}
            if not active:
                raise StoreError("diagnostic_grant_required",403)
            self._audit(db,subject,"diagnostic_accessed",run_id,grant_id=active[0]["grant_id"])
            return {**{key:row[key] for key in ("id","state","error_code","release","context_version","query_fingerprint")},
                    "results":saved_results(dict(row))}

    @contextmanager
    def _conversation(self, owner, conversation_id):
        with self.engine.begin() as db:
            # Hold the PostgreSQL conversation row lock through transaction commit.
            changed = db.execute(update(conversations).where(
                conversations.c.id == conversation_id, conversations.c.owner == owner
            ).values(revision=conversations.c.revision + 1))
            if changed.rowcount != 1:
                raise StoreError("not_found", 404)
            yield db

    def create_conversation(self, owner, title="New chat"):
        row = dict(id=str(uuid4()), owner=owner, title=title.strip()[:160] or "New chat",
                   created_at=now(), revision=0, context={})
        with self.engine.begin() as db:
            db.execute(insert(conversations).values(**row))
            self._audit(db, owner, "conversation_created", row["id"])
        return row

    def list_conversations(self, owner):
        with self.engine.connect() as db:
            return [dict(r) for r in db.execute(select(conversations).where(
                conversations.c.owner == owner).order_by(conversations.c.created_at.desc(),
                                                        conversations.c.id).limit(100)).mappings()]

    def operational_runs(self):
        """Protected service metadata only, without identities, chat text or result cells."""
        with self.engine.connect() as db:
            rows = db.execute(select(runs.c.id, runs.c.state, runs.c.created_at, runs.c.updated_at,
                runs.c.release, runs.c.context_version, runs.c.error_code, runs.c.query_fingerprint,
                runs.c.context).order_by(runs.c.updated_at.desc(), runs.c.id).limit(20)).mappings()
            values = []
            for row in rows:
                value = {key: item for key, item in row.items() if key != "context"}
                parent = row["context"].get("traceparent", "")
                match = re.fullmatch(r"[0-9a-f]{2}-([0-9a-f]{32})-[0-9a-f]{16}-[0-9a-f]{2}", parent or "")
                value["trace_id"] = match[1] if match else None
                values.append(value)
            return values

    def conversation(self, owner, conversation_id):
        with self.engine.connect() as db:
            row = db.execute(select(conversations).where(conversations.c.id == conversation_id,
                                                         conversations.c.owner == owner)).mappings().first()
            if row is None:
                raise StoreError("not_found", 404)
            history = [dict(r) for r in db.execute(select(runs).where(
                runs.c.owner == owner, runs.c.conversation_id == conversation_id
            ).order_by(runs.c.turn_index.desc()).limit(200)).mappings()]
            return {**row, "runs": list(reversed(history))}

    def run(self, owner, run_id):
        with self.engine.connect() as db:
            row = db.execute(select(runs).where(runs.c.owner == owner, runs.c.id == run_id)).mappings().first()
            if row is None:
                raise StoreError("not_found", 404)
            return dict(row)

    def submit(self, owner, conversation_id, request_id, message, *, release, context_version=None,
               blocked_reason=None, traceparent=None):
        if traceparent is not None and not re.fullmatch(r"00-[0-9a-f]{32}-[0-9a-f]{16}-[0-9a-f]{2}",traceparent):
            raise ValueError("Invalid server trace context")
        if not request_id or len(request_id) > 100 or not message.strip() or len(message) > 8000:
            raise StoreError("invalid_submission", 422)
        payload_hash = fingerprint({"conversation_id": conversation_id, "message": message})
        with self._conversation(owner, conversation_id) as db:
            if self.engine.dialect.name == "postgresql":
                # Serialize a repeated owner-scoped request even across different conversations.
                lock_id = int(fingerprint([owner, request_id])[:15], 16)
                db.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": lock_id})
            old = db.execute(select(runs).where(runs.c.owner == owner,
                                                runs.c.request_id == request_id)).mappings().first()
            if old:
                if old["payload_hash"] != payload_hash:
                    raise StoreError("idempotency_conflict")
                return dict(old)
            if db.execute(select(runs.c.id).where(runs.c.conversation_id == conversation_id,
                                                  runs.c.state.in_(ACTIVE))).first():
                raise StoreError("conversation_busy")
            if context_version is None:
                # Share lock makes acceptance atomic with content activation.
                context_version = db.execute(select(controls.c.active_content_version).where(
                    controls.c.id == 1).with_for_update(read=True)).scalar_one()
                if not context_version:
                    raise StoreError("content_version_unavailable", 503)
            context = db.execute(select(conversations.c.context).where(
                conversations.c.id == conversation_id)).scalar_one()
            previous_version = db.execute(select(runs.c.context_version).where(
                runs.c.conversation_id == conversation_id).order_by(runs.c.turn_index.desc()).limit(1)).scalar_one_or_none()
            if previous_version and previous_version != context_version:
                context = {}
            context = {**context, "content_version": context_version}
            db.execute(update(conversations).where(conversations.c.id == conversation_id).values(context=context))
            turn_index = db.execute(select(conversations.c.revision).where(
                conversations.c.id == conversation_id)).scalar_one()
            row = dict(id=str(uuid4()), conversation_id=conversation_id, owner=owner,
                       request_id=request_id, payload_hash=payload_hash, original_request=message,
                       state="blocked" if blocked_reason else "accepted", revision=0, turn_index=turn_index,
                       created_at=now(), updated_at=now(), execution_accepted_at=now(),
                       release=release, context_version=context_version,
                       context={**context,**({"traceparent":traceparent} if traceparent else {})}, clarification=None, result=None, answer=None,
                       error_code="query_dependencies_unqualified" if blocked_reason else None,
                       message=blocked_reason, query_fingerprint=None, external_query_id=None)
            db.execute(insert(runs).values(**row))
            db.execute(update(conversations).where(conversations.c.id == conversation_id,
                       conversations.c.title.in_(("New chat", "New conversation"))).values(title=message.strip()[:80]))
            self._audit(db, owner, "submission_" + row["state"], row["id"])
            self._event(db, row, row["state"], {"state": row["state"], "message": blocked_reason})
            return row

    def _event(self, db, row, kind, data):
        db.execute(insert(events).values(run_id=row["id"], sequence=row["revision"], kind=kind,
                                         data=data, created_at=now()))

    @contextmanager
    def _run(self, owner, run_id, expected_revision=None):
        snapshot = self.run(owner, run_id)
        with self._conversation(owner, snapshot["conversation_id"]) as db:
            row = dict(db.execute(select(runs).where(runs.c.id == run_id,
                                                     runs.c.owner == owner)).mappings().one())
            if expected_revision is not None and row["revision"] != expected_revision:
                raise StoreError("stale_run")
            yield db, row

    def _change(self, db, row, state, *, kind=None, **values):
        row.update(values, state=state, revision=row["revision"] + 1, updated_at=now())
        db.execute(update(runs).where(runs.c.id == row["id"]).values(**row))
        self._event(db, row, kind or state, {"state": state, "message": row["message"]})
        self._audit(db, row["owner"], kind or state, row["id"], revision=row["revision"])
        return row

    def ask_clarification(self, owner, run_id, question, field, choices, *, allow_free_text=False):
        valid_choices = 0 <= len(choices) <= 5 if allow_free_text else 2 <= len(choices) <= 5
        if not question or not field or not valid_choices:
            raise ValueError("A material clarification needs a question and 2–5 choices")
        keys = [c["value"] for c in choices]
        if len(set(keys)) != len(keys) or any(not isinstance(k, str) or not k for k in keys):
            raise ValueError("Unique string choice values are required")
        with self._run(owner, run_id) as (db, row):
            if row["state"] not in ("accepted", "ready"):
                raise StoreError("invalid_transition")
            return self._change(db, row, "clarifying", clarification={
                "id": str(uuid4()), "question": question, "field": field,
                "choices": choices, "consumed": False, "allow_free_text": allow_free_text})

    def clarify(self, owner, run_id, clarification_id, answer, revision, *, blocked_reason=None):
        with self._run(owner, run_id, revision) as (db, row):
            c = row["clarification"]
            if row["state"] != "clarifying" or not c or c["id"] != clarification_id or c["consumed"]:
                raise StoreError("clarification_consumed_or_invalid")
            normal = " ".join(answer.casefold().split())
            matches = [choice["value"] for choice in c["choices"] if normal in {
                " ".join(v.casefold().split()) for v in
                [choice["value"], choice["label"], *choice.get("aliases", [])]}]
            if len(matches) != 1 and not c.get("allow_free_text"):
                raise StoreError("choose_offered_option", 422)
            selected = matches[0] if len(matches) == 1 else answer.strip()
            if not selected or len(selected) > 500:
                raise StoreError("invalid_clarification_answer", 422)
            context = {**row["context"], c["field"]: selected}
            db.execute(update(conversations).where(conversations.c.id == row["conversation_id"])
                       .values(context=context))
            return self._change(db, row, "blocked" if blocked_reason else "ready", context=context,
                                execution_accepted_at=now(),
                                clarification={**c, "consumed": True, "answer": selected},
                                error_code="query_dependencies_unqualified" if blocked_reason else None,
                                message=blocked_reason)

    def dispatch(self, owner, run_id, sql, revision, *, executor_limits=None, analysis_key=None):
        """Commit mandatory audit BEFORE external execution. Caller supplies policy-validated SQL."""
        with self._run(owner, run_id, revision) as (db, row):
            enabled = db.execute(select(controls.c.queries_enabled).where(controls.c.id == 1)).scalar_one()
            if not enabled:
                raise StoreError("queries_disabled", 503)
            if row["state"] not in ("accepted", "ready", "result_saved"):
                raise StoreError("already_dispatched_or_invalid")
            key = analysis_key or fingerprint(sql)
            if not isinstance(key, str) or len(key) != 64 or any(c not in "0123456789abcdef" for c in key):
                raise ValueError("A canonical analysis fingerprint is required")
            keys = row["context"].get("query_keys", [])
            if key in keys:
                raise StoreError("analysis_already_dispatched")
            if len(keys) >= MAX_ANALYSES:
                raise StoreError("analysis_limit_reached")
            if now() >= row["execution_accepted_at"] + 120:
                raise StoreError("turn_deadline_exceeded")
            if executor_limits is not None:
                if (not isinstance(executor_limits, dict)
                        or set(executor_limits) != {"source_expires_at_utc", "database_timeout_seconds",
                        "mcp_attempt_timeout_seconds", "mcp_max_attempts"}
                        or any(type(executor_limits[k]) is not int or not 1 <= executor_limits[k] <= 120
                               for k in executor_limits if k != "source_expires_at_utc")):
                    raise ValueError("Bounded executor limits are required")
                expires = executor_limits["source_expires_at_utc"]
                if not isinstance(expires, str) or datetime.fromisoformat(expires).strftime("%Y-%m-%d %H:%M:%S.%f") != expires:
                    raise ValueError("Canonical UTC source expiry required")
                if datetime.fromisoformat(expires) <= datetime.now(timezone.utc).replace(tzinfo=None):
                    raise StoreError("query_start_window_expired")
            context = {**row["context"], "query_keys": [*keys, key]}
            if row["result"] is not None:
                context["prior_results"] = saved_results(row)
            changed = self._change(db, row, "dispatching", query_fingerprint=fingerprint(sql),
                                   context=context, result=None)
            if executor_limits is not None:
                self._audit(db, owner, "executor_limits_recorded", run_id, **executor_limits)
            return changed

    def expire(self, owner, run_id, seconds):
        """End an elapsed execution budget without asserting external query cancellation."""
        if type(seconds) is not int or not 1 <= seconds <= 120:
            raise ValueError("A bounded execution budget is required")
        with self._run(owner, run_id) as (db, row):
            if (row["state"] in TERMINAL or row["state"] in ("clarifying", "uncertain")
                    or now() < row["execution_accepted_at"] + seconds):
                return row
            if row["state"] in ("accepted", "ready"):
                return self._change(db, row, "failed", error_code="turn_deadline_exceeded",
                                    message="The time limit was reached before database dispatch. Submit a new request to retry.")
            if row["state"] in ("dispatching", "stopping"):
                return self._change(db, row, "uncertain", error_code="turn_deadline_exceeded", message=(
                    "The time limit was reached after dispatch. Query termination is unconfirmed; no automatic rerun."))
        return self.present_result(owner, run_id, interrupted=True)

    def reject_pending(self, owner, run_id, code):
        if code not in ("native_queue_full", "native_acceptance_aborted", "execution_version_unavailable", "insufficient_query_budget",
                        "query_dependencies_unqualified"):
            raise ValueError("Unsupported intake rejection")
        with self._run(owner, run_id) as (db, row):
            if row["state"] not in ("accepted", "ready"):
                return row
            return self._change(db, row, "failed", error_code=code,
                                message=("Too little execution time remains to start a query safely. No SQL was dispatched. Submit a new request."
                                         if code == "insufficient_query_budget" else
                                         "Execution could not be accepted. Submit a new request to retry."))

    def query_failed(self, owner, run_id, code, *, uncertain, retry_count=None):
        """Record a bounded executor outcome without implying cancellation or replay."""
        if not isinstance(code, str) or not code or len(code) > 80 or not code.replace("_", "a").isalnum() or type(uncertain) is not bool:
            raise ValueError("A public executor code and certainty are required")
        with self._run(owner, run_id) as (db, row):
            if row["state"] in ("result_saved", "completed"):
                return row
            if row["state"] not in ("dispatching", "stopping", "uncertain"):
                raise StoreError("invalid_transition")
            if retry_count is not None:
                if type(retry_count) is not int or not 0 <= retry_count <= 2:
                    raise ValueError("A bounded reported executor retry count is required")
                self._audit(db, owner, "executor_retry_reported", run_id, retry_count=retry_count, error_code=code)
            return self._change(db, row, "uncertain" if uncertain else "failed", error_code=code,
                message=("The query did not return a verified result. Execution status is unconfirmed; no automatic rerun."
                         if uncertain else "The latest query was rejected. Any earlier saved results remain available. Submit a new request after the connection or access issue is resolved."))

    def save_result(self, owner, run_id, result):
        # Serialize before committing. No floats, NaN, or unsupported objects enter evidence.
        self._validate_result(result)
        with self._run(owner, run_id) as (db, row):
            if row["state"] in ("result_saved", "completed"):
                if row["result"] == result:
                    return row
                raise StoreError("result_evidence_conflict")
            if row["state"] not in ("dispatching", "uncertain", "stopping"):
                raise StoreError("invalid_transition")
            if result["context_version"] != row["context_version"]:
                raise StoreError("context_version_mismatch")
            if fingerprint(result["execution_evidence"]["sql"]) != row["query_fingerprint"]:
                raise StoreError("query_evidence_mismatch")
            if "report_context" in result:
                context = {"report": result["report_context"], "last_result_run": run_id}
                db.execute(update(conversations).where(conversations.c.id == row["conversation_id"])
                           .values(context=context))
                row["context"] = {**row["context"], "report": result["report_context"]}
            return self._change(db, row, "result_saved", result=result,
                                message="Verified result saved; preparing the answer.")

    @staticmethod
    def _validate_result(result):
        if not isinstance(result, dict):
            raise ValueError("Structured result required")
        required = {"columns", "column_types", "rows", "complete", "context_version", "watermark", "currency", "period"}
        if not required <= result.keys() or type(result["complete"]) is not bool:
            raise ValueError("Result metadata is incomplete")
        evidence = result.get("execution_evidence")
        if not isinstance(evidence, dict) or not isinstance(evidence.get("sql"), str) or not evidence["sql"].strip():
            raise ValueError("Executed SQL evidence required")
        if not result["context_version"] or result["currency"] != "KES":
            raise ValueError("Unsupported context or currency")
        if (not isinstance(result["period"], str) or not result["period"]
                or not isinstance(result["context_version"], str)
                or (result["watermark"] is not None and not isinstance(result["watermark"], str))):
            raise ValueError("Invalid result metadata")
        if not isinstance(result["columns"], list) or not result["columns"] or any(
                not isinstance(v, str) or not v for v in result["columns"]):
            raise ValueError("Column names required")
        if (not isinstance(result["column_types"], list)
                or len(result["column_types"]) != len(result["columns"])
                or any(t not in ("text", "decimal", "integer", "date") for t in result["column_types"])):
            raise ValueError("Column types required")
        if not isinstance(result["rows"], list) or len(result["rows"]) > 1000:
            raise ValueError("Result row budget exceeded")
        for row in result["rows"]:
            if not isinstance(row, list) or len(row) != len(result["columns"]):
                raise ValueError("Invalid result row shape")
            for value, kind in zip(row, result["column_types"], strict=True):
                if value is not None and (isinstance(value, bool) or not isinstance(value, (str, int))):
                    raise ValueError("Result cells must preserve decimals as strings")
                if value is not None and kind == "decimal":
                    decimal_value(value)
                if value is not None and kind == "integer" and type(value) is not int:
                    raise ValueError("Integer result expected")
                if value is not None and kind == "date":
                    if not isinstance(value, str) or date.fromisoformat(value).isoformat() != value:
                        raise ValueError("ISO reporting date expected")
        if len(json.dumps(result, allow_nan=False).encode()) > 512_000:
            raise ValueError("Result byte budget exceeded")

    def present_result(self, owner, run_id, *, interrupted=False):
        """Present saved evidence after interruption, without SQL or another model call."""
        with self._run(owner, run_id) as (db, row):
            if row["state"] == "completed":
                return row
            if row["state"] != "result_saved":
                raise StoreError("result_unavailable")
            result = row["result"]
            if not result["rows"]:
                answer = "No observed rows were found for this analysis."
            elif len(result["rows"]) == 1:
                labels = result.get("column_labels", result["columns"])
                answer = "\n".join(label + ": " + format_cell(result, 0, column)
                                   for label, column in zip(labels, result["columns"], strict=True))
            else:
                answer = f"{len(result['rows'])} result rows are shown in the saved table."
            if interrupted:
                answer = "Answer preparation did not finish. Saved results remain available.\n" + answer
            answer += "\n" + bind_answer("Values are shown in the saved result table.", saved_results(row))
            if row["context"].get("prior_results"):
                answer += "\nEarlier saved analyses are available through Saved analysis."
            return self._change(db, row, "completed", answer=answer, message=None)

    def previous_results(self, owner, row):
        source_id = row["context"].get("last_result_run")
        if not source_id:
            # Existing chats predate the saved-result pointer; no data migration/re-query.
            with self.engine.connect() as db:
                source_id = db.execute(select(runs.c.id).where(
                    runs.c.owner == owner, runs.c.conversation_id == row["conversation_id"],
                    runs.c.turn_index < row["turn_index"], runs.c.context_version == row["context_version"],
                    runs.c.state == "completed", runs.c.query_fingerprint.is_not(None),
                    runs.c.result.is_not(None)).order_by(runs.c.turn_index.desc()).limit(1)).scalar_one_or_none()
            if not source_id:
                return []
            row["context"] = {**row["context"], "last_result_run": source_id}
        source = self.run(owner, source_id)
        if (source["conversation_id"] != row["conversation_id"] or source["turn_index"] >= row["turn_index"]
                or source["context_version"] != row["context_version"]):
            raise StoreError("saved_context_mismatch")
        return saved_results(source)

    def answer(self, owner, run_id, body, *, kind, follow_up=None):
        """Commit model prose only after binding figures to this chat's saved evidence."""
        if not isinstance(body, str):
            raise ValueError("invalid_answer_text")
        with self._run(owner, run_id) as (db, row):
            if row["state"] not in ("accepted", "ready", "result_saved"):
                raise StoreError("answer_not_allowed")
            current = saved_results(row)
            previous = self.previous_results(owner, row)
            if kind not in ("answer", "greeting", "definition", "unavailable"):
                raise ValueError("invalid_answer_kind")
            if current and kind != "answer":
                raise ValueError("saved_results_require_analysis_answer")
            if kind == "answer" and not current and not (previous and "{{previous:" in body):
                raise ValueError("analysis_requires_saved_evidence")
            if kind != "answer" and "{{" in body:
                raise ValueError("nonfinancial_reply_cannot_claim_result_values")
            answer = bind_answer(body, current, previous, follow_up=follow_up)
            references = [m.group(0) for m in REFERENCE.finditer(body)]
            if len(references) > 50:
                raise ValueError("answer_reference_limit")
            self._audit(db, owner, "answer_bound", run_id, kind=kind, references=references,
                        previous_run=row["context"].get("last_result_run") if "{{previous:" in body else None)
            return self._change(db, row, "completed", answer=answer, message=None)


    def stop(self, owner, run_id):
        with self._run(owner, run_id) as (db, row):
            if row["state"] in TERMINAL or row["state"] == "stopping":
                return row
            if row["state"] == "result_saved":
                return self._change(db, row, "completed", answer="Answer preparation stopped. Saved results remain available.", message=None)
            if row["state"] in ("dispatching", "uncertain"):
                return self._change(db, row, "stopping", message=(
                    "Stop requested. Executor termination is not confirmed. This conversation remains blocked."))
            return self._change(db, row, "cancelled", message="Stopped before database dispatch.")

    def reconcile_native(self, owner, run_id, job):
        """Project a trusted native job read; never infer worker loss from application startup.

        Agno owns leases, scheduling and terminal job status. Native completion alone
        does not establish financial success. This method never dispatches work.
        """
        if not isinstance(job, dict) or job.get("status") not in (
                "queued", "running", "paused", "completed", "failed", "cancelled"):
            raise ValueError("A known native job status is required")
        with self._run(owner, run_id) as (db, row):
            if (job.get("id"), job.get("session_id"), job.get("user_id")) != (
                    run_id, row["conversation_id"], owner):
                raise StoreError("native_job_mismatch")
            if job["status"] in ("queued", "running", "paused") or row["state"] in TERMINAL:
                return row
            if row["state"] in ("accepted", "ready"):
                cancelled = job["status"] == "cancelled"
                model_unavailable = "ServiceUnavailableError" in str(job.get("error", ""))
                model_limited = "RateLimitError" in str(job.get("error", ""))
                code = "model_unavailable" if model_unavailable else "model_rate_limited" if model_limited else "execution_ended_without_result"
                message = ("The model is temporarily unavailable. No revenue query was sent. Try a new request shortly."
                           if model_unavailable or model_limited else
                           "Execution ended before database dispatch. No revenue result was saved.")
                return self._change(db, row, "cancelled" if cancelled else "failed",
                                    error_code=None if cancelled else code, message=message)
            if row["state"] in ("dispatching", "stopping"):
                return self._change(db, row, "uncertain", message=(
                    "Execution ended after dispatch. Query status requires reconciliation; no automatic rerun."))
            if row["state"] != "result_saved":
                return row
        return self.present_result(owner, run_id, interrupted=True)

    def event_page(self, owner, run_id, after=-1):
        self.run(owner, run_id)
        with self.engine.connect() as db:
            return [dict(r) for r in db.execute(select(events).where(
                events.c.run_id == run_id, events.c.sequence > after
            ).order_by(events.c.sequence).limit(100)).mappings()]

    def new_session(self, owner, ttl):
        token, csrf = secrets.token_urlsafe(40), secrets.token_urlsafe(32)
        with self.engine.begin() as db:
            db.execute(delete(sessions).where(sessions.c.expires_at <= now()))
            db.execute(insert(sessions).values(token_hash=hashlib.sha256(token.encode()).hexdigest(),
                                               owner=owner, csrf=csrf, expires_at=now() + ttl))
            self._audit(db, owner, "session_created", "development")
        return token, csrf

    def session(self, token):
        with self.engine.connect() as db:
            row = db.execute(select(sessions).where(
                sessions.c.token_hash == hashlib.sha256(token.encode()).hexdigest(),
                sessions.c.expires_at > now())).mappings().first()
            if not row:
                raise StoreError("authentication_required", 401)
            return dict(row)

    def logout(self, token):
        with self.engine.begin() as db:
            db.execute(delete(sessions).where(
                sessions.c.token_hash == hashlib.sha256(token.encode()).hexdigest()))
