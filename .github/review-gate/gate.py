"""Decide whether a PR needs a human approval, and fail the check until it has one."""

import fnmatch
import hashlib
import json
import os
import subprocess
import sys
import urllib.request
from pathlib import Path

import yaml

RULES = yaml.safe_load(Path(".github/review-gate/rules.yml").read_text())
REPO = os.environ["GITHUB_REPOSITORY"]
PR = os.environ["PR_NUMBER"]


def gh_api_object(path: str) -> dict:
    out = subprocess.run(["gh", "api", path], check=True, capture_output=True, text=True)
    return json.loads(out.stdout)


def gh_api_list(path: str) -> list:
    out = subprocess.run(["gh", "api", "--paginate", "--slurp", path], check=True, capture_output=True, text=True)
    return [item for page in json.loads(out.stdout) for item in page]


def in_audit_sample(pr_number: str) -> bool:
    """Stable per PR, so a re-run never flips the decision."""
    digest = hashlib.sha256(f"{REPO}#{pr_number}".encode()).digest()
    return digest[0] / 256 < RULES["audit_sample_rate"]


def model_reasons_for_human_review(pr: dict, files: list) -> list[str]:
    """Ask Jev one yes/no question per risk category; return a reason for each likely yes."""
    diff = "\n".join(f"--- {f['filename']}\n{f.get('patch', '(binary or too large)')}" for f in files)
    payload = {
        "model": RULES["model"],
        "state": {"title": pr["title"], "description": pr["body"] or "", "diff": diff},
        "questions": {
            category: {"type": "noul", "instructions": question}
            for category, question in RULES["model_questions"].items()
        },
    }
    request = urllib.request.Request(
        "https://api.typesafe.ai/v1/systemone",
        data=json.dumps(payload).encode(),
        headers={"Authorization": f"Bearer {os.environ['JEV_API_KEY']}", "Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            answers = json.load(response)["answers"]
        probabilities = {category: answers[category]["noul"] for category in RULES["model_questions"]}
    except Exception as error:  # noqa: BLE001 - any model failure must route the PR to a human
        return [f"model check failed, so a human reviews: {error}"]
    print("Jev probabilities:", json.dumps(probabilities))
    return [
        f"model: P({category}) = {probability:.2f}"
        for category, probability in probabilities.items()
        if probability >= RULES["model_threshold"]
    ]


pr = gh_api_object(f"repos/{REPO}/pulls/{PR}")
files = gh_api_list(f"repos/{REPO}/pulls/{PR}/files")
reviews = gh_api_list(f"repos/{REPO}/pulls/{PR}/reviews")

reasons = [
    f"`{f['filename']}` matches `{pattern}`"
    for f in files
    for pattern in RULES["human_review_paths"]
    if fnmatch.fnmatch(f["filename"], pattern)
]
changed_lines = sum(f["additions"] + f["deletions"] for f in files)
if changed_lines > RULES["max_auto_changed_lines"]:
    reasons.append(f"{changed_lines} changed lines > {RULES['max_auto_changed_lines']}")
reasons += model_reasons_for_human_review(pr, files)
if not reasons and in_audit_sample(PR):
    reasons.append("random audit sample")

APPROVAL_STATES = {"APPROVED", "CHANGES_REQUESTED", "DISMISSED"}
latest_review_by_user = {r["user"]["login"]: r["state"] for r in reviews if r["state"] in APPROVAL_STATES}
approvers = [u for u, state in latest_review_by_user.items() if state == "APPROVED" and u != pr["user"]["login"]]

decision = "HUMAN" if reasons else "AUTO"
passed = decision == "AUTO" or bool(approvers)

summary = [
    f"## Review gate: {decision} → {'PASS' if passed else 'WAITING FOR HUMAN APPROVAL'}",
    f"- PR #{PR} by `{pr['user']['login']}` at `{pr['head']['sha'][:7]}`",
    f"- Changed files: {len(files)}, changed lines: {changed_lines}",
    "- Reasons for human review:" if reasons else "- No rule matched: green checks are enough.",
    *[f"  - {r}" for r in reasons],
    f"- Non-author approvals: {', '.join(approvers) or 'none'}",
]
Path(os.environ["GITHUB_STEP_SUMMARY"]).write_text("\n".join(summary) + "\n")
print("\n".join(summary))
sys.exit(0 if passed else 1)
