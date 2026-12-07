"""Prepare reproducible synthetic Kenya telecom revenue data.

This writes data only. It does not connect to a database, provision resources,
or create an alternative application query path.
"""

import hashlib
import json
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SERVICES = [
    ("mobile_money", "consumer_payments", "fee", "24000000.1250000"),
    ("mobile_money", "business_payments", "fee", "18000000.0000000"),
    ("mobile_money", "withdrawals", "fee", "8000000.0000000"),
    ("mobile_money", "reversal", "fee", "-50000.1250000"),
    ("voice", "outgoing", "prepaid", "18000000.0000000"),
    ("voice", "outgoing", "postpaid", "7000000.0000000"),
    ("mobile_data", "bundles", "prepaid", "16000000.1000000"),
    ("mobile_data", "bundles", "postpaid", "5000000.2000000"),
    ("messaging", "person_to_person", "prepaid", "1000000.0000000"),
    ("messaging", "person_to_person", "postpaid", "200000.0000000"),
    ("fixed", "home_broadband", "subscription", "5000000.0000000"),
    ("fixed", "enterprise", "subscription", "2000000.0000000"),
]


def generate(destination):
    context = json.loads((ROOT / "content/synthetic-telecom-ke/context.json").read_text())
    fixture = context["fixture"]
    day, end = date.fromisoformat(fixture["start"]), date.fromisoformat(fixture["end_exclusive"])
    records = []
    while day < end:
        # Stable weekly demand variation and a known year uplift. These are fictional factors,
        # not an estimate of any real company's revenue or causal business drivers.
        factor = Decimal(100 + day.weekday() + (10 if day.year == 2026 else 0)) / 100
        for kind, subtype, payment, base in SERVICES:
            value = format((Decimal(base) * factor).quantize(Decimal("0.0000001")), "f")
            if day.isoformat() == fixture["partial_day"] and kind == "mobile_data" and payment == "postpaid":
                value = None
            records.append({"revenue_date": day.isoformat(), "revn_type": kind, "revn_subtype": subtype,
                            "payment_type": payment, "inserted_at": fixture["watermark"], "net_revenue": value})
        day += timedelta(days=1)
    data = ("\n".join(json.dumps(r, separators=(",", ":")) for r in records) + "\n").encode()
    destination.write_bytes(data)
    evidence = {"synthetic": True, "context_version": context["version"], "rows": len(records),
                "data_sha256": hashlib.sha256(data).hexdigest(), "complete_through": fixture["complete_through"],
                "partial_day": fixture["partial_day"], "watermark": fixture["watermark"]}
    destination.with_suffix(".manifest.json").write_text(json.dumps(evidence, indent=2) + "\n")
    return evidence


if __name__ == "__main__":
    destination = ROOT / ".local/fixtures/telecom_ke.jsonl"
    destination.parent.mkdir(parents=True, exist_ok=True)
    print(json.dumps(generate(destination), indent=2))
