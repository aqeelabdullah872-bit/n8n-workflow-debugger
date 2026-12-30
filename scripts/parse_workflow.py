#!/usr/bin/env python3
"""Map an n8n workflow export and compare its executions. Read-only.

Prints redacted JSON to stdout. Reports facts and things to check, not causes.

  parse_workflow.py workflow.json
  parse_workflow.py workflow.json --failed bad1.json bad2.json --good good.json
  parse_workflow.py workflow.json --failed bad.json --show-node "Node A" "Node B"
"""

import argparse
import json
import re
import sys

MAX_PATHS = 50
MAX_ITEMS = 3
MAX_TEXT = 300


class InputError(Exception):
    """The input cannot be used. The message never contains file contents."""


# ---------------------------------------------------------------- redaction

SECRET_WORDS = ("password", "passwd", "passphrase", "secret", "token", "apikey", "authorization",
                "cookie", "privatekey", "accesskey", "signature", "bearer", "jwt")
SECRET_KEYS = {"auth", "credentials", "otp", "pin", "cvv", "sessionid", "pwd"}
PERSONAL_WORDS = ("email", "phone", "mobile", "address", "birth", "passport", "iban")
PERSONAL_KEYS = {"name", "ssn", "dob", "nationalid", "emiratesid", "whatsapp"} | {
    who + "name" for who in ("first", "last", "middle", "full", "sur", "customer", "contact", "client",
                             "user", "lead", "guest", "patient", "owner", "display", "profile", "sender",
                             "recipient", "your")}

_REFERENCE = r"(?:\{\{|\$json\b|\$node\b|\$input\b|\$item|\$env\b|\$vars\b|\$secrets\b|\$\()"
KEY_VALUE = re.compile(
    r"""(?ix) ( [\w-]* (?:password|passwd|passphrase|secret|token|api[_-]?key|access[_-]?key
                          |private[_-]?key|authorization|cookie|signature|pwd)
                \\?["']? \s* (?:=(?!=)|:) \s* )
        (?! \\?["']? (?:\[REDACTED|=?%s|(?:bearer|basic)\s) )
        (?: \\?(["'])(.*?)\\?\2 | [^\s"'\\,;&}<]+ )""" % _REFERENCE)
