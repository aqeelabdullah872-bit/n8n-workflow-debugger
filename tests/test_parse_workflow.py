"""SYNTHETIC tests for parse_workflow.py. Every workflow, run and secret here is made up.

These do not count towards the "three past real failures" acceptance criterion.
Run: python -m unittest discover tests
"""

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.dont_write_bytecode = True
SCRIPT = Path(__file__).parents[1] / "scripts/parse_workflow.py"
sys.path.insert(0, str(SCRIPT.parent))
import parse_workflow as pw  # noqa: E402


def node(name, kind="set", parameters=None, **settings):
    return {"name": name, "type": f"n8n-nodes-base.{kind}", "typeVersion": 1, "parameters": parameters or {}, **settings}


def link(*targets):
    return [{"node": t, "type": "main", "index": 0} for t in targets]


def workflow(nodes, connections, **extra):
    return {"id": "wf1", "name": "SYNTHETIC", "nodes": nodes, "connections": connections, **extra}


def run(*items, start=0, error=None):
    out = {"startTime": start, "data": {"main": [[{"json": i} for i in items]]}}
    return {**out, "error": error} if error else out


def execution(number, run_data, status="error", **extra):
    return {"id": str(number), "workflowId": "wf1", "status": status, "startedAt": f"2026-01-0{number}T10:00:00.000Z",
            "stoppedAt": f"2026-01-0{number}T10:00:01.000Z", "data": {"resultData": {"runData": run_data}}, **extra}


SIMPLE = workflow([node("Start", "manualTrigger"), node("Send", "httpRequest")], {"Start": {"main": [link("Send")]}})


def failure(number, message="Bad request", failed_node="Send", **extra):
    return execution(number, {"Start": [run({"a": 1})], failed_node: [run(start=1, error={"message": message})]}, **extra)


