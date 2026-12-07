"""Local transcript validation only; these tests do not invoke an inference model."""

import json
import unittest
from copy import deepcopy

from agno.models.message import Message
from agno.run.agent import RunOutput
from agno.run.base import RunStatus

from scripts.qualify_model import reporting_period, verify_output


def transcript():
    calls = [{"id": f"period-{days}", "type": "function", "function": {
        "name": "reporting_period", "arguments": json.dumps({"complete_through": "2026-12-03", "days": days})
    }} for days in (7, 30)]
    return RunOutput(status=RunStatus.completed,
        content="7 days: 2026-11-27 to 2026-12-04 exclusive; 30 days: 2026-11-04 to 2026-12-04 exclusive.",
        messages=[Message(role="assistant", content=None, tool_calls=calls), *[
            Message(role="tool", tool_call_id=f"period-{days}",
                    content=reporting_period("2026-12-03", days)) for days in (7, 30)]])


class ModelQualificationTests(unittest.TestCase):
    def test_matching_tool_identifiers_with_no_assistant_text(self):
        self.assertTrue(verify_output(transcript())["assistant_tool_call_without_text"])

    def test_rejects_incomplete_runs_and_corrupt_evidence(self):
        original = transcript()
        invalid = []
        for status in (RunStatus.running, RunStatus.error, RunStatus.cancelled, RunStatus.paused):
            output = deepcopy(original)
            output.status = status
            invalid.append(output)
        output = deepcopy(original)
        output.messages[1].tool_call_id = "foreign-result"
        invalid.append(output)
        output = deepcopy(original)
        output.messages.append(deepcopy(output.messages[1]))
        invalid.append(output)
        output = deepcopy(original)
        output.messages[1].content = reporting_period("2026-12-02", 7)
        invalid.append(output)
        output = deepcopy(original)
        output.messages[1].tool_call_error = True
        invalid.append(output)
        output = deepcopy(original)
        output.content = "Here are the requested dates."
        invalid.append(output)
        for output in invalid:
            with self.subTest(status=output.status), self.assertRaises(ValueError):
                verify_output(output)

    def test_period_tool_rejects_invalid_business_arguments(self):
        for days in (0, 367, True, "30"):
            with self.subTest(days=days), self.assertRaises(ValueError):
                reporting_period("2026-12-03", days)


if __name__ == "__main__":
    unittest.main()
