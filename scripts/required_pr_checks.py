"""Read the required GitHub checks attached to the exact candidate pull request."""

import time

from github_evidence import complete, obj

from daf.contract import Refused, require

PR_CHECKS = """
query($owner: String!, $repo: String!, $number: Int!) {
  repository(owner: $owner, name: $repo) {
    nameWithOwner
    pullRequest(number: $number) {
      number state isDraft headRefOid baseRefOid baseRefName
      commits(last: 1) {
        nodes { commit { oid statusCheckRollup {
          contexts(first: 100) {
            totalCount pageInfo { hasNextPage }
            nodes {
              __typename
              ... on CheckRun {
                name status conclusion isRequired(pullRequestNumber: $number)
                checkSuite { app { databaseId } commit { oid } workflowRun { event } }
              }
              ... on StatusContext { context isRequired(pullRequestNumber: $number) }
            }
          }
        } } }
      }
    }
  }
}
"""

WAITABLE = {"required_pr_checks_missing", "required_pr_checks_pending"}


def required_policy(api, repository):
    root = f"/repos/{repository}"
    try:
        rules = api(f"{root}/rules/branches/main?per_page=100")
        settings = obj(api(f"{root}/branches/main/protection/required_status_checks"))
    except Refused as error:
        raise Refused("required_pr_check_policy_unavailable") from error
    require(isinstance(rules, list) and len(rules) < 100, "required_pr_check_policy_unverified")
    require(
        not any(obj(rule).get("type") in {"required_status_checks", "workflows"} for rule in rules),
        "required_pr_check_ruleset_unsupported",
    )
    checks, contexts = settings.get("checks"), settings.get("contexts")
    require(
        isinstance(checks, list) and checks and isinstance(contexts, list),
        "required_pr_check_policy_unverified",
    )
    required = {}
    for check in map(obj, checks):
        name, app = check.get("context"), check.get("app_id")
        require(
            isinstance(name, str)
            and name
            and name not in required
            and type(app) is int
            and app > 0,
            "required_pr_check_source_unpinned",
        )
        required[name] = app
    require(
        all(isinstance(context, str) for context in contexts)
        and sorted(required) == sorted(contexts),
        "required_pr_check_policy_unverified",
    )
    return required


def pr_contexts(api, binding):
    repository = binding["repository"]
    owner, repo = repository.split("/")
    number = binding["candidate_pr"]
    try:
        response = obj(
            api(
                "/graphql",
                {
                    "query": PR_CHECKS,
                    "variables": {"owner": owner, "repo": repo, "number": number},
                },
            )
        )
        require(not response.get("errors"), "required_pr_check_query_failed")
        source = obj(obj(response.get("data")).get("repository"))
        pr = obj(source.get("pullRequest"))
    except Refused as error:
        raise Refused("required_pr_check_query_failed") from error
    head = binding["candidate_sha"]
    require(
        str(source.get("nameWithOwner")).lower() == repository.lower()
        and pr.get("number") == number
        and pr.get("state") == "OPEN"
        and pr.get("isDraft") is True
        and pr.get("headRefOid") == head
        and pr.get("baseRefOid") == binding["baseline_sha"]
        and pr.get("baseRefName") == "main",
        "required_pr_checks_pr_changed",
    )
    commits = obj(pr.get("commits")).get("nodes")
    require(isinstance(commits, list) and len(commits) == 1, "required_pr_check_query_failed")
    commit = obj(obj(commits[0]).get("commit"))
    require(commit.get("oid") == head, "required_pr_checks_pr_changed")
    rollup = commit.get("statusCheckRollup")
    if rollup is None:
        return []
    contexts = obj(obj(rollup).get("contexts"))
    require(
        obj(contexts.get("pageInfo")).get("hasNextPage") is False,
        "partial_or_malformed_listing",
    )
    return complete(contexts.get("nodes"), contexts.get("totalCount"))


def verify_required_pr_checks(api, binding):
    required = required_policy(api, binding["repository"])
    matched = {}
    for item in pr_contexts(api, binding):
        name = item.get("name", item.get("context"))
        if not isinstance(name, str) or name not in required or item.get("isRequired") is not True:
            continue
        suite = obj(item.get("checkSuite"))
        require(
            item.get("__typename") == "CheckRun"
            and obj(suite.get("app")).get("databaseId") == required[name]
            and obj(suite.get("commit")).get("oid") == binding["candidate_sha"]
            and obj(suite.get("workflowRun")).get("event") == "pull_request",
            "required_pr_check_source_mismatch",
        )
        require(name not in matched, "required_pr_check_ambiguous")
        pending = item.get("status") in {"QUEUED", "IN_PROGRESS", "PENDING", "REQUESTED", "WAITING"}
        require(
            (pending and item.get("conclusion") is None)
            or (item.get("status") == "COMPLETED" and item.get("conclusion") == "SUCCESS"),
            "required_pr_check_failed",
        )
        matched[name] = pending
    require(matched.keys() == required.keys(), "required_pr_checks_missing")
    require(not any(matched.values()), "required_pr_checks_pending")


def wait_for_required_pr_checks(api, binding, deadline, *, clock=time.monotonic, sleep=time.sleep):
    while True:
        try:
            verify_required_pr_checks(api, binding)
            return
        except Refused as error:
            remaining = deadline - clock()
            if str(error) not in WAITABLE or remaining <= 0:
                raise
        sleep(min(10, remaining))
