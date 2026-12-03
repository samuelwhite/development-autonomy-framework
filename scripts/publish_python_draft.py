"""Publish an exact, already-pushed draft and verify its required PR checks."""

import argparse
import json
import sys
import time
from pathlib import Path
from urllib.parse import quote, urlencode

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from github_evidence import obj  # noqa: E402
from homeci_candidate import check_main, gh_api  # noqa: E402
from observe_homeci_python import candidate_identity  # noqa: E402
from required_pr_checks import (  # noqa: E402
    required_check_evidence,
    required_policy,
    wait_for_required_pr_checks,
)

from daf.contract import Refused, require, sha  # noqa: E402
from daf.external_receipts import validate_repository  # noqa: E402
from daf.supervised_handoff import positive_id  # noqa: E402


def draft_binding(api, repository, branch, head, baseline, title, body):
    repository = validate_repository(repository)
    head, baseline = sha(head, 40), sha(baseline, 40)
    require(branch != "main" and bool(branch) and head != baseline, "candidate_branch_required")
    root = f"/repos/{repository}"
    check_main(api, root, baseline, "candidate_main_revision_changed")
    ref = obj(api(f"{root}/git/ref/heads/{quote(branch, safe='/')}"))
    require(
        ref.get("ref") == f"refs/heads/{branch}" and obj(ref.get("object")).get("sha") == head,
        "candidate_branch_revision_changed",
    )
    required_policy(api, repository)
    query = urlencode(
        {
            "state": "all",
            "base": "main",
            "head": f"{repository.split('/')[0]}:{branch}",
            "per_page": 2,
        }
    )
    pulls = api(f"{root}/pulls?{query}")
    require(isinstance(pulls, list) and len(pulls) <= 1, "ambiguous_candidate_draft")
    if pulls:
        pr = obj(pulls[0])
    else:
        try:
            pr = obj(
                api(
                    f"{root}/pulls",
                    {
                        "head": branch,
                        "base": "main",
                        "title": title,
                        "body": body,
                        "draft": True,
                    },
                )
            )
        except Refused as error:
            raise Refused("draft_publication_outcome_unknown") from error
    binding = {
        "repository": repository,
        "candidate_pr": positive_id(pr.get("number")),
        "candidate_sha": head,
        "baseline_sha": baseline,
        "intent": pr.get("title"),
    }
    require(obj(pr.get("head")).get("ref") == branch, "candidate_branch_revision_changed")
    verify_published_draft(api, binding)
    return binding


def verify_published_draft(api, binding):
    root = f"/repos/{binding['repository']}"
    require(candidate_identity(api, root, binding)[2] is None, "candidate_draft_required")


def main(argv=None, *, api=gh_api):
    parser = argparse.ArgumentParser(description=__doc__)
    for arg in ("repository", "branch", "head", "baseline", "title"):
        parser.add_argument(f"--{arg}", required=True)
    parser.add_argument("--body-file", type=Path, required=True)
    parser.add_argument("--wait-seconds", type=int, default=900)
    args = parser.parse_args(argv)
    result = {}
    try:
        require(0 <= args.wait_seconds <= 1200, "invalid_wait_seconds")
        binding = draft_binding(
            api,
            args.repository,
            args.branch,
            args.head,
            args.baseline,
            args.title,
            args.body_file.read_text(encoding="utf-8"),
        )
        result.update(binding)
        matched = wait_for_required_pr_checks(
            api, binding, deadline=time.monotonic() + args.wait_seconds
        )
        verify_published_draft(api, binding)
        result["required_checks"] = required_check_evidence(binding, matched)
    except (Refused, OSError) as error:
        reason = str(error) if isinstance(error, Refused) else "draft_body_unavailable"
        print(json.dumps({**result, "state": "blocked", "reason": reason}))
        return 2
    print(json.dumps({**result, "state": "draft_checks_passed"}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