TEXT_PATTERNS = [
    ("private key", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?(?:-----END [A-Z ]*PRIVATE KEY-----|\Z)", re.S)),
    ("login", re.compile(r"(?<=://)[^/\s:@]+:[^/\s@]+(?=@)|(?<=-u )[^\s:]+:\S+")),
    ("secret", re.compile(r"(?i)(?:(?<=\bcookie:)|(?<=\bcookie=)) *[^\s\"'={][^\n\"']*")),
    ("secret", re.compile(r"(?i)(?:(?<=\bauthorization:)|(?<=\bauthorization=)) *[^\s\"',;={}][^\n\"',;{}]*")),
    ("token", re.compile(r"(?i)(?<=\bbearer )\s*[\w.~+/=-]{6,}|(?<=\bbasic )\s*[\w.~+/=-]{8,}")),
    ("token", re.compile(r"\beyJ[\w-]+\.[\w-]+(?:\.[\w-]*)?")),
    ("token", re.compile(r"\d{6,}:[\w-]{30,}")),
    ("token", re.compile(r"\b(?:sk|pk|rk)[-_][\w-]{8,}|\bgh[pousr]_\w{16,}|\bxox[a-z]-[\w-]{8,}"
                         r"|\bAKIA[0-9A-Z]{12,}|\bAIza[\w-]{20,}|\bEAA\w{16,}|\bapify_api_\w+")),
    ("token", re.compile(r"(?i)(?<=[?&]key=)[^&\s\"'{\[]+|(?<=[?&]sig=)[^&\s\"'{\[]+|(?<=[?&]code=)[^&\s\"'{\[]+")),
    ("email", re.compile(r"[\w.+%-]+@[\w-]+(?:\.[\w-]+)+")),
    ("token", re.compile(r"(?<![\w-])(?=[\w-]*\d)(?=[\w-]*[A-Za-z])[\w-]{28,}(?![\w-])")),
    ("token", re.compile(r"(?<![\w+/])(?=[\w+/]*\d)(?=[\w+/]*[a-z])(?=[\w+/]*[A-Z])[A-Za-z0-9+/]{40,}={0,2}")),
    ("phone or number", re.compile(r"(?<![\w.])(?!\d{4}-\d\d-\d\d)\+?\(?\d[\d\s().-]{6,}\d(?!\w)")),
]
# Identifiers the report needs. They are only exempt when they look like an id.
ID_FIELDS = {"execution_id", "workflow_id", "workflow_version", "retry_of", "latest_three", "executions", "id"}

_seen = {}


def mask(value, kind):
    """The same value always gets the same number, so duplicates stay visible."""
    number = _seen.setdefault(json.dumps(value, sort_keys=True, default=str), len(_seen) + 1)
    return f"[REDACTED {kind} #{number}]"


def redact_text(text):
    for kind, pattern in TEXT_PATTERNS:
        def replace(match, kind=kind):
            if kind.startswith("phone") and sum(c.isdigit() for c in match[0]) < 8:
                return match[0]
            return mask(match[0], kind)
        text = pattern.sub(replace, text)
    return KEY_VALUE.sub(lambda m: m[1] + mask(m[3] or m[0][len(m[1]):], "secret"), text)


def key_kind(key, in_parameters):
    key = re.sub(r"[\W_]", "", str(key)).lower()
    if key in SECRET_KEYS or (any(w in key for w in SECRET_WORDS) and not key.endswith("tokens")):
        return "secret"
    if in_parameters and key == "name":  # a setting's label, not a person
        return None
    if key in PERSONAL_KEYS or any(w in key for w in PERSONAL_WORDS):
        return "personal"
    return None


def redact_sensitive(value, kind):
    """Mask a value found under a sensitive key. Empty values stay: missing data is evidence."""
    if value is None or isinstance(value, bool) or value in ("", [], {}):
        return value
    if isinstance(value, str) and value.startswith("=") and "{{" in value:
        # Keep expression paths, mask the literal text around and inside them.
        parts = re.split(r"(\{\{.*?\}\})", value[1:], flags=re.S)
        return "=" + "".join(
            re.sub(r"""(\$\(\s*|\[\s*)?(["'`])(.*?)\2""",
                   lambda m: m[0] if m[1] or not re.search(r"\w", m[3]) else m[2] + mask(m[3], kind) + m[2], part, flags=re.S)
            if part.startswith("{{") else (mask(part, kind) if part.strip() else part)
            for part in parts)
    return mask(value, f"{kind} {type(value).__name__}")


def redact_data(value, in_parameters=False):
    if isinstance(value, dict):
        label = value.get("name", value.get("key"))
        pair_kind = key_kind(label, False) if "value" in value and isinstance(label, str) else None
        out = {}
        for key, inner in value.items():
            kind = pair_kind if key == "value" and pair_kind else key_kind(key, in_parameters)
            out[redact_text(str(key))] = (redact_sensitive(inner, kind) if kind
                                          else redact_data(inner, in_parameters))
        return out
    if isinstance(value, list):
        return [redact_data(inner, in_parameters) for inner in value]
    if isinstance(value, str):
        if value.lstrip()[:1] in ("{", "["):  # JSON stored as text, such as a raw webhook body
            try:
                return json.dumps(redact_data(json.loads(value), in_parameters), ensure_ascii=False)
            except (ValueError, RecursionError):
                pass
        return redact_text(value)
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        text = redact_text(str(value))
        return value if text == str(value) else text
    return value


def scrub(value, field=None):
    """Last pass over everything printed."""
    if isinstance(value, dict):
        return {redact_text(str(k)): scrub(v, k) for k, v in value.items()}
    if isinstance(value, list):
        return [scrub(v, field) for v in value]
    if isinstance(value, str) and not (field in ID_FIELDS and re.fullmatch(r"[\w-]{1,64}", value)):
        return redact_text(value)
    return value


# ------------------------------------------------------------------ loading

def load(path):
    try:
        with open(path, encoding="utf-8-sig") as handle:
            data = json.load(handle)
    except json.JSONDecodeError as error:
        raise InputError(f"{path}: not valid JSON (line {error.lineno}, column {error.colno})") from None
    except UnicodeDecodeError:
        raise InputError(f"{path}: not UTF-8 text") from None
    except RecursionError:
        raise InputError(f"{path}: nested too deeply") from None
    except OSError as error:
        raise InputError(f"{path}: {error.strerror}") from None
    if isinstance(data, list) and len(data) == 1:
        data = data[0]
    if not isinstance(data, dict):
        raise InputError(f"{path}: expected one JSON object")
    return data


def as_dict(value):
    return value if isinstance(value, dict) else {}


def as_list(value):
    return value if isinstance(value, list) else []


def load_workflow(path):
    data = load(path)
    if "nodes" not in data:  # an execution file carries the workflow as it was when it ran
        data = as_dict(data.get("workflowData") or data.get("workflow"))
    nodes = data.get("nodes")
    if not isinstance(nodes, list) or not all(isinstance(n, dict) and isinstance(n.get("name"), str) for n in nodes):
        raise InputError(f"{path}: not an n8n workflow export (needs a 'nodes' list with named nodes)")
    if not isinstance(data.get("connections", {}), dict):
        raise InputError(f"{path}: 'connections' must be an object")
    return data


# ----------------------------------------------------------------- workflow

def kind_of(node):
    return str(node.get("type", "")).rsplit(".", 1)[-1]


def is_trigger(node):
    kind = kind_of(node).lower()
    return "trigger" in kind or kind in {"webhook", "cron", "interval", "start", "emailreadimap"}


def continues_on_error(node):
    return node.get("onError") == "continueRegularOutput" or (node.get("continueOnFail") and not node.get("onError"))


def output_label(node, index):
    kind, params = kind_of(node), as_dict(node.get("parameters"))
    if kind == "if":
        labels = ["true", "false"]
    elif kind == "filter":
        labels = ["kept", "discarded"] if index == 1 and node.get("onError") != "continueErrorOutput" else ["kept"]
    elif kind == "splitInBatches":
        labels = ["done", "loop"] if (node.get("typeVersion") or 1) >= 3 else ["loop", "done"]
    elif kind == "switch":
        rules = as_dict(params.get("rules"))
        rules = as_list(rules.get("values") or rules.get("rules"))
        labels = [as_dict(rule).get("outputKey") or f"output {i}" for i, rule in enumerate(rules)]
        if as_dict(params.get("options")).get("fallbackOutput") == "extra":
            labels.append("fallback")
        if params.get("mode") == "expression":
            count = params.get("numberOutputs")
            labels = [f"output {i}" for i in range(count if isinstance(count, int) else 4)]
    else:
        # shortcut: other multi-output nodes are treated as single-output, add them here when one turns up
        labels = [""]
    if index < len(labels):
        return labels[index]
    if index == len(labels) and node.get("onError") == "continueErrorOutput":
        return "error"
    return f"output {index}"


def read_edges(workflow, nodes):
    edges, broken = [], []
    for source, outputs in workflow.get("connections", {}).items():
        for link_type, branches in as_dict(outputs).items():
            for index, targets in enumerate(as_list(branches)):
                for target in as_list(targets):
                    target = as_dict(target)
                    edge = {"from": source, "to": str(target.get("node")), "type": link_type,
                            "output": index, "input": target.get("index", 0)}
                    missing = [n for n in (source, edge["to"]) if n not in nodes]
                    if missing:
                        broken.append({**edge, "missing_nodes": missing})
                        continue
                    edge["branch"] = output_label(nodes[source], index) if link_type == "main" else link_type
                    edges.append(edge)
    return edges, broken


def walk(starts, links):
    found, todo = set(starts), list(starts)
    while todo:
        for following in links.get(todo.pop(), ()):
            if following not in found:
                found.add(following)
                todo.append(following)
    return found


def list_paths(triggers, edges):
    following = {}
    for edge in edges:
        if edge["type"] == "main":
            following.setdefault(edge["from"], []).append(edge)
    paths, stack = [], [(t, [t], t) for t in reversed(triggers)]
    while stack:
        node, visited, text = stack.pop()
        if len(paths) == MAX_PATHS:
            return paths, True
        nexts = following.get(node, [])
        if not nexts:
            paths.append(text)
        for edge in reversed(nexts):
            arrow = f" -[{edge['branch']}]-> " if edge["branch"] else " -> "
            if edge["to"] in visited:
                paths.append(f"{text}{arrow}{edge['to']} (loops back)")
            else:
                stack.append((edge["to"], visited + [edge["to"]], text + arrow + edge["to"]))
    return paths, False


NODE_REFERENCE = re.compile(r"""\$(?:\(|items\(|node\[)\s*(["'`])((?:\\.|(?!\1).)+)\1|\$node\.(\w+)""")


def read_expressions(node):
    found = []

    def visit(value, where):
        if isinstance(value, dict):
            for key, inner in value.items():
                visit(inner, f"{where}.{key}" if where else str(key))
        elif isinstance(value, list):
            for index, inner in enumerate(value):
                visit(inner, f"{where}[{index}]")
        elif isinstance(value, str):
            is_code = where in ("jsCode", "functionCode", "pythonCode")
            if is_code or (value.startswith("=") and "{{" in value):
                references = sorted({re.sub(r"\\(.)", r"\1", m[2] or m[3]) for m in NODE_REFERENCE.finditer(value)})
                found.append({"node": node["name"], "parameter": where, "references": references,
                              "expression": "(code, use --show-node)" if is_code else value})

    visit(redact_data(as_dict(node.get("parameters")), True), "")
    return found


def node_settings(node):
    params = as_dict(node.get("parameters"))
    out = {"name": node["name"], "type": node.get("type"), "version": node.get("typeVersion")}
    for key in ("disabled", "executeOnce", "alwaysOutputData", "continueOnFail", "onError", "retryOnFail",
                "maxTries", "waitBetweenTries"):
        if node.get(key):
            out[key] = node[key]
    if kind_of(node) == "merge":
        out["merge"] = {k: params[k] for k in ("mode", "combineBy", "combinationMode", "joinMode", "numberInputs")
                        if k in params} or "defaults"
    if kind_of(node) == "webhook":
        out["responseMode"] = params.get("responseMode", "onReceived (default)")
    if node.get("credentials"):
        out["credential_types"] = sorted(as_dict(node["credentials"]))
    return out


def map_workflow(workflow):
    all_nodes = [n for n in workflow["nodes"] if kind_of(n) != "stickyNote"]
    nodes = {n["name"]: n for n in all_nodes}
    edges, broken = read_edges(workflow, nodes)
    triggers = [n["name"] for n in all_nodes if is_trigger(n) and not n.get("disabled")]
    checks = []

    def check(topic, node, detail):
        checks.append({"topic": topic, "node": node, "detail": detail})

    main = [e for e in edges if e["type"] == "main"]
    # AI sub-nodes point at the agent that uses them, so they run when the agent does.
    helpers = [e for e in edges if e["type"] != "main"]
    forward, back = {}, {}
    for edge in main:
        forward.setdefault(edge["from"], set()).add(edge["to"])
        back.setdefault(edge["to"], set()).add(edge["from"])
    for edge in helpers:
        forward.setdefault(edge["to"], set()).add(edge["from"])
        back.setdefault(edge["from"], set()).add(edge["to"])

    for name in sorted({n["name"] for n in all_nodes if sum(o["name"] == n["name"] for o in all_nodes) > 1}):
        check("duplicate node name", name, "Two nodes share this name, so connections are ambiguous.")
    for edge in broken:
        check("broken connection", edge["from"], f"Connection to {edge['to']!r} names a missing node.")
    if triggers:
        reachable = walk(triggers, forward)
        for name in nodes:
            if name not in reachable:
                check("unreachable node", name, "No enabled trigger leads here.")
    else:
        check("no trigger", None, "The workflow has no enabled trigger.")

    expressions = [e for n in all_nodes for e in read_expressions(n)]
    for expression in expressions:
        upstream = walk([expression["node"]], back)
        for reference in expression["references"]:
            if reference not in nodes:
                check("expression path", expression["node"],
                      f"{expression['parameter']} references {reference!r}, which does not exist.")
            elif reference not in upstream:
                check("expression path", expression["node"],
                      f"{expression['parameter']} references {reference!r}, which does not run before this node.")

    responders = {n["name"] for n in all_nodes if kind_of(n) == "respondToWebhook" and not n.get("disabled")}
    for name, node in nodes.items():
        if node.get("disabled"):
            continue
        incoming = [e for e in main if e["to"] == name]
        if node.get("retryOnFail"):
            check("retries", name, "Retry on fail is on. A retry can repeat an action that already succeeded.")
        if continues_on_error(node):
            check("silent failure", name, "Errors are passed on as normal output, so the run can still show success.")
        if node.get("onError") == "continueErrorOutput" and not any(
                e["from"] == name and e["branch"] == "error" for e in main):
            check("silent failure", name, "The error output is not connected, so failed items disappear.")
        if kind_of(node) == "merge":
            if len({e["input"] for e in incoming}) < 2:
                check("merge mode", name, "Fewer than two merge inputs are connected.")
        elif kind_of(node) != "splitInBatches" and len(incoming) > 1:
            check("repeated runs", name, f"{len(incoming)} connections enter this node. It runs once for each that delivers items.")
        if kind_of(node) == "webhook":
            mode = as_dict(node.get("parameters")).get("responseMode", "onReceived")
            answered = bool(walk([name], forward) & responders)
            if mode == "responseNode" and not answered:
                check("webhook response", name, "Waits for a Respond to Webhook node, but none is reachable.")
            if mode != "responseNode" and answered:
                check("webhook response", name, f"Response mode is {mode}, so the Respond to Webhook node is not used.")

    paths, truncated = list_paths(triggers, edges)
    return {
        "workflow": {"name": workflow.get("name"), "workflow_id": workflow.get("id"),
                     "workflow_version": workflow.get("versionId"), "active": workflow.get("active"),
                     "has_error_workflow": bool(as_dict(workflow.get("settings")).get("errorWorkflow"))},
        "triggers": triggers, "paths": paths, "paths_truncated": truncated,
        "nodes": [node_settings(n) for n in all_nodes],
        "connections": edges, "broken_connections": broken,
        "expressions": expressions, "checks": checks,
    }


# --------------------------------------------------------------- executions

def text_id(value):
    return None if value in (None, "") else str(value)


def shorten(text):
    text = redact_text(str(text))  # redact first, so a cut can never expose half a secret
    return text if len(text) <= MAX_TEXT else text[:MAX_TEXT] + "..."


def read_error(error):
    if not isinstance(error, dict):
        return {"message": shorten(error)}
    out = {"message": shorten(error.get("message") or "not available")}
    if error.get("description"):
        out["description"] = shorten(error["description"])
    if error.get("httpCode"):
        out["http_code"] = str(error["httpCode"])
    return out


def items_by_output(run):
    return [[as_dict(i) for i in as_list(items)] for items in as_list(as_dict(as_dict(run).get("data")).get("main"))]


def load_execution(path):
    raw = load(path)
    meta = raw["execution"] if isinstance(raw.get("execution"), dict) else raw
    data = raw.get("data") or meta.get("data")
    if isinstance(data, str):
        # shortcut: n8n's packed database format is refused, unpack it here if that is the only source
        raise InputError(f"{path}: execution data is in n8n's packed format; get the run through the n8n API")
    result = as_dict(as_dict(data).get("resultData") or raw.get("resultData"))
    run_data = {name: [as_dict(r) for r in as_list(runs)] for name, runs in as_dict(result.get("runData")).items()}
    snapshot = as_dict(raw.get("workflowData") or meta.get("workflowData"))

    failures, nodes = [], []
    for name, runs in run_data.items():
        fields, counts, error_items = {}, [], 0
        for run in runs:
            if run.get("error"):
                failures.append({"node": name, **read_error(run["error"])})
            for output, items in enumerate(items_by_output(run)):
                counts += [0] * (output + 1 - len(counts))
                counts[output] += len(items)
                for item in items:
                    body = as_dict(item.get("json"))
                    error_items += bool(item.get("error") or body.get("error"))
                    for key, value in body.items():
                        fields.setdefault(key, set()).add(type(value).__name__)
        nodes.append({"node": name, "runs": len(runs), "items_per_output": counts,
                      "status": "error" if any(r.get("error") for r in runs) else "success",
                      "items_carrying_errors": error_items,
                      "fields": {k: "/".join(sorted(v)) for k, v in fields.items()},
                      "_order": min((r.get("startTime") or 0, r.get("executionIndex") or 0) for r in runs) if runs else (0, 0)})
    nodes.sort(key=lambda n: n.pop("_order"))

    top = result.get("error")
    if top and not failures:
        failed = as_dict(as_dict(top).get("node")).get("name") or result.get("lastNodeExecuted")
        failures.append({"node": failed or "not available", **read_error(top)})
    status = meta.get("status") or ("error" if top else "not available")
    return {
        "execution_id": text_id(meta.get("id")), "workflow_id": text_id(meta.get("workflowId") or snapshot.get("id")),
        "workflow_version": text_id(snapshot.get("versionId") or meta.get("workflowVersionId")), "status": status,
        "started_at": str(meta.get("startedAt") or "not available"), "stopped_at": str(meta.get("stoppedAt") or "not available"),
        "retry_of": text_id(meta.get("retryOf")), "data_available": bool(run_data),
        "failures": failures, "nodes": nodes, "_run_data": run_data, "_raw": raw,
    }


def compare(good, bad):
    """Every node whose shape differs, in the failing run's order. Values are not compared."""
    before = {n["node"]: n for n in good["nodes"]}
    after = {n["node"]: n for n in bad["nodes"]}
    differences = []
    for name in list(after) + [n for n in before if n not in after]:
        if name not in before or name not in after:
            changes = {"ran_only_in": "failed run" if name in after else "good run"}
        else:
            changes = {key: {"good": before[name][key], "failed": after[name][key]}
                       for key in ("status", "runs", "items_per_output", "items_carrying_errors", "fields")
                       if before[name][key] != after[name][key]}
        if changes:
            differences.append({"node": name, "changes": changes})
    return differences


def summarise_failures(failed):
    ordered = sorted(failed, key=lambda run: run["started_at"] if run["started_at"] != "not available" else "",
                     reverse=True)
    parents = {run["execution_id"]: run["retry_of"] for run in failed if run["retry_of"]}

    def original(execution):
        visited = set()
        while execution in parents and execution not in visited:
            visited.add(execution)
            execution = parents[execution]
        return execution

    groups = {}
    for run in ordered:
        signature = sorted({(f["node"], re.sub(r"\d+", "N", f["message"])) for f in run["failures"]})
        groups.setdefault(json.dumps(signature), []).append(run["execution_id"])
    versions = {run["workflow_version"] for run in failed}
    by_status = [run for run in ordered if run["status"] in ("error", "crashed", "failed")]
    unconfirmed = [run["execution_id"] for run in ordered if run not in by_status]
    due = "due" if len(by_status) >= 3 else (
        "due only if the user confirms the other runs gave wrong output" if len(failed) >= 3 else "not due")
    return {
        "distinct_executions": len(failed), "failed_status": len(by_status),
        "need_user_confirmation": unconfirmed, "three_failure_report": due,
        "latest_three": [run["execution_id"] for run in ordered[:3]],
        "independent_failures": len({original(r["execution_id"]) if r["execution_id"] else id(r) for r in failed}),
        "error_groups": [{"executions": ids, "failures": [{"node": n, "message": m} for n, m in json.loads(signature)]}
                         for signature, ids in groups.items()],
        "workflow_versions": "unknown" if None in versions else "same" if len(versions) == 1 else "different",
        "note": "Matching errors are a pattern, not proof of a shared cause.",
    }


def show_nodes(names, workflow, runs):
    known = {n["name"]: n for n in workflow["nodes"]}
    out = []
    for name in names:
        if name not in known:
            raise InputError(f"--show-node: no node named {redact_text(name)!r}")
        detail = {**node_settings(known[name]), "parameters": redact_data(as_dict(known[name].get("parameters")), True),
                  "executions": []}
        for role, run in runs:
            for index, node_run in enumerate(run["_run_data"].get(name, [])):
                outputs = items_by_output(node_run)
                detail["executions"].append({
                    "role": role, "execution_id": run["execution_id"], "run": index,
                    "fed_by": [as_dict(s).get("previousNode") for s in as_list(node_run.get("source"))],
                    "error": read_error(node_run["error"]) if node_run.get("error") else None,
                    "item_counts": [len(items) for items in outputs],
                    f"first_{MAX_ITEMS}_items": [[redact_data(i.get("json")) for i in items[:MAX_ITEMS]]
                                                 for items in outputs],
                })
        out.append(detail)
    return out


def analyse(workflow_path, failed_paths=(), good_path=None, show=()):
    _seen.clear()
    workflow = load_workflow(workflow_path)
    warnings, failed = [], []
    for path in failed_paths:
        run = load_execution(path)
        if any(run["_raw"] == other["_raw"] or (run["execution_id"] and run["execution_id"] == other["execution_id"])
               for other in failed):
            warnings.append(f"Execution {run['execution_id'] or 'without an id'} was supplied twice and counted once.")
        else:
            failed.append(run)
    good = load_execution(good_path) if good_path else None
    runs = [("failed", run) for run in failed] + ([("good", good)] if good else [])

    ids = {i for i in [text_id(workflow.get("id"))] + [run["workflow_id"] for _, run in runs] if i}
    if len(ids) > 1:
        raise InputError("the files belong to different workflows: " + ", ".join(sorted(map(redact_text, ids))))
    if any(run["workflow_id"] is None for _, run in runs):
        warnings.append("Some executions have no workflow id, so they cannot be confirmed as this workflow's.")
    if any(not run["data_available"] for _, run in runs):
        warnings.append("Some executions have no node data, so they cannot be compared.")
    if good and good["status"] not in ("success", "not available"):
        warnings.append(f"The good execution has status {good['status']}.")

    if show:
        return scrub({"warnings": warnings, "nodes": show_nodes(show, workflow, runs)})
    report = {"warnings": warnings, **map_workflow(workflow)}
    if failed:
        report["failed_executions"] = [{k: v for k, v in run.items() if k[0] != "_"} for run in failed]
        report["failure_summary"] = summarise_failures(failed)
    if good:
        report["good_execution"] = {k: v for k, v in good.items() if k[0] != "_"}
        report["differences_from_good"] = [
            {"execution_id": run["execution_id"], "in_run_order": compare(good, run)}
            for run in failed if run["data_available"] and good["data_available"]]
    return scrub(report)


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("workflow")
    parser.add_argument("--failed", nargs="+", default=[], metavar="FILE")
    parser.add_argument("--good", metavar="FILE")
    parser.add_argument("--show-node", nargs="+", default=[], metavar="NAME")
    args = parser.parse_args()
    sys.stdout.reconfigure(encoding="utf-8")
    try:
        report = analyse(args.workflow, args.failed, args.good, args.show_node)
    except InputError as error:
        sys.exit(f"error: {error}")
    except Exception as error:  # a normal traceback could print raw execution data
        trace = error.__traceback__
        while trace.tb_next:
            trace = trace.tb_next
        sys.exit(f"error: unexpected {type(error).__name__} at line {trace.tb_lineno} of {trace.tb_frame.f_code.co_name}; "
                 "details hidden because they may contain execution data")
    print(json.dumps(report, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
