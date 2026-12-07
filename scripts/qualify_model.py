"""Real Agno -> local LiteLLM -> Gemini tool/stream qualification, synthetic data only.

Requires an already configured gateway and an explicitly unbilled Gemini project.
Does not qualify MCP, Doris, persistence, worker recovery or production readiness.
"""

import asyncio
import json
import logging
import os
from datetime import date
from pathlib import Path

import httpx
import yaml
from agno.agent import Agent
from agno.models.openai.like import OpenAILike
from agno.run.agent import RunOutput
from agno.run.base import RunStatus
from dotenv import load_dotenv

from rev.business_context import last_complete_days

ROOT = Path(__file__).resolve().parent.parent
BASE_URL = "http://127.0.0.1:4000"


class PreflightBlocked(ValueError):
    """A safe configuration instruction, containing no upstream response."""


def reporting_period(complete_through: str, days: int) -> str:
    """Resolve completed Africa/Nairobi reporting dates. End is exclusive.

    Args:
        complete_through: Last completely loaded reporting date, ISO YYYY-MM-DD.
        days: Number of completed days, from 1 through 366.
    """
    start, end = last_complete_days(date.fromisoformat(complete_through), days)
    return json.dumps({"start": start.isoformat(), "end_exclusive": end.isoformat(),
                       "timezone": "Africa/Nairobi"})


def verify_output(output: RunOutput) -> dict:
    if output.status != RunStatus.completed or not isinstance(output.content, str):
        raise ValueError("Model did not finish with text")
    calls, replies = {}, {}
    for message in output.messages or []:
        if message.role == "assistant":
            for call in message.tool_calls or []:
                call_id = call.get("id")
                if not call_id or call_id in calls:
                    raise ValueError("Missing or repeated assistant tool-call identifier")
                calls[call_id] = call
        elif message.role == "tool":
            if message.tool_call_error or not message.tool_call_id or message.tool_call_id in replies:
                raise ValueError("Missing or repeated tool-result identifier")
            replies[message.tool_call_id] = message
    if len(calls) != 2 or set(calls) != set(replies):
        raise ValueError("Expected two tool calls with matching results")
    expected = {json.dumps(json.loads(reporting_period("2026-12-03", days)), sort_keys=True) for days in (7, 30)}
    actual = set()
    for call_id, call in calls.items():
        function = call["function"]
        arguments = json.loads(function["arguments"])
        if function["name"] != "reporting_period" or arguments not in (
            {"complete_through": "2026-12-03", "days": 7},
            {"complete_through": "2026-12-03", "days": 30},
        ):
            raise ValueError("Unexpected tool or arguments")
        actual.add(json.dumps(json.loads(replies[call_id].content), sort_keys=True))
    if actual != expected or any(day not in output.content for day in ("2026-11-04", "2026-11-27", "2026-12-04")):
        raise ValueError("Reporting periods did not survive the tool conversation")
    return {"tool_calls": len(calls), "matching_result_ids": True, "periods_verified": True,
            "assistant_tool_call_without_text": any(
                m.role == "assistant" and m.tool_calls and not m.content for m in output.messages or [])}


async def qualify():
    report_path = ROOT / ".local/model-qualification.json"
    report_path.write_text(json.dumps({"scope": "model preflight only; no inference verified",
                                      "passed": False, "state": "blocked"}) + "\n")
    load_dotenv(ROOT / ".env", override=False)
    if not os.getenv("GEMINI_API_KEY"):
        raise PreflightBlocked("Set GEMINI_API_KEY in ignored .env first")
    configured = yaml.safe_load((ROOT / ".local/gateway.yaml").read_text())
    models = configured.get("model_list", [])
    if len(models) != 1 or models[0]["model_name"] != "revenue-primary":
        raise PreflightBlocked("Configure the explicit Gemini gateway route before qualification")
    resolved = models[0]["litellm_params"]["model"]
    if not resolved.startswith("gemini/"):
        raise PreflightBlocked("Only the configured synthetic Gemini development route is authorized")
    config = json.loads((ROOT / ".local/runtime.json").read_text())
    admin = {"Authorization": "Bearer " + config["gateway_admin_key"]}
    report = {"scope": "real Agno model tools and streaming only; no MCP or Doris", "passed": False,
              "configured_model": resolved, "checks": []}
    token = None
    try:
        async with httpx.AsyncClient(base_url=BASE_URL, timeout=10, trust_env=False) as control:
            try:
                response = await control.post("/key/generate", headers=admin, json={
                    "duration": "10m", "models": ["revenue-primary"],
                    "allowed_routes": ["/v1/models", "/v1/chat/completions", "/chat/completions"],
                    "object_permission": {"mcp_servers": []}})
                response.raise_for_status()
                token = response.json()["key"]
                async with httpx.AsyncClient(trust_env=False, timeout=60) as transport:
                    for stream in (False, True):
                        model = OpenAILike(id="revenue-primary", api_key=token,
                            base_url=BASE_URL + "/v1", max_retries=0, timeout=60, http_client=transport)
                        agent = Agent(model=model, tools=[reporting_period], tool_call_limit=2,
                            retries=0, telemetry=False, debug_mode=False,
                            instructions="Use reporting_period for both requested periods. Do not calculate dates yourself.")
                        prompt = ("Synthetic development check: last loaded date is 2026-12-03. "
                                  "Call reporting_period once for 7 days and once for 30 days. "
                                  "Return both exact start and end_exclusive ISO dates; label the end exclusive.")
                        async with asyncio.timeout(120):
                            if stream:
                                output = None
                                events = 0
                                async for event in agent.arun(prompt, stream=True, stream_events=True, yield_run_output=True):
                                    events += 1
                                    if isinstance(event, RunOutput):
                                        output = event
                                if output is None or events < 2:
                                    raise ValueError("Stream did not return its final run output")
                            else:
                                output = await agent.arun(prompt)
                        report["checks"].append({"stream": stream, **verify_output(output)})
                report["passed"] = True
            finally:
                if token:
                    response = await control.post("/key/delete", headers=admin, json={"keys": [token]})
                    response.raise_for_status()
                    response = await control.get("/v1/models", headers={"Authorization": "Bearer " + token})
                    if response.status_code != 401:
                        raise ValueError("Temporary credential revocation was not confirmed")
                    report["credential_revoked"] = True
    except BaseException:
        report["passed"] = False
        raise
    finally:
        report_path.write_text(json.dumps(report, indent=2) + "\n")
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    # Provider exceptions may contain request bodies. This command reports safe error types only.
    logging.disable(logging.CRITICAL)
    try:
        asyncio.run(qualify())
    except PreflightBlocked as exc:
        print(f"Model qualification blocked: {exc}")
        raise SystemExit(2) from None
    except Exception as exc:
        print(f"Model qualification did not pass ({type(exc).__name__}); no raw provider error printed.")
        raise SystemExit(1) from None
