"""Read and validate metadata from the controller's public GitHub repository."""

import json
from urllib.request import urlopen

if __package__:
    from .project_controller_validation import natural, require, sha, unique
else:
    from project_controller_validation import natural, require, sha, unique


REPO = "aptimezhidov98-ops/AI-Development-Standard"


def read_public(path):
    """Read one complete public API response without credentials."""
    with urlopen("https://api.github.com/repos/" + REPO + "/" + path, timeout=15) as response:
        require('rel="next"' not in response.headers.get("Link", ""), "complete GitHub page")
        return json.load(response, object_pairs_hook=unique)


def changed_paths(entries):
    files = []
    for entry in entries:
        require(isinstance(entry, dict) and "filename" in entry, "changed file")
        files.append(entry["filename"])
        if "previous_filename" in entry:
            files.append(entry["previous_filename"])
    return files


def workflow_runs(read, head, *, pull_request=False):
    event = "&event=pull_request" if pull_request else ""
    data = read(f"actions/runs?head_sha={head}{event}&per_page=100")
    require(isinstance(data, dict) and isinstance(data.get("workflow_runs"), list)
            and data.get("total_count") == len(data["workflow_runs"]), "workflow page")
    return data["workflow_runs"]


def pr_snapshot(pr, number):
    require(isinstance(pr, dict) and pr.get("number") == number and pr.get("state") == "open"
            and type(pr.get("draft")) is bool and natural(pr.get("changed_files")), "open PR")
    for side in ("base", "head"):
        ref = pr.get(side)
        require(isinstance(ref, dict) and sha(ref.get("sha"))
                and isinstance(ref.get("ref"), str), "PR ref")
    return (pr["head"]["sha"], pr["head"]["ref"], pr["base"]["sha"], pr["base"]["ref"],
            pr["draft"], pr["changed_files"])


def linked_runs(read, number, head):
    runs = []
    for run in workflow_runs(read, head, pull_request=True):
        require(isinstance(run, dict) and isinstance(run.get("pull_requests"), list), "PR links")
        for link in run["pull_requests"]:
            require(isinstance(link, dict) and isinstance(link.get("head"), dict), "PR link")
            if link.get("number") == number and link["head"].get("sha") == head:
                runs.append(run)
                break
    return runs


def read_pr_files(read, path, expected_count):
    entries = read(path + "/files?per_page=100")
    require(isinstance(entries, list) and len(entries) == expected_count, "complete PR files")
    return changed_paths(entries)


def read_main_item(read):
    """Build the planning input only after verifying main still points to this commit."""
    commit = read("commits/main")
    require(isinstance(commit, dict) and sha(commit.get("sha"))
            and isinstance(commit.get("files"), list), "main commit")
    head = commit["sha"]
    files = changed_paths(commit["files"])
    runs = workflow_runs(read, head)
    current = read("commits/main")
    require(isinstance(current, dict) and current.get("sha") == head, "stable HEAD")
    return dict(repository=REPO, head=head, files=files, event="push", runs=runs, checks=[])
