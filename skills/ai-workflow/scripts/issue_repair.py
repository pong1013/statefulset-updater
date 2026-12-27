"""Audit merged PRs. Only an independently published Final PR Gate grant permits repair."""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys

REPOSITORY = r"[A-Za-z0-9_-]+/[A-Za-z0-9_-][A-Za-z0-9_.-]*"
QUALIFIED = re.compile(rf"({REPOSITORY})#([1-9][0-9]*)")


def require(condition, message):
    if not condition:
        raise ValueError(message)


def identity(ref):
    match = QUALIFIED.fullmatch(ref)
    require(match, "expected qualified GitHub identity")
    return match[1], int(match[2])


def api(path, *args):
    result = subprocess.run(["gh", "api", "repos/" + path, *args],
                            env=dict(os.environ, GH_HOST="github.com"), capture_output=True)
    if result.returncode and "/actions/variables/" in path and b"HTTP 404" in result.stderr:
        return {"value": ""}
    require(result.returncode == 0, f"GitHub request failed for {path}")
    return json.loads(result.stdout)


def read_issue(repo, number):
    issue = api(f"{repo}/issues/{number}")
    require(issue["repository_url"] == "https://api.github.com/repos/" + repo
            and issue["number"] == number and "pull_request" not in issue
            and issue["state"] in ("open", "closed"), "issue identity or state mismatch")
    return issue


def validate_grant(grant):
    require(grant["mode"] in ("manual", "auto"), "invalid delivery mode")
    for field in ("integrationHash", "batchHash"):
        require(re.fullmatch("sha256:[0-9a-f]{64}", grant[field]), "missing accepted delivery evidence")
    pulls, issues = grant["pulls"], grant["issues"]
    require(isinstance(pulls, dict) and pulls and isinstance(issues, dict)
            and grant["parent"] in issues, "incomplete repair scope")
    require(len(set(repo.casefold() for repo in pulls)) == len(pulls)
            and len(set(ref.casefold() for ref in issues)) == len(issues), "duplicate scope")
    for repo, pr in pulls.items():
        require(re.fullmatch(REPOSITORY, repo) and type(pr["number"]) is int and pr["number"] > 0
                and re.fullmatch("[0-9a-f]{40}", pr["tip"])
                and isinstance(pr["base"], str) and pr["base"].strip(), "invalid accepted PR")
    for ref, record in issues.items():
        identity(ref)
        scopes = record["required"]
        require(type(record["id"]) is int and record["id"] > 0 and type(record["covered"]) is bool
                and isinstance(scopes, list) and scopes and len(set(scopes)) == len(scopes)
                and set(scopes) <= pulls.keys(), "invalid issue scope")
    require(set(issues[grant["parent"]]["required"]) == set(pulls), "incomplete parent scope")


def merged(repo, expected):
    pr = api(f"{repo}/pulls/{expected['number']}")
    target = api(repo)
    return (pr["number"] == expected["number"] and pr["merged"] is True and pr["state"] == "closed"
            and pr["head"]["sha"] == expected["tip"] and pr["head"]["repo"]["full_name"] == repo
            and pr["base"]["repo"]["full_name"] == target["full_name"] == repo
            and pr["base"]["ref"] == target["default_branch"] == expected["base"]
            and bool(re.fullmatch("[a-f0-9]{40}", pr["merge_commit_sha"])))


def valid_history(path, issue):
    events = api(path + "/events?per_page=100")
    if not isinstance(events, list) or len(events) >= 100:
        return False
    if any(not isinstance(e, dict) or not isinstance(e.get("event"), str) for e in events):
        return False
    transitions = [e["event"] for e in events if e["event"] in ("closed", "reopened")]
    if issue["state"] == "closed":
        return issue.get("state_reason") == "completed" and transitions == ["closed"]
    return not transitions


def repair(grant, trigger, apply, report, cross_repo):
    pulls, issues, parent = grant["pulls"], grant["issues"], grant["parent"]
    verified = {}
    for repo, pr in pulls.items():
        try:
            verified[repo] = merged(repo, pr)
        except (ValueError, KeyError, TypeError):
            if repo == trigger:
                raise
            verified[repo] = False
    require(verified[trigger], "trigger does not match approved merged PR")
    results = report["issues"]
    for ref in sorted(issues, key=lambda item: item == parent):
        record = issues[ref]
        repo, number = identity(ref)
        if not all(verified[name] for name in record["required"]):
            results[ref] = "pending"
            continue
        if not record["covered"]:
            results[ref] = "excluded"
            continue
        if repo != trigger:
            if not cross_repo:
                results[ref] = "requires-tracker-grant"
                continue
            name = "AI_WORKFLOW_SCOPE_" + grant["batchHash"].split(":")[1]
            mirror = api(f"{repo}/actions/variables/{name}")["value"]
            if not mirror or json.dumps(json.loads(mirror), sort_keys=True) != json.dumps(grant, sort_keys=True):
                results[ref] = "requires-tracker-grant"
                continue
        if ref == parent and any(status not in ("closed", "repaired") for status in results.values()):
            results[ref] = "pending"
            continue
        issue = read_issue(repo, number)
        require(issue["id"] == record["id"], "issue ID drift")
        path = f"{repo}/issues/{number}"
        if not valid_history(path, issue):
            results[ref] = "manual-review"
            continue
        if issue["state"] == "closed":
            results[ref] = "closed"
            continue
        if not apply:
            results[ref] = "open"
            continue
        fresh = read_issue(repo, number)
        require(fresh["id"] == record["id"] and fresh["state"] == "open", "issue changed during audit")
        api(path, "-X", "PATCH", "-f", "state=closed", "-f", "state_reason=completed")
        after = read_issue(repo, number)
        require(after["id"] == record["id"] and after["state"] == "closed", "repair not confirmed")
        results[ref] = "repaired" if valid_history(path, after) else "manual-review"
    return report


def audit(ref, apply, cross_repo):
    repo, number = identity(ref)
    pull = api(f"{repo}/pulls/{number}")
    require(pull["number"] == number and pull["base"]["repo"]["full_name"] == repo
            and pull["merged"] is True and pull["state"] == "closed", "merge not confirmed")
    report = {"pr": ref, "issues": {}}
    raw = os.getenv("AI_WORKFLOW_GRANT") if os.getenv("GITHUB_ACTIONS") == "true" else None
    if raw is None:
        raw = api(f"{repo}/actions/variables/AI_WORKFLOW_REPAIR_{number}")["value"]
    if not raw:
        # Untrusted text may suggest local reads only, never remote writes.
        for line in (pull.get("body") or "").splitlines():
            match = re.fullmatch(r"(?:Refs|Closes) (\S+)", line)
            if match and QUALIFIED.fullmatch(match[1]) and identity(match[1])[0] == repo:
                report["issues"][match[1]] = read_issue(*identity(match[1]))["state"]
        report["status"] = "audit-only"
        return report
    grant = json.loads(raw)
    validate_grant(grant)
    require(grant["pulls"][repo]["number"] == number, "wrong PR number")
    return repair(grant, repo, apply, report, cross_repo)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("pr")
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--cross-repo", action="store_true")
    args = parser.parse_args()
    try:
        print(json.dumps(audit(args.pr, args.apply, args.cross_repo), sort_keys=True))
    except (OSError, KeyError, ValueError, TypeError, AttributeError) as error:
        sys.exit(f"Issue audit blocked: {error}")
