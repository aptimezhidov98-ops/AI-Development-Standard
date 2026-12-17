"""Evaluate controller checks from supplied GitHub and Android results."""

CI = ".github/workflows/validate-docs.yml"
GATE = ".github/workflows/gate-e-privileged-acceptance.yml"


def latest_run(item, path, event):
    matches = {}
    for run in item["runs"]:
        if not isinstance(run, dict) or not isinstance(run.get("repository"), dict):
            raise ValueError("Invalid or missing run")
        if (run.get("head_sha") != item["head"] or run.get("event") != event
                or run.get("path") != path or run["repository"].get("full_name") != item["repository"]
                or (event != "pull_request" and run.get("head_branch") != "main")):
            continue
        key = (run.get("id"), run.get("run_attempt", 1))
        if not all(type(n) is int and n > 0 for n in key) or key in matches:
            raise ValueError("Invalid or missing run identity")
        matches[key] = run
    return matches[max(matches)] if matches else None


def check_state(status, conclusion):
    if status != "completed":
        return "pending"
    return "success" if conclusion == "success" else "failed"


def run_state(item, path, event):
    latest = latest_run(item, path, event)
    if latest is None:
        return "missing"
    return check_state(latest.get("status"), latest.get("conclusion"))


def evaluate_checks(item, *, android, lifecycle):
    states = {"ci": run_state(item, CI, item["event"])}
    if android:
        if not all(isinstance(check, dict) for check in item["checks"]):
            raise ValueError("Invalid or missing check")
        for name in ("android_build", "android_tests"):
            found = [c for c in item["checks"]
                     if c.get("head_sha") == item["head"] and c.get("name") == name
                     and c.get("repository") == item["repository"]]
            if len(found) > 1:
                raise ValueError("Invalid or missing unique Android check")
            if not found:
                states[name] = "missing"
                continue
            check = found[0]
            conclusion = check.get("conclusion")
            # Existing offline inputs can supply a conclusion without a status.
            status = check.get("status", "completed" if conclusion is not None else None)
            states[name] = check_state(status, conclusion)
    if lifecycle and item["event"] == "push":
        states["gate_e"] = run_state(item, GATE, "workflow_dispatch")
    return states


def next_action(states):
    """Report the first unresolved check in evaluation order."""
    for name, state in states.items():
        if state == "failed":
            return "inspect:" + name
        if name == "gate_e" and state == "missing":
            return "request_gate_e_approval"
        if state != "success":
            return "wait:" + name
    return "human_review"