class Base(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        self.count = 0

    def save(self, data):
        self.count += 1
        path = self.folder / f"{self.count}.json"
        path.write_text(data if isinstance(data, str) else json.dumps(data), encoding="utf-8")
        return str(path)

    def analyse(self, flow, failed=(), good=None, show=()):
        return pw.analyse(self.save(flow), [self.save(f) for f in failed], self.save(good) if good else None, show)

    def topics(self, report, name):
        return [c["topic"] for c in report["checks"] if c["node"] == name]


class Parsing(Base):
    def test_rejects_unusable_input(self):
        for bad in ("{not json", "[]", "3", {"nodes": "x"}, {"nodes": [{}]}, {"nodes": [], "connections": []}):
            with self.subTest(bad=bad), self.assertRaises(pw.InputError):
                self.analyse(bad)

    def test_accepts_bom_list_and_wrapped_exports(self):
        for good in ("\ufeff" + json.dumps(SIMPLE), [SIMPLE], {"workflow": SIMPLE}):
            self.assertEqual(self.analyse(good)["triggers"], ["Start"])

    def test_execution_file_alone_is_enough(self):
        """Layout of GET /api/v1/executions/{id}?includeData=true, per n8n's API docs."""
        run_file = failure(1, workflowData=SIMPLE, workflowVersionId="v1")
        report = self.analyse(run_file, [run_file])
        self.assertEqual(report["paths"], ["Start -> Send"])
        self.assertEqual(report["failed_executions"][0]["workflow_version"], "v1")

    def test_packed_execution_data_is_refused(self):
        with self.assertRaisesRegex(pw.InputError, "packed"):
            self.analyse(SIMPLE, [{"id": "1", "data": "[{}]"}])

    def test_command_line_is_read_only_deterministic_and_handles_unicode(self):
        flow = self.save(workflow([node("بداية 🚀", "manualTrigger")], {}))
        before = Path(flow).read_bytes()
        outputs = [subprocess.run([sys.executable, "-B", str(SCRIPT), flow], capture_output=True) for _ in range(2)]
        self.assertEqual(outputs[0].returncode, 0, outputs[0].stderr)
        self.assertEqual(outputs[0].stdout, outputs[1].stdout)
        self.assertIn("بداية 🚀", outputs[0].stdout.decode("utf-8"))
        self.assertEqual(Path(flow).read_bytes(), before)
        self.assertEqual(len(list(self.folder.iterdir())), 1)

    def test_command_line_reports_bad_input(self):
        result = subprocess.run([sys.executable, "-B", str(SCRIPT), self.save("{")], capture_output=True, text=True)
        self.assertEqual(result.returncode, 1)
        self.assertIn("not valid JSON", result.stderr)
        self.assertNotIn("Traceback", result.stderr)


class Connections(Base):
    def test_branches_and_error_path(self):
        report = self.analyse(workflow(
            [node("Hook", "webhook"), node("Check", "if"), node("Yes"), node("No", onError="continueErrorOutput"),
             node("Alert")],
            {"Hook": {"main": [link("Check")]}, "Check": {"main": [link("Yes"), link("No")]},
             "No": {"main": [[], link("Alert")]}}))
        self.assertEqual(report["paths"], ["Hook -> Check -[true]-> Yes",
                                           "Hook -> Check -[false]-> No -[error]-> Alert"])
        self.assertEqual(report["checks"], [])

    def test_switch_and_loop_labels(self):
        switch = node("S", "switch", {"rules": {"values": [{"outputKey": "Hot"}, {}]},
                                      "options": {"fallbackOutput": "extra"}}, onError="continueErrorOutput")
        self.assertEqual([pw.output_label(switch, i) for i in range(5)],
                         ["Hot", "output 1", "fallback", "error", "output 4"])
        by_expression = node("S", "switch", {"mode": "expression", "numberOutputs": "={{ 3 }}"})
        self.assertEqual(pw.output_label(by_expression, 0), "output 0")
        loop = {**node("L", "splitInBatches"), "typeVersion": 3}
        self.assertEqual([pw.output_label(loop, i) for i in range(2)], ["done", "loop"])

    def test_loop_ends(self):
        report = self.analyse(workflow([node("Start", "manualTrigger"), node("A"), node("B")],
                                       {"Start": {"main": [link("A")]}, "A": {"main": [link("B")]},
                                        "B": {"main": [link("A")]}}))
        self.assertEqual(report["paths"], ["Start -> A -> B -> A (loops back)"])

    def test_many_paths_are_capped(self):
        names = [f"N{i}" for i in range(12)]
        nodes = [node("N0", "manualTrigger")] + [node(n) for n in names[1:]] + [node(n + "b") for n in names]
        links = {}
        for a, b in zip(names, names[1:]):
            links[a] = links[a + "b"] = {"main": [link(b, b + "b")]}
        report = self.analyse(workflow(nodes, links))
        self.assertEqual((len(report["paths"]), report["paths_truncated"]), (pw.MAX_PATHS, True))

    def test_broken_null_and_unreachable(self):
        report = self.analyse(workflow([node("Start", "manualTrigger"), node("Lonely")],
                                       {"Start": {"main": [None, link("Gone"), [{"node": ["odd"]}]]}}))
        self.assertEqual(report["broken_connections"][0]["missing_nodes"], ["Gone"])
        self.assertIn("broken connection", self.topics(report, "Start"))
        self.assertIn("unreachable node", self.topics(report, "Lonely"))

    def test_ai_helpers_are_reachable_and_disabled_trigger_is_not_a_start(self):
        helper = {"Model": {"ai_languageModel": [[{"node": "Agent", "type": "ai_languageModel", "index": 0}]]}}
        nodes = [node("Start", "manualTrigger"), node("Agent", "agent"),
                 node("Model", "lmChat", {"x": "={{ $('Start').item.json.a }}"})]
        self.assertEqual(self.analyse(workflow(nodes, {"Start": {"main": [link("Agent")]}, **helper}))["checks"], [])
        nodes[0]["disabled"] = True
        self.assertIn("no trigger", self.topics(self.analyse(workflow(nodes, helper)), None))


class CommonCauses(Base):
    def test_settings_checks(self):
        report = self.analyse(workflow(
            [node("Hook", "webhook", {"responseMode": "responseNode"}), node("A", retryOnFail=True),
             node("B", continueOnFail=True), node("Join", "merge", {"mode": "append"}),
             node("Last", onError="continueErrorOutput")],
            {"Hook": {"main": [link("A", "B")]}, "A": {"main": [link("Join", "Last")]}, "B": {"main": [link("Last")]}}))
        self.assertEqual(self.topics(report, "Hook"), ["webhook response"])
        self.assertEqual(self.topics(report, "A"), ["retries"])
        self.assertEqual(self.topics(report, "B"), ["silent failure"])
        self.assertEqual(self.topics(report, "Join"), ["merge mode"])
        self.assertEqual(self.topics(report, "Last"), ["silent failure", "repeated runs"])

    def test_disabled_nodes_raise_no_checks(self):
        flow = workflow([node("Start", "manualTrigger"),
                         node("Off", disabled=True, retryOnFail=True, onError="continueRegularOutput")],
                        {"Start": {"main": [link("Off")]}})
        self.assertEqual(self.analyse(flow)["checks"], [])

    def test_expressions(self):
        report = self.analyse(workflow(
            [node("Start", "manualTrigger"),
             node("Use", parameters={"list": [{"v": "={{ $('Start').item.json.id }}"}], "gone": '={{ $node["Old"].json.x }}',
                                     "later": "={{ $('Later').first().json.x }}", "plain": "no {{ expression }}"}),
             node("Later", "code", {"jsCode": "return $('Start').all()"})],
            {"Start": {"main": [link("Use")]}, "Use": {"main": [link("Later")]}}))
        self.assertEqual([(e["parameter"], e["references"]) for e in report["expressions"]],
                         [("list[0].v", ["Start"]), ("gone", ["Old"]), ("later", ["Later"]), ("jsCode", ["Start"])])
        details = [c["detail"] for c in report["checks"]]
        self.assertEqual(len(details), 2)
        self.assertIn("'Old', which does not exist", details[0])
        self.assertIn("'Later', which does not run before", details[1])


class Executions(Base):
    def test_first_difference_from_good_run(self):
        good = execution(1, {"Start": [run({"a": 1})], "Send": [run({"ok": True}, start=1)]}, "success")
        bad = execution(2, {"Send": [run(start=1, error={"message": "Bad"})], "Start": [run({"a": [1]}, {"a": [2]})]})
        report = self.analyse(SIMPLE, [bad], good)
        differences = report["differences_from_good"][0]["in_run_order"]
        self.assertEqual([d["node"] for d in differences], ["Start", "Send"])
        self.assertEqual(differences[0]["changes"]["items_per_output"], {"good": [1], "failed": [2]})
        self.assertEqual(differences[0]["changes"]["fields"], {"good": {"a": "int"}, "failed": {"a": "list"}})

    def test_same_error_three_times(self):
        summary = self.analyse(SIMPLE, [failure(1, "Row 5 bad"), failure(3, "Row 7 bad"), failure(2, "Row 6 bad")])["failure_summary"]
        self.assertEqual(summary["three_failure_report"], "due")
        self.assertEqual(summary["latest_three"], ["3", "2", "1"])
        self.assertEqual(len(summary["error_groups"]), 1)
        self.assertIn("not proof", summary["note"])

    def test_three_different_errors_stay_separate(self):
        runs = [failure(1, "Timeout"), failure(2, "Bad request"), failure(3, "Timeout", "Start")]
        self.assertEqual(len(self.analyse(SIMPLE, runs)["failure_summary"]["error_groups"]), 3)

    def test_report_facts_are_present(self):
        run_ = self.analyse(SIMPLE, [failure(1)])["failed_executions"][0]
        self.assertEqual((run_["execution_id"], run_["started_at"], run_["failures"]),
                         ("1", "2026-01-01T10:00:00.000Z", [{"node": "Send", "message": "Bad request"}]))

    def test_duplicates_retries_and_silent_failures_are_counted_honestly(self):
        report = self.analyse(SIMPLE, [failure(1), failure(1), failure(2, retryOf="1")])
        self.assertEqual(report["failure_summary"]["distinct_executions"], 2)
        self.assertEqual(report["failure_summary"]["independent_failures"], 1)
        self.assertEqual(report["failure_summary"]["three_failure_report"], "not due")
        self.assertIn("counted once", report["warnings"][0])
        silent = self.analyse(SIMPLE, [failure(1), failure(2), execution(3, {"Start": [run()]}, "success")])
        self.assertIn("only if the user confirms", silent["failure_summary"]["three_failure_report"])
        self.assertEqual(silent["failure_summary"]["need_user_confirmation"], ["3"])

    def test_mixed_workflows_are_rejected(self):
        with self.assertRaisesRegex(pw.InputError, "different workflows"):
            self.analyse(SIMPLE, [failure(1), {**failure(2), "workflowId": "other"}])

    def test_missing_data_is_stated(self):
        report = self.analyse(SIMPLE, [{"id": 7, "status": "error"}])
        self.assertEqual(report["failed_executions"][0]["started_at"], "not available")
        self.assertFalse(report["failed_executions"][0]["data_available"])
        self.assertEqual(len(report["warnings"]), 2)

    def test_top_level_error_and_items_carrying_errors(self):
        crashed = execution(1, {"Start": [run({"error": "hidden"})]})
        crashed["data"]["resultData"].update(error={"message": "Boom"}, lastNodeExecuted="Send")
        run_ = self.analyse(SIMPLE, [crashed])["failed_executions"][0]
        self.assertEqual(run_["failures"], [{"node": "Send", "message": "Boom"}])
        self.assertEqual(run_["nodes"][0]["items_carrying_errors"], 1)


class Redaction(Base):
    # Made-up values, assembled so that scanners do not mistake them for live keys.
    SECRETS = ["sk-" + "test1234567890abcd", "ghp_" + "a1" * 12, "123456789:" + "Ab3" * 12, "eyJ" + "hbGci.eyJzdWIi.c2ln",
               "AIza" + "Sy12" * 8, "hunter2", "correct horse battery", "jane.doe@example.com", "+971 50 123 4567",
               "971501234567", "Jane Doe", "12 Palm Street"]

    def assert_clean(self, report):
        text = json.dumps(report, ensure_ascii=False)
        for secret in self.SECRETS:
            self.assertNotIn(secret, text)
        return text

    def test_nothing_sensitive_is_printed_anywhere(self):
        s = self.SECRETS
        parameters = {
            "url": f"https://admin:hunter2@example.com/bot{s[2]}/send?key={s[4]}&to={s[9]}",
            "headers": {"parameters": [{"name": "Authorization", "value": f"Bearer {s[0]}"},
                                       {"name": "X-Api-Key", "value": "hunter2"}]},
            "password": "hunter2", "auth": f"=Bearer {s[1]} {{{{ $json.id }}}}",
            "apiToken": "={{ $json.token || 'hunter2' }}",
            "body": f'={{"phone": "{s[8]}", "id": "{{{{ $json.id }}}}"}}',
            "jsCode": f"const API_KEY = 'correct horse battery'; const jwt = '{s[3]}'; const token = $json.token",
        }
        item = {"name": "Jane Doe", "Email": s[7], "phone": 971501234567, "shipping_address": {"line": "12 Palm Street"},
                "note": f"call {s[8]} or {s[7]}", s[7]: "key", "number": 971501234567}
        error = {"message": f'401 {{\\"apiKey\\":\\"hunter2\\"}} password=hunter2 Bearer {s[0]}',
                 "description": "x" * 290 + f" {s[0]} {s[7]}"}
        flow = workflow([node("Start", "manualTrigger"),
                         node(f"Send to {s[7]}", "httpRequest", parameters,
                              credentials={"httpBasicAuth": {"id": "1", "name": "Jane Doe"}})],
                        {"Start": {"main": [link(f"Send to {s[7]}")]}}, pinData={"Start": [{"json": item}]})
        bad = execution(1, {"Start": [run(item)], f"Send to {s[7]}": [run(item, start=1, error=error)]})
        self.assert_clean(self.analyse(flow, [bad], bad))
        text = self.assert_clean(self.analyse(flow, [bad], show=["Start", f"Send to {s[7]}"]))
        self.assertIn("$json.token", text)  # expression paths survive, they are evidence
        self.assertIn("{{ $json.id }}", text)

    def test_headers_and_json_stored_as_text(self):
        for text in ("Cookie: sid=abc123; theme=hunter2", "Authorization: Token hunter2",
                     "Authorization:Token hunter2", "authorization=Token hunter2", "Set-Cookie:a=b; c=hunter2",
                     "curl -u bob:hunter2 https://example.com",
                     '{"name": "Jane Doe", "inner": "{\\"password\\": \\"hunter2\\"}"}'):
            with self.subTest(text=text):
                self.assert_clean(pw.redact_data({"body": text}))

    def test_evidence_is_kept(self):
        kept = {"id": 5, "status": "new", "email": "", "phone": None, "total_tokens": 900, "date": "2026-12-26T19:41:11.399Z"}
        self.assertEqual(pw.redact_data(kept), kept)
        self.assertEqual(pw.redact_data({"fields": [{"name": "email", "value": "={{ $('My Node').item.json.email }}"}]}, True),
                         {"fields": [{"name": "email", "value": "={{ $('My Node').item.json.email }}"}]})

    def test_duplicates_stay_visible(self):
        a, b, c = (pw.redact_data({"email": e})["email"] for e in ("a@x.com", "a@x.com", "b@x.com"))
        self.assertEqual(a, b)
        self.assertNotEqual(a, c)

    def test_long_execution_ids_are_kept(self):
        report = self.analyse(SIMPLE, [{**failure(1), "id": "123456789"}])
        self.assertEqual(report["failed_executions"][0]["execution_id"], "123456789")
        self.assertEqual(report["failure_summary"]["latest_three"], ["123456789"])

    def test_a_crash_does_not_print_data(self):
        with mock.patch.object(pw, "analyse", side_effect=ValueError("hunter2")), \
                mock.patch.object(sys, "argv", ["x", "y"]), mock.patch.object(sys, "stdout"), \
                self.assertRaises(SystemExit) as caught:
            pw.main()
        self.assertIn("unexpected ValueError", str(caught.exception))
        self.assertNotIn("hunter2", str(caught.exception))

    def test_error_messages_about_bad_input_do_not_leak(self):
        with self.assertRaises(pw.InputError) as caught:
            self.analyse('{"password": "hunter2"')
        self.assertNotIn("hunter2", str(caught.exception))


if __name__ == "__main__":
    unittest.main()
