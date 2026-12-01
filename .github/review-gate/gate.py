"""Decide whether a PR needs a human approval, and fail the check until it has one."""

import fnmatch
import hashlib
import json
import os
import subprocess
import sys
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
