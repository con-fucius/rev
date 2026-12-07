"""Explicit database operations, separate from normal web startup."""

import argparse
import json
from pathlib import Path

from rev.app_config import Settings
from rev.app_store import Store
from rev.business_context import load_package


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("operation", choices=["config-check", "migrate", "disable-queries", "content-list", "content-import", "content-export", "content-activate", "diagnostic-grant", "diagnostic-revoke"])
    parser.add_argument("value", nargs="?")
    parser.add_argument("--expected-active")
    parser.add_argument("--output", type=Path)
    parser.add_argument("--subject")
    parser.add_argument("--minutes",type=int,default=5)
    parser.add_argument("--reason",default="")
    args = parser.parse_args()
    settings = Settings.from_env()
    if args.operation == "config-check":
        package, _ = load_package(settings.content_path) if settings.content_path is not None else load_package()
        if settings.environment != "development" and (settings.content_path is None
                or package["context"]["synthetic"] or not settings.organization_identity):
            parser.error("UAT/production requires approved content and company identity configuration")
        if settings.organization_identity:
            from rev.identity import IdentityVerifier
            IdentityVerifier(settings)
        print("Application configuration and content validated. Service connections require runtime qualification.")
        return
    if args.operation == "migrate" and settings.environment != "development" and settings.content_path is None:
        parser.error("UAT/production migration requires reviewed REVENUE_CONTENT_PATH")
    store = Store(settings.database_url, content_root=settings.content_path)
    if args.operation == "migrate":
        store.migrate()
        from agno.db.postgres import PostgresDb
        from rev.native_runtime import provision_native

        native = PostgresDb(db_engine=store.engine, db_schema="public", create_schema=False)
        try:
            provision_native(native)
        finally:
            native.db_engine.dispose()
        print("Application schema version 3 applied; existing content activation preserved.")
    elif args.operation == "disable-queries":
        store.set_queries_enabled("local-operator", False)
        print("New query dispatch disabled. History and saved results retained.")
    elif args.operation == "content-list":
        print(json.dumps(store.list_content(), indent=2))
    elif args.operation == "content-import":
        if not args.value:
            parser.error("content-import requires a package JSON file or reviewed package directory")
        path = Path(args.value)
        if path.is_dir():
            package, _ = load_package(path)
        else:
            if path.stat().st_size > 40_000:
                parser.error("content import file exceeds 40 KB")
            package = json.loads(path.read_text(encoding="utf-8"))
        print("Saved content version: " + store.import_content("local-operator", package))
    elif args.operation == "content-export":
        if not args.output:
            parser.error("content-export requires --output; protected content is not printed")
        record = store.content(args.value)
        args.output.write_text(json.dumps(record["package"], ensure_ascii=False, separators=(",", ":")) + "\n", encoding="utf-8")
        with store.engine.begin() as db:
            store._audit(db, "local-operator", "content_exported", record["version"])
        print("Business content exported.")
    elif args.operation.startswith("diagnostic-"):
        if not args.value or args.subject not in settings.diagnostic_users or not args.reason or not 1 <= args.minutes <= 30:
            parser.error("Diagnostics require one run, an allowlisted --subject, --reason and1–30 --minutes")
        store.diagnostic_access(args.subject,args.value,actor="deployment-operator",
            seconds=args.minutes*60 if args.operation=="diagnostic-grant" else 0,reason=args.reason)
        print("Scoped diagnostic access updated and audited.")
    else:
        if not args.value or not args.expected_active:
            parser.error("content-activate requires a version and --expected-active")
        print("Active content version: " + store.activate_content("local-operator", args.value, args.expected_active))
    store.engine.dispose()


if __name__ == "__main__":
    main()
