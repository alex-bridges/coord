"""Build the board: one JSON-serializable picture of everything in flight.

Sources, and why each is trustworthy without anyone maintaining it:
- open PRs (GraphQL): branch, head, files, CI, Codex state, train label — GitHub's own state
- Actions runs (REST): what CI runners are running and what waits — GitHub's own state
- coord comments (REST, repo-wide since a window): claims, releases, messages —
  the only hand-written records, and each is an ordinary comment
- claimed issues and branches (GraphQL, one aliased query): whether a claim's
  issue is still open and whether its branch exists

A board costs about 5 + (running workflow runs) + (failed check runs at PR heads, and
two more for each refused one, at most MAX_CHECK_RUN_READS a head) calls; `calls`
records it.
"""

from __future__ import annotations

import datetime as dt
import json
import os
import posixpath
import re
import urllib.parse
from typing import Any, Callable, Dict, FrozenSet, Iterable, List, Optional, Set, Tuple

from . import config, lease, marker, outage, review, runtime, train
from .gh import AppAuthError, GitHub, GitHubError, NotFound, NullPageNode

CLAIM_WINDOW_DAYS = 14
STALE_HOURS = 48
TRAIN_LABEL = "train"
MAILBOX_LABEL = "coord:mailbox"
WAITING_RUN_STATUSES = ("queued", "waiting", "requested", "pending")

PR_FIELDS = """
number title url isDraft isCrossRepository headRefName headRefOid baseRefName createdAt updatedAt mergeable
author { login }
labels(first: 100) { totalCount nodes { name } }
files(first: 100) { totalCount nodes { path changeType } }
reactions(first: 100) { totalCount nodes { content createdAt user { login } } }
comments(first: 10) { totalCount nodes { author { login } body } }
closingIssuesReferences(first: 10) { totalCount nodes { number repository { nameWithOwner } } }
commits(last: 1) { nodes { commit {
  oid committedDate
  checkSuites(first: 20) { totalCount nodes { createdAt } }
  statusCheckRollup { state contexts(first: 100) { totalCount nodes {
    __typename
    ... on CheckRun { id databaseId name status conclusion }
    ... on StatusContext { context state }
  } } }
} } }
reviewThreads(first: 50) { totalCount pageInfo { hasNextPage endCursor } nodes { isResolved comments(first: 50) { totalCount nodes { author { login __typename } } } } }
latestOpinionatedReviews(first: 50) { totalCount nodes { state author { login __typename } commit { oid } submittedAt authorAssociation } }
"""

PRS_QUERY = """
query($owner: String!, $name: String!, $cursor: String) {
  repository(owner: $owner, name: $name) {
    defaultBranchRef { name target { oid } }
    pullRequests(states: OPEN, first: 25, after: $cursor, orderBy: {field: UPDATED_AT, direction: DESC}) {
      pageInfo { hasNextPage endCursor }
      nodes { %s }
    }
  }
}
""" % PR_FIELDS


CLAIM_PRS_QUERY = """
query($owner: String!, $name: String!, $cursor: String) {
  repository(owner: $owner, name: $name) {
    pullRequests(states: OPEN, first: 50, after: $cursor) {
      pageInfo { hasNextPage endCursor }
      nodes { number title url isCrossRepository headRefName updatedAt files(first: 100) { totalCount nodes { path changeType } } }
    }
  }
}
"""


def now_utc() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def iso(moment: dt.datetime) -> str:
    return moment.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


THREADS_QUERY = """
query($owner: String!, $name: String!, $number: Int!, $cursor: String) {
  repository(owner: $owner, name: $name) {
    pullRequest(number: $number) {
      reviewThreads(first: 100, after: $cursor) {
        pageInfo { hasNextPage endCursor }
        nodes { isResolved comments(first: 50) { totalCount nodes { author { login __typename } } } }
      }
    }
  }
}
"""


# MARK: - Fetch


def truncated(connection: Optional[Dict[str, Any]]) -> bool:
    connection = connection or {}
    return (connection.get("totalCount", 0) > len(connection.get("nodes") or [])
            or bool((connection.get("pageInfo") or {}).get("hasNextPage")))


REACTION_NAMES = {"+1": "THUMBS_UP", "eyes": "EYES", "-1": "THUMBS_DOWN"}


# The most REST reads attach_first_annotations may spend on one commit: annotation
# reads, job records, and attempt listings together. Past it a failed run stays
# red: the cap can hold a PR, never let one through.
MAX_CHECK_RUN_READS = 10


def rest_run_node(run: Dict[str, Any]) -> Dict[str, Any]:
    """A REST check run in the GraphQL rollup's node shape, plus `annotationsCount`
    (which GraphQL lacks) so attach_first_annotations can skip a run that has none."""
    return {"__typename": "CheckRun", "databaseId": run.get("id"), "name": run.get("name"),
            "status": _upper(run.get("status")), "conclusion": _upper(run.get("conclusion")),
            "annotationsCount": (run.get("output") or {}).get("annotations_count")}


def attach_first_annotations(gh: GitHub, sha: str, contexts: List[Dict[str, Any]]) -> None:
    """Give each failed check run in a rollup at `sha` what review.never_started reads.

    The one place both transports read annotations, over REST. The GraphQL query does
    not ask for them: the nested connection is priced per PR per context, and it took
    the board query from 15 to 40 points a page for a case the rollup rarely shows.

    1. The first annotation of each run whose answer can change
       (review.needs_first_annotation), unless REST says it has none. A green head costs
       no call, and a red head one call per failed run.
    2. Only for a run whose first annotation is the refusal: ONE listing of every attempt
       of that check name at the commit (`filter=all`; the rollup and `filter=latest`
       show only the newest), and the first annotation of each other failed attempt. A
       refused re-run must not hide an earlier real failure (review of #1032). The run
       is marked review.NO_OTHER_ATTEMPT_FAILED only if every such attempt was read and
       was itself a refusal. Each refused attempt must also have an Actions job record
       proving it never received a runner or steps; annotation text alone is forgeable.

    At most MAX_CHECK_RUN_READS reads per commit. GraphQL `databaseId` is a
    32-bit Int and can be null for current 64-bit Actions IDs; resolve those
    through the REST run's matching node ID before reading annotations.
    Whatever the cap or an unresolved ID leaves unread stays red.
    """
    budget = [MAX_CHECK_RUN_READS]

    def spend() -> bool:
        if budget[0] <= 0:
            return False
        budget[0] -= 1
        return True

    missing = [c for c in contexts if review.needs_first_annotation(c)
               and c.get("annotationsCount") != 0
               and c.get("databaseId") is None and c.get("id")]
    if missing and spend():
        ids = {c["id"]: c for c in missing}
        for page in gh.rest_paginated(f"repos/{{repo}}/commits/{sha}/check-runs?filter=latest&per_page=100"):
            for run in page.get("check_runs", []):
                context = ids.get(run.get("node_id"))
                if context is not None:
                    context["databaseId"] = run.get("id")

    def first_annotation(run_id: Any) -> Optional[Dict[str, Any]]:
        """The run's `annotations` connection, or None when the cap is spent."""
        if not spend():
            return None
        listed = gh.rest(f"repos/{{repo}}/check-runs/{run_id}/annotations?per_page=1") or []
        return {"nodes": [{"message": a.get("message")} for a in listed[:1]]}

    def job_never_started(run_id: Any, name: str) -> bool:
        """Only an Actions job without a runner or steps can be a billing refusal."""
        if not spend():
            return False
        try:
            job = gh.rest(f"repos/{{repo}}/actions/jobs/{run_id}")
        except GitHubError:
            return False  # third-party checks and unreadable jobs remain red
        return (isinstance(job, dict) and job.get("id") == run_id
                and job.get("head_sha") == sha and job.get("name") == name
                and job.get("status") == "completed" and job.get("conclusion") == "failure"
                and job.get("runner_id") == 0 and job.get("steps") == [])

    def other_attempt_failed(context: Dict[str, Any]) -> bool:
        """False only when every other failed attempt of this check name was read and was a
        refusal too. Anything unread counts as a real failure."""
        if not spend():
            return True
        name = urllib.parse.quote(context.get("name") or "", safe="")
        attempts = [rest_run_node(r) for page in gh.rest_paginated(
                        f"repos/{{repo}}/commits/{sha}/check-runs?check_name={name}&filter=all&per_page=100")
                    for r in page.get("check_runs", [])]
        # This run's own annotation was just read, so a listing without it (empty, another
        # name, a body `gh` or the proxy mangled) is broken, not evidence (#1032 review).
        if not any(a["databaseId"] == context.get("databaseId") for a in attempts):
            return True
        for attempt in attempts:
            if attempt["databaseId"] == context.get("databaseId") or not review.needs_first_annotation(attempt):
                continue  # this run itself, or an attempt that passed, was cancelled or is running
            if attempt["databaseId"] is None or attempt.get("annotationsCount") == 0:
                return True  # failed with no refusal to read: red
            attempt["annotations"] = first_annotation(attempt["databaseId"])
            if attempt["annotations"] is None or not review.first_annotation_is_refusal(attempt):
                return True
            if not job_never_started(attempt["databaseId"], attempt["name"]):
                return True
        return False

    for context in contexts:
        run_id = context.get("databaseId")
        if run_id is None or not review.needs_first_annotation(context) or context.get("annotationsCount") == 0:
            continue
        annotations = first_annotation(run_id)
        if annotations is None:
            break  # the cap is spent: this run and every later one stay red
        context["annotations"] = annotations
        if review.first_annotation_is_refusal(context) and job_never_started(run_id, context.get("name") or ""):
            context[review.NO_OTHER_ATTEMPT_FAILED] = not other_attempt_failed(context)


def rest_contexts(gh: GitHub, sha: str) -> List[Dict[str, Any]]:
    """Every check run (newest attempt of each) and commit status at `sha`, in the GraphQL
    rollup's node shape."""
    runs = [r for page in gh.rest_paginated(f"repos/{{repo}}/commits/{sha}/check-runs?per_page=100")
            for r in page.get("check_runs", [])]
    # The list endpoint is paginated and newest first. Keep the newest state for
    # each context; an older red attempt must not override its green replacement.
    latest_statuses: Dict[str, Dict[str, Any]] = {}
    for status in gh.rest_paginated(f"repos/{{repo}}/commits/{sha}/statuses?per_page=100"):
        context = status.get("context")
        if context is not None:
            latest_statuses.setdefault(context, status)
    return ([rest_run_node(r) for r in runs]
            + [{"__typename": "StatusContext", "context": c["context"], "state": _upper(c.get("state"))}
               for c in latest_statuses.values()])


def rest_codex_summary(gh: GitHub, number: int) -> List[Dict[str, Any]]:
    """Codex's pinned summary comment on a PR, in the GraphQL comment node shape."""
    out = []
    for comment in gh.rest_paginated(f"repos/{{repo}}/issues/{number}/comments?per_page=100"):
        login = (comment.get("user") or {}).get("login") or ""
        if login in review.CODEX_LOGINS and review.SUMMARY_MARKER in (comment.get("body") or ""):
            out.append({"author": {"login": login}, "body": comment.get("body")})
    return out


def rest_file_connection(gh: GitHub, number: int, expected: Optional[int] = None) -> Dict[str, Any]:
    """Keep file counts independent of rename paths. REST stops at 3,000 rows."""
    rows = gh.rest_paginated(f"repos/{{repo}}/pulls/{number}/files?per_page=100")
    if expected is None and len(rows) >= 3000:
        expected = gh.rest(f"repos/{{repo}}/pulls/{number}")["changed_files"]
    nodes = []
    for f in rows:
        node = {"path": f["filename"]}
        if f.get("previous_filename"):
            node["previousPath"] = f["previous_filename"]
        nodes.append(node)
    return {"totalCount": expected if expected is not None else len(nodes), "nodes": nodes}


def file_paths(files: Dict[str, Any]) -> List[str]:
    return [node[key] for node in files.get("nodes") or [] for key in ("path", "previousPath") if key in node]


def complete_files(gh: GitHub, node: Dict[str, Any]) -> Dict[str, Any]:
    files = node.get("files") or {}
    _drop_nulls(files)
    if truncated(files) or any(f.get("changeType") == "RENAMED" for f in files.get("nodes") or []):
        return rest_file_connection(gh, node["number"], files.get("totalCount"))
    return files


def _drop_nulls(connection: Optional[Dict[str, Any]]) -> None:
    """Remove null entries from a connection's nodes in place (totalCount is kept)."""
    if connection and isinstance(connection.get("nodes"), list):
        connection["nodes"] = [n for n in connection["nodes"] if isinstance(n, dict)]


def _reviews_incomplete(node: Dict[str, Any]) -> bool:
    """A null entry can hide a blocking change request even if totalCount matches."""
    reviews = node.get("latestOpinionatedReviews", {})
    if reviews is None or truncated(reviews):
        return True
    return any(not isinstance(r, dict) or not r.get("state") or
               (r["state"] == "CHANGES_REQUESTED" and not (r.get("author") or {}).get("login"))
               for r in reviews.get("nodes") or [])


def complete_pr_node(gh: GitHub, node: Dict[str, Any]) -> None:
    """Make every list in a PR node whole before any rule reads it.

    The batched query caps each connection (files, labels, reactions, checks, review
    threads and their comments). Codex found these one at a time on #989 — files, then
    threads, then labels, then reactions and thread comments — so this is the class
    fix: every connection reports totalCount, each one that feeds a rule is completed
    over REST when cut short, and the one that cannot be completed cheaply (the
    comments inside a very long review thread) marks the node `incomplete`, which
    holds the PR in the train instead of letting a guess decide.
    """
    number = node["number"]
    incomplete: List[str] = []
    # GitHub can return a null node inside a connection with no `errors` entry (a null
    # reaction crashed a train step on a real PR). Dropping it leaves
    # the connection shorter than its totalCount, so the completions below re-read that
    # list over REST. Where a null cannot be re-read or its position matters (the head
    # commit, a review thread or its starter), the PR is held on partial data instead.
    for key in ("labels", "comments", "reactions", "closingIssuesReferences"):
        _drop_nulls(node.get(key))
    if _reviews_incomplete(node):
        incomplete.append("reviews")
    if truncated(node.get("closingIssuesReferences")):
        # Unlike files/labels/comments/reactions, this one can't be re-read over REST
        # without losing fidelity: rest_pr_node can only recover a body "Closes #N"
        # keyword, not an issue linked through the sidebar (Codex on #1218). Guessing
        # the shortened list is authoritative would let `close_issues` skip an issue
        # whose closing reference landed on the dropped node, leaving its claim open.
        incomplete.append("closing issues (GitHub returned a null entry)")
    commit_nodes = ((node.get("commits") or {}).get("nodes")) or []
    if commit_nodes and not isinstance(commit_nodes[-1], dict):
        incomplete.append("head commit (GitHub returned it empty)")
    else:
        head = (commit_nodes[-1].get("commit") or {}) if commit_nodes else {}
        _drop_nulls((head.get("statusCheckRollup") or {}).get("contexts"))
        _drop_nulls(head.get("checkSuites"))
    node["files"] = complete_files(gh, node)
    if truncated(node.get("labels")):
        listed = gh.rest_paginated(f"repos/{{repo}}/issues/{number}/labels?per_page=100")
        node["labels"] = {"totalCount": len(listed), "nodes": [{"name": l["name"]} for l in listed]}
    if review.summary_reviewed_commit(node) is None and truncated(node.get("comments")):
        # Codex's summary is usually among the first comments; if not, find it.
        summaries = rest_codex_summary(gh, number)
        if summaries:
            node["comments"] = {"totalCount": len(summaries), "nodes": summaries}
    if truncated(node.get("reactions")):
        listed = gh.rest_paginated(f"repos/{{repo}}/issues/{number}/reactions?per_page=100")
        node["reactions"] = {"totalCount": len(listed), "nodes": [
            {"content": REACTION_NAMES.get(r.get("content"), _upper(r.get("content"))), "createdAt": r.get("created_at"),
             "user": {"login": (r.get("user") or {}).get("login")}} for r in listed]}
    commits = ((node.get("commits") or {}).get("nodes")) or []
    if commits and isinstance(commits[-1], dict):
        commit = commits[-1].get("commit") or {}
        sha = commit.get("oid") or node.get("headRefOid")
        rollup = commit.get("statusCheckRollup") or {}
        if truncated(rollup.get("contexts")):
            contexts = rest_contexts(gh, sha)
            rollup["contexts"] = {"totalCount": len(contexts), "nodes": contexts}
            commit["statusCheckRollup"] = rollup
        attach_first_annotations(gh, sha, ((rollup.get("contexts") or {}).get("nodes")) or [])
        if truncated(commit.get("checkSuites")):
            suites = [c for page in gh.rest_paginated(f"repos/{{repo}}/commits/{sha}/check-suites?per_page=100")
                      for c in page.get("check_suites", [])]
            commit["checkSuites"] = {"totalCount": len(suites), "nodes": [{"createdAt": c.get("created_at")} for c in suites]}
    threads = node.get("reviewThreads") or {}
    page_info = threads.get("pageInfo") or {}
    cursor = page_info.get("endCursor")
    while page_info.get("hasNextPage"):
        data = gh.graphql(THREADS_QUERY, {"owner": gh.owner, "name": gh.name, "number": number, "cursor": cursor})
        more = data["repository"]["pullRequest"]["reviewThreads"]
        threads.setdefault("nodes", []).extend(more["nodes"])
        page_info = more["pageInfo"]
        cursor = page_info.get("endCursor")
    threads["pageInfo"] = {"hasNextPage": False, "endCursor": cursor}
    thread_nodes = threads.get("nodes") or []
    if any(not isinstance(t, dict) for t in thread_nodes) or any(
            not isinstance(c, dict) for t in thread_nodes if isinstance(t, dict)
            for c in ((t.get("comments") or {}).get("nodes") or [])):
        # A null thread could hide an unanswered finding, and a null comment shifts which
        # one started its thread: neither can be guessed around.
        incomplete.append("review threads (GitHub returned an empty thread or comment)")
    elif truncated(threads):
        incomplete.append("review threads")
    elif any(truncated(t.get("comments")) for t in thread_nodes):
        incomplete.append("review-thread comments (a thread longer than 50)")
    node["incomplete"] = incomplete


def fetch_prs(gh: GitHub) -> Tuple[Dict[str, Any], List[Dict[str, Any]]]:
    return with_rest_fallback(gh, lambda: fetch_prs_graphql(gh), lambda: fetch_prs_rest(gh))


def fetch_prs_graphql(gh: GitHub) -> Tuple[Dict[str, Any], List[Dict[str, Any]]]:
    nodes: List[Dict[str, Any]] = []
    cursor = None
    main: Dict[str, Any] = {}
    while True:
        data = gh.graphql(PRS_QUERY, {"owner": gh.owner, "name": gh.name, "cursor": cursor})
        repo = data["repository"]
        branch = repo.get("defaultBranchRef") or {}
        main = {"name": branch.get("name", "main"), "sha": (branch.get("target") or {}).get("oid", "")}
        page = repo["pullRequests"]
        if any(n is None for n in page["nodes"]):
            # No `errors` entry accompanies this (the same class of gap as the null
            # reaction on #1218); the node carries no number to complete over REST, and
            # dropping it would read as that PR no longer being open. Give up on GraphQL
            # for this fetch and let the REST fallback read the page directly.
            raise NullPageNode("pullRequests page held a null node with no GraphQL error")
        nodes.extend(page["nodes"])
        if not page["pageInfo"]["hasNextPage"]:
            break
        cursor = page["pageInfo"]["endCursor"]
    for node in nodes:
        complete_pr_node(gh, node)
    return main, nodes


def fetch_runs(gh: GitHub) -> Dict[str, List[Dict[str, Any]]]:
    running: List[Dict[str, Any]] = []
    for page in gh.rest_paginated("repos/{repo}/actions/runs?status=in_progress&per_page=50"):
        running.extend(page.get("workflow_runs", []))
    # Every status a run can wait in, not only `queued`: a run held in `waiting`,
    # `requested` or `pending` is work in line too (Codex on #989).
    queued: List[Dict[str, Any]] = []
    for status in WAITING_RUN_STATUSES:
        for page in gh.rest_paginated(f"repos/{{repo}}/actions/runs?status={status}&per_page=50"):
            queued.extend(page.get("workflow_runs", []))
    queued.sort(key=lambda run: run.get("created_at") or "")

    def summary(run: Dict[str, Any]) -> Dict[str, Any]:
        return {
            "id": run.get("id"),
            "workflow": run.get("name"),
            "branch": run.get("head_branch"),
            "sha": run.get("head_sha"),
            "event": run.get("event"),
            "createdAt": run.get("created_at"),
            "startedAt": run.get("run_started_at"),
            "attempt": run.get("run_attempt"),
            "url": run.get("html_url"),
            "status": run.get("status"),
        }

    def with_jobs(run: Dict[str, Any]) -> Dict[str, Any]:
        item = summary(run)
        jobs: List[Dict[str, Any]] = []
        for page in gh.rest_paginated(f"repos/{{repo}}/actions/runs/{run['id']}/jobs?filter=latest&per_page=100"):
            jobs.extend(page.get("jobs", []))
        item["jobsRunning"] = [
            {
                "name": job.get("name"),
                "runner": job.get("runner_name"),
                "startedAt": job.get("started_at"),
                "step": next((s.get("name") for s in job.get("steps") or [] if s.get("status") == "in_progress"), None),
            }
            for job in jobs if job.get("status") == "in_progress"
        ]
        item["jobsQueued"] = sum(1 for job in jobs if job.get("status") in ("queued", "waiting", "pending", "requested"))
        item["jobsDone"] = sum(1 for job in jobs if job.get("status") == "completed")
        return item

    # A run's own status says "queued" while any of its jobs still wait, even when
    # others are running on CI (observed when a 2 h old run on main had one job
    # in progress, listed as queued). So read the jobs of every active run and call a
    # run running when one of its jobs is.
    out_running, out_queued = [], []
    # A run can change status between the five listings.
    for run in {run["id"]: run for run in running + queued}.values():
        item = with_jobs(run)
        (out_running if item["jobsRunning"] else out_queued).append(item)
    out_queued.sort(key=lambda item: item.get("createdAt") or "")
    return {"running": out_running, "queued": out_queued}


_ISSUE_URL = re.compile(r"/issues/(\d+)$")


def fetch_coord_comments(gh: GitHub, since: dt.datetime) -> List[Dict[str, Any]]:
    """Every issue/PR conversation comment updated since `since` that carries a marker.

    One repo-wide endpoint, so a claim on any issue is found without knowing
    the issue in advance.
    """
    raw = gh.rest_paginated(f"repos/{{repo}}/issues/comments?since={iso(since)}&per_page=100")
    out = [c for c in map(coord_comment, raw) if c is not None]
    out.sort(key=lambda c: c["id"] or 0)
    return out


def coord_comment(comment: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """A REST comment in the snapshot's shape, or None if it carries no marker."""
    payload = marker.decode(comment.get("body"))
    if payload is None:
        return None
    match = _ISSUE_URL.search(comment.get("issue_url") or "")
    return {
        "id": comment.get("id"),
        "on": int(match.group(1)) if match else None,
        "createdAt": comment.get("created_at"),
        "url": comment.get("html_url"),
        "text": marker.strip(comment.get("body") or ""),
        "payload": payload,
        "author": comment_author(comment),  # attestations count only from a trusted user
    }


def fetch_targets(gh: GitHub, numbers: Iterable[int], branches: Iterable[str]) -> Dict[str, Any]:
    """State of claimed issues and existence of claimed branches."""
    numbers = sorted(set(numbers))
    branches = sorted(set(b for b in branches if b))
    if not numbers and not branches:
        return {"issues": {}, "branches": {}}
    return with_rest_fallback(gh, lambda: fetch_targets_graphql(gh, numbers, branches),
                              lambda: fetch_targets_rest(gh, numbers, branches))


def fetch_targets_graphql(gh: GitHub, numbers: List[int], branches: List[str]) -> Dict[str, Any]:
    """The GraphQL form: every claimed issue and branch in one aliased query."""
    parts = []
    for n in numbers:
        parts.append(
            f"i{n}: issueOrPullRequest(number: {n}) {{ "
            f"... on Issue {{ number title state url }} "
            f"... on PullRequest {{ number title state url }} }}"
        )
    for index, branch in enumerate(branches):
        qualified = json.dumps("refs/heads/" + branch)
        parts.append(f'b{index}: ref(qualifiedName: {qualified}) {{ target {{ oid ... on Commit {{ committedDate }} }} }}')
    query = "query($owner: String!, $name: String!) { repository(owner: $owner, name: $name) { %s } }" % " ".join(parts)
    repo = gh.graphql(query, {"owner": gh.owner, "name": gh.name})["repository"]
    issues = {n: repo.get(f"i{n}") for n in numbers}
    found = {}
    for index, branch in enumerate(branches):
        ref = repo.get(f"b{index}")
        found[branch] = None if ref is None else {
            "sha": (ref.get("target") or {}).get("oid"),
            "committedAt": (ref.get("target") or {}).get("committedDate"),
        }
    return {"issues": issues, "branches": found}


# MARK: - REST fallback
#
# Claude cloud sessions reach GitHub through a proxy that refuses GraphQL (HTTP 403,
# "GitHub GraphQL is not available from Claude Code sessions; use the REST API"),
# while REST works, writes included (probed 2026-09-24). The REST path builds the SAME
# node shape the GraphQL query returns, so review.py's rules stay the one
# implementation. It costs about seven calls per open PR (plus attach_first_annotations'
# reads for failed check runs, at most MAX_CHECK_RUN_READS) instead of one query for all of them, so it is
# used only where GraphQL is unavailable.
#
# The two need not see the same checks: on #1026's head (probed 2026-09-25) GraphQL's
# statusCheckRollup listed 18 contexts and left out a plugin test suite, a
# `workflow_dispatch` run, whose check runs REST's commits/{sha}/check-runs does list.


def rest_only(gh: GitHub) -> bool:
    return (os.environ.get("COORD_REST_ONLY") == "1"
            or os.environ.get("CLAUDE_CODE_REMOTE") == "true"
            or bool(getattr(gh, "graphql_blocked", False)))


def with_rest_fallback(gh: GitHub, graphql_call: Callable[[], Any], rest_call: Callable[[], Any]) -> Any:
    if not rest_only(gh):
        for _ in range(2):
            try:
                return graphql_call()
            except NullPageNode:
                continue  # retry a transient null once before rebuilding the PRs via REST
            except AppAuthError:
                raise
            except GitHubError as error:
                message = str(error).lower()
                if "403" not in message or "graphql is not available" not in message:
                    raise  # permission errors and quota exhaustion follow their own handlers
                gh.graphql_blocked = True  # type: ignore[attr-defined]
                break
    return rest_call()


_CLOSES = re.compile(r"(?i)\b(?:close[sd]?|fix(?:e[sd])?|resolve[sd]?)\s+#(\d+)")


def _upper(value: Optional[str]) -> Optional[str]:
    return value.upper() if isinstance(value, str) else value


def rest_review_threads(comments: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Review threads rebuilt from review comments: a reply's in_reply_to_id names the
    thread's first comment. REST does not expose resolution. A reply can still
    establish that a thread was answered."""
    threads: Dict[int, List[Dict[str, Any]]] = {}
    for comment in sorted(comments, key=lambda c: (c.get("created_at") or "", c.get("id") or 0)):
        root = comment.get("in_reply_to_id") or comment.get("id")
        threads.setdefault(root, []).append(comment)
    return [{"isResolved": None,
             "comments": {"nodes": [{"author": {"login": (c.get("user") or {}).get("login"),
                                               "__typename": (c.get("user") or {}).get("type")}} for c in thread]}}
            for thread in threads.values()]


def rest_opinionated_reviews(reviews: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Reduce REST reviews per non-bot reviewer. Keep any unreadable blockers
    in totalCount so the same partial-data guard applies as on GraphQL."""
    latest: Dict[str, Dict[str, Any]] = {}
    missing = 0
    for item in sorted(reviews, key=lambda r: ((r or {}).get("submitted_at") or "", (r or {}).get("id") or 0)):
        if not item or not item.get("state"):
            missing += 1
            continue
        user = item.get("user") or {}
        login = str(user.get("login") or "")
        utype = str(user.get("type") or "")
        state = str(item.get("state") or "").upper()
        if review.is_bot(login) or utype == "Bot":
            continue
        if not login:
            if state == "CHANGES_REQUESTED":
                missing += 1
            continue
        key = login.lower()
        if state == "DISMISSED":
            latest.pop(key, None)
        elif state in ("APPROVED", "CHANGES_REQUESTED"):
            latest[key] = {
                "state": state,
                "author": {"login": login, "__typename": "User"},
                "commit": {"oid": item.get("commit_id")},
                "submittedAt": item.get("submitted_at"),
                "authorAssociation": item.get("author_association"),
            }
    nodes = list(latest.values())
    return {"totalCount": len(nodes) + missing, "nodes": nodes}


def rest_pr_node(gh: GitHub, pull: Dict[str, Any]) -> Dict[str, Any]:
    number = pull["number"]
    sha = pull["head"]["sha"]
    detail = gh.rest(f"repos/{{repo}}/pulls/{number}")  # `mergeable` is only on the single-PR form
    files = rest_file_connection(gh, number, detail.get("changed_files"))
    reactions = gh.rest_paginated(f"repos/{{repo}}/issues/{number}/reactions?per_page=100")
    contexts = rest_contexts(gh, sha)
    attach_first_annotations(gh, sha, contexts)
    suites =[c for page in gh.rest_paginated(f"repos/{{repo}}/commits/{sha}/check-suites?per_page=100")
              for c in page.get("check_suites", [])]
    committed = None
    if not suites:
        committed = ((gh.rest(f"repos/{{repo}}/commits/{sha}") or {}).get("commit") or {}).get("committer", {}).get("date")
    review_comments = gh.rest_paginated(f"repos/{{repo}}/pulls/{number}/comments?per_page=100")
    raw_reviews = gh.rest_paginated(f"repos/{{repo}}/pulls/{number}/reviews?per_page=100")
    summaries = rest_codex_summary(gh, number)
    mergeable = detail.get("mergeable")
    return {
        "number": number,
        "title": pull.get("title", ""),
        "url": pull.get("html_url"),
        "author": {"login": (pull.get("user") or {}).get("login")},
        "isDraft": bool(pull.get("draft")),
        "isCrossRepository": not local_head(pull["head"], gh.repo),
        "headRefName": pull["head"].get("ref"),
        "headRefOid": sha,
        "baseRefName": (pull.get("base") or {}).get("ref"),
        "createdAt": pull.get("created_at"),
        "updatedAt": pull.get("updated_at"),
        "mergeable": "MERGEABLE" if mergeable is True else "CONFLICTING" if mergeable is False else "UNKNOWN",
        "labels": {"nodes": [{"name": l["name"]} for l in pull.get("labels") or []]},
        "files": files,
        "reactions": {"nodes": [{"content": REACTION_NAMES.get(r.get("content"), _upper(r.get("content"))),
                                 "createdAt": r.get("created_at"), "user": {"login": (r.get("user") or {}).get("login")}}
                                for r in reactions]},
        "closingIssuesReferences": {"nodes": [{"number": int(n)} for n in _CLOSES.findall(pull.get("body") or "")]},
        "commits": {"nodes": [{"commit": {
            "oid": sha,
            "committedDate": committed,
            "checkSuites": {"nodes": [{"createdAt": c.get("created_at")} for c in suites]},
            "statusCheckRollup": {"contexts": {"nodes": contexts}},
        }}]},
        "reviewThreads": {"pageInfo": {"hasNextPage": False}, "nodes": rest_review_threads(review_comments)},
        "latestOpinionatedReviews": rest_opinionated_reviews(raw_reviews),
        "comments": {"totalCount": len(summaries), "nodes": summaries},
        "incomplete": [],
    }


def fetch_prs_rest(gh: GitHub) -> Tuple[Dict[str, Any], List[Dict[str, Any]]]:
    branch = runtime.default_branch(gh)
    ref = gh.rest(f"repos/{{repo}}/git/ref/heads/{urllib.parse.quote(branch, safe='/')}") or {}
    main = {"name": branch, "sha": (ref.get("object") or {}).get("sha", "")}
    pulls = gh.rest_paginated("repos/{repo}/pulls?state=open&per_page=100")
    return main, [rest_pr_node(gh, pull) for pull in pulls]


def fetch_targets_rest(gh: GitHub, numbers: List[int], branches: List[str]) -> Dict[str, Any]:
    issues: Dict[int, Any] = {}
    for number in numbers:
        try:
            issue = gh.rest(f"repos/{{repo}}/issues/{number}")
        except NotFound:
            issues[number] = None
            continue
        state = (issue.get("state") or "").upper()
        if (issue.get("pull_request") or {}).get("merged_at"):
            state = "MERGED"
        issues[number] = {"number": number, "title": issue.get("title", ""), "state": state, "url": issue.get("html_url")}
    found: Dict[str, Any] = {}
    for branch in branches:
        try:
            data = gh.rest(f"repos/{{repo}}/branches/{urllib.parse.quote(branch, safe='/')}")
        except NotFound:
            found[branch] = None
            continue
        commit = (data or {}).get("commit") or {}
        found[branch] = {"sha": commit.get("sha"),
                         "committedAt": ((commit.get("commit") or {}).get("committer") or {}).get("date")}
    return {"issues": issues, "branches": found}


# MARK: - Compute


def summarize_pr(pr: Dict[str, Any], repo: Optional[str] = None) -> Dict[str, Any]:
    files = pr.get("files") or {}
    incomplete = list(pr.get("incomplete") or [])
    if truncated(files):
        incomplete.append("changed files")
    if "reviews" not in incomplete and _reviews_incomplete(pr):
        incomplete.append("reviews")
    author = str((pr.get("author") or {}).get("login") or "")
    if config.get("disallow_self_approve") and not author:
        incomplete.append("PR author (required to exclude self-approval)")
    findings, missing_resolution = review.finding_status(pr)
    if missing_resolution:
        incomplete.append("human review threads (REST omits resolution status, check via GraphQL)")
    trusted = trusted_attesters(repo) if repo else frozenset(login.lower() for login in train.owner_logins())
    return {
        "number": pr["number"],
        "title": pr.get("title", ""),
        "url": pr.get("url"),
        "author": author,
        "branch": pr.get("headRefName"),
        "head": pr.get("headRefOid"),
        "base": pr.get("baseRefName"),
        "isDraft": bool(pr.get("isDraft")),
        "fromFork": bool(pr.get("isCrossRepository")),
        "mergeable": pr.get("mergeable"),
        "updatedAt": pr.get("updatedAt"),
        "labels": [l["name"] for l in ((pr.get("labels") or {}).get("nodes")) or []],
        "closes": [n["number"] for n in ((pr.get("closingIssuesReferences") or {}).get("nodes")) or []],
        # With the repository, so the train never closes an issue of another repository by number.
        "closesRefs": [{"number": n.get("number"), "repo": ((n.get("repository") or {}).get("nameWithOwner")) or ""}
                       for n in ((pr.get("closingIssuesReferences") or {}).get("nodes")) or []],
        "files": file_paths(files),
        "filesTruncated": truncated(files),
        "ci": review.ci_state(pr),
        "codex": review.codex_state(pr),
        "humanReviews": review.human_reviews(pr, trusted),
        "unansweredFindings": findings,
        "incomplete": incomplete,
    }


def local_prs_by_branch(prs: List[Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
    """Open PRs from THIS repository by branch name. A fork's PR can use the same
    branch name as local work; it must never be taken for it (Codex on #989)."""
    return {pr["branch"]: pr for pr in prs if not pr.get("fromFork")}


def resolve_claims(
    comments: List[Dict[str, Any]],
    targets: Dict[str, Any],
    prs: List[Dict[str, Any]],
    now: dt.datetime,
    outage_windows: Optional[List[Dict[str, Any]]] = None,
) -> List[Dict[str, Any]]:
    """Active claims, oldest first, with their PR, branch and staleness.

    The stale clock stops while the claim's agent is down in an outage (outage.py): a
    Claude claim does not go stale because the weekly usage limit fell in the middle of it.

    Per (issue, agent) the newest claim/release wins. Several agents with active
    claims on one issue are all shown; the earliest (lowest comment id) holds it
    and the rest are marked contested. GitHub comments have no compare-and-swap,
    so two simultaneous claims can both post — the board makes that visible
    instead of pretending it cannot happen.
    """
    pr_by_branch = local_prs_by_branch(prs)
    merged_by_branch = targets.get("merged") or {}
    claims: List[Dict[str, Any]] = []
    for comment in latest_claims(comments):
        payload = comment["payload"]
        issue, agent = payload["issue"], payload["agent"]
        target = (targets.get("issues") or {}).get(issue) or {}
        if target.get("state") in ("CLOSED", "MERGED"):
            continue
        branch = payload.get("branch") or ""
        pr = pr_by_branch.get(branch)
        branch_state = (targets.get("branches") or {}).get(branch)
        claimed_at = review.parse_time(comment["createdAt"]) or now
        activity = [claimed_at]
        if branch_state and branch_state.get("committedAt"):
            activity.append(review.parse_time(branch_state["committedAt"]) or claimed_at)
        if pr and pr.get("updatedAt"):
            activity.append(review.parse_time(pr["updatedAt"]) or claimed_at)
        last_activity = max(activity)
        merged = merged_by_branch.get(branch) if pr is None else None
        merged_pr = merged["number"] if merged and (review.parse_time(merged["mergedAt"]) or now) >= claimed_at else None
        claim_human = str(payload.get("human") or "").strip().lstrip("@")
        if not claim_human:
            author = comment.get("author") or {}
            login = str(author.get("login") or "")
            if login and not is_bot_login(login) and str(author.get("type") or "") in ("", "User"):
                claim_human = login
        claims.append({
            "issue": issue,
            "title": target.get("title", ""),
            "agent": agent,
            "human": claim_human,
            "branch": branch,
            "files": [n for n in (normalize_path(str(f)) for f in payload.get("files") or []) if n],
            "note": payload.get("note", ""),
            "claimedAt": comment["createdAt"],
            "commentId": comment["id"],
            "url": comment["url"],
            "pr": pr["number"] if pr else None,
            "branchPushed": branch_state is not None,
            "lastActivity": iso(last_activity),
            # The claim's PR merged (`Refs #N`, so the issue stayed open): its work is done (#1110).
            "mergedPr": merged_pr,
            "stale": merged_pr is not None or pr is None and (
                now - last_activity - outage.paused_time(outage_windows or [], agent, last_activity, now, human=claim_human)
                > dt.timedelta(hours=STALE_HOURS)),
            "contested": False,
        })
    claims.sort(key=lambda c: c["commentId"] or 0)
    holders: Dict[int, str] = {}
    for claim in claims:
        if claim["issue"] in holders and holders[claim["issue"]] != claim["agent"]:
            claim["contested"] = True
        holders.setdefault(claim["issue"], claim["agent"])
    return claims


def latest_claims(comments: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """The claim comments still standing: per (issue, agent) the newest claim/release wins,
    `release --everyone` clears an issue, and a claim's `takesOverFrom` retires the
    holders it names. Issue state, PRs and staleness are resolve_claims'."""
    latest: Dict[Tuple[int, str], Dict[str, Any]] = {}
    for comment in comments:
        payload = comment["payload"]
        kind = payload.get("kind")
        if kind not in ("claim", "release"):
            continue
        issue = payload.get("issue")
        agent = payload.get("agent")
        if not isinstance(issue, int) or issue != comment.get("on") or not agent:
            continue
        if kind == "release" and payload.get("everyone"):
            for key in [k for k in latest if k[0] == issue]:
                latest.pop(key)
            continue
        if kind == "claim":
            # A forced claim (`claim --force`) retires the holders it names.
            for previous in payload.get("takesOverFrom") or []:
                latest.pop((issue, previous), None)
        latest[(issue, agent)] = comment
    return [c for c in latest.values() if c["payload"].get("kind") == "claim"]


MAX_CLOSED_PR_PAGES = 10


def local_head(head: Dict[str, Any], repo: str) -> bool:
    return ((head.get("repo") or {}).get("full_name") or "").lower() == repo.lower()


def fetch_merged_branches(gh: GitHub, branches: Iterable[str], since: dt.datetime) -> Dict[str, Dict[str, Any]]:
    """The newest PR from this repository merged since `since` for each of `branches`:
    branch -> {number, mergedAt} (#1110). A claim whose `Refs #N` PR merged is matched by
    branch, as the board matches an open PR.

    Closed PRs newest-updated first, a page at a time, stopping at the first PR last
    updated before `since`: a PR merged after a claim was updated after it too. Usually
    one call. Explicit pages, not rest_paginated, which would read every closed PR."""
    wanted = {b for b in branches if b}
    found: Dict[str, Dict[str, Any]] = {}
    if not wanted:
        return found
    for page in range(1, MAX_CLOSED_PR_PAGES + 1):
        pulls = gh.rest(f"repos/{{repo}}/pulls?state=closed&sort=updated&direction=desc&per_page=100&page={page}") or []
        for pull in pulls:
            head = pull.get("head") or {}
            branch, merged_at = head.get("ref"), pull.get("merged_at")
            if (branch in wanted and merged_at and local_head(head, gh.repo)
                    and merged_at > (found.get(branch) or {}).get("mergedAt", "")):
                found[branch] = {"number": pull["number"], "mergedAt": merged_at}
        oldest = review.parse_time((pulls[-1] if pulls else {}).get("updated_at"))
        if len(pulls) < 100 or oldest is None or oldest < since:
            break
    return found


def merged_candidates(comments: List[Dict[str, Any]], prs: List[Dict[str, Any]],
                      closed: Iterable[int] = ()) -> Tuple[List[str], Optional[dt.datetime]]:
    """The branches of standing claims on issues not in `closed` that have no open PR, and
    the earliest of those claims: what fetch_merged_branches must look for."""
    open_branches = set(local_prs_by_branch(prs))
    closed = set(closed)
    pending = [c for c in latest_claims(comments)
               if c["payload"]["issue"] not in closed and (c["payload"].get("branch") or "") not in open_branches
               and c["payload"].get("branch")]
    times = [t for t in (review.parse_time(c["createdAt"]) for c in pending) if t is not None]
    return sorted({c["payload"]["branch"] for c in pending}), (min(times) if times else None)


def claim_prs_rest(gh: GitHub) -> List[Dict[str, Any]]:
    """Open PRs with their files, for claim_view: the list, then one call per PR."""
    prs = []
    for p in gh.rest_paginated("repos/{repo}/pulls?state=open&per_page=100"):
        files = rest_file_connection(gh, p["number"], p.get("changed_files"))
        prs.append({
            "number": p["number"], "title": p.get("title", ""), "url": p.get("html_url"),
            "branch": (p.get("head") or {}).get("ref"),
            "fromFork": not local_head(p.get("head") or {}, gh.repo),
            "updatedAt": p.get("updated_at"), "files": file_paths(files), "filesTruncated": truncated(files),
        })
    return prs


def claim_prs_graphql(gh: GitHub) -> List[Dict[str, Any]]:
    """claim_prs_rest's result in one query per 50 PRs; a PR with more than 100 files or
    a rename is completed over REST, as complete_pr_node does."""
    out: List[Dict[str, Any]] = []
    cursor = None
    while True:
        page = gh.graphql(CLAIM_PRS_QUERY, {"owner": gh.owner, "name": gh.name, "cursor": cursor})
        page = page["repository"]["pullRequests"]
        for node in page["nodes"]:
            if node is None:
                raise NullPageNode("pullRequests page held a null node with no GraphQL error")
            files = complete_files(gh, node)
            out.append({"number": node["number"], "title": node.get("title", ""), "url": node.get("url"),
                        "branch": node.get("headRefName"), "fromFork": bool(node.get("isCrossRepository")),
                        "updatedAt": node.get("updatedAt"), "files": file_paths(files), "filesTruncated": truncated(files)})
        if not page["pageInfo"]["hasNextPage"]:
            return out
        cursor = page["pageInfo"]["endCursor"]


def claim_view(gh: GitHub, issue: int, now: Optional[dt.datetime] = None) -> Dict[str, Any]:
    """What `coord claim` reads (#1109): open PRs with their files and the standing claims,
    without the board's reviews, CI, runs, train and conductor state.

    In REST-only mode the board cost about 250 calls and 100 s (2026-09-28), mostly an
    issue and a branch read for every claim record in the window. This is one call for the
    open PRs and one per open PR for its files, the record window, one listing of the
    issues closed since the oldest standing claim, the merged-PR pages, and a branch read
    only for the claims on `issue` (their staleness is shown when they block). Where
    GraphQL works, the open PRs and their files are one query."""
    now = now or now_utc()
    prs = with_rest_fallback(gh, lambda: claim_prs_graphql(gh), lambda: claim_prs_rest(gh))
    comments = fetch_coord_comments(gh, now - dt.timedelta(days=CLAIM_WINDOW_DAYS))
    standing = latest_claims(comments)
    closed: Set[int] = set()
    times = [t for t in (review.parse_time(c["createdAt"]) for c in standing) if t is not None]
    if times:
        # A claim comment bumps its issue's updated_at, so this lists every closed issue a
        # standing claim is on (PRs too: the issues endpoint lists both).
        closed = {i["number"] for i in gh.rest_paginated(
            f"repos/{{repo}}/issues?state=closed&since={iso(min(times))}&per_page=100")}
    branches, since = merged_candidates(comments, prs, closed)
    mine = [c["payload"].get("branch") or "" for c in standing if c["payload"]["issue"] == issue]
    targets = fetch_targets(gh, [], mine)
    targets["issues"] = {n: {"state": "CLOSED"} for n in closed}
    targets["merged"] = fetch_merged_branches(gh, branches, since) if since else {}
    resolved = resolve_claims(comments, targets, prs, now, outage.windows(comments))
    return {"prs": prs, "claims": [c for c in resolved if c["mergedPr"] is None],
            "staleClaims": [c for c in resolved if c["mergedPr"] is not None]}


def normalize_path(path: str) -> str:
    """A claimed path in the repository-relative form GitHub uses for PR files.

    `./a/b`, `a//b`, `a/c/../b` and `a/b/` all become `a/b`, so a claim spelled either
    way overlaps the same PR file (Codex on #989). Returns "" for a path that leaves the
    repository or names its root; callers reject those.
    """
    text = (path or "").strip().replace("\\", "/")
    if not text or text.startswith("/") or re.match(r"^[A-Za-z]:", text):
        return ""
    normal = posixpath.normpath(text)
    if normal in (".", "..") or normal.startswith("../"):
        return ""
    return normal


def _overlap_pairs(files: List[str], other: List[str]) -> Iterable[Tuple[str, str]]:
    """Match exact paths and directory ancestors without comparing every pair of files."""
    left = {p.rstrip("/") for p in files}
    right = {p.rstrip("/") for p in other}
    for path in left & right:
        yield path, path
    for children, parents, child_on_left in ((left, right, True), (right, left, False)):
        for child in children:
            end = child.rfind("/")
            while end > 0:
                parent = child[:end]
                if parent in parents:
                    yield (child, parent) if child_on_left else (parent, child)
                end = child.rfind("/", 0, end)


def work_items(prs: List[Dict[str, Any]], claims: List[Dict[str, Any]]) -> List[Tuple[str, List[str], Dict[str, Any]]]:
    """Each piece of in-flight work with every file it touches or expects to.

    A PR's entry includes the declared files of the claims linked to it: files the
    claim expects but the PR has not touched yet still count. Shared by the board's
    overlap list and by `coord claim`'s warning, so the two cannot disagree.
    """
    items: List[Tuple[str, List[str], Dict[str, Any]]] = []
    for pr in prs:
        declared = [f for c in claims if c["pr"] == pr["number"] for f in c["files"]]
        items.append((f"PR #{pr['number']}", sorted(set(pr["files"]) | set(declared)),
                      {"pr": pr["number"], "branch": pr["branch"], "fork": bool(pr.get("fromFork"))}))
    for claim in claims:
        if claim["pr"] is None and claim["files"]:
            items.append((f"claim #{claim['issue']} ({claim['agent']})", claim["files"],
                          {"issue": claim["issue"], "branch": claim.get("branch", "")}))
    return items


def overlapping(files: List[str], other: List[str]) -> List[str]:
    matched = {f for f, _ in _overlap_pairs(files, other)}
    return sorted({f for f in files if f.rstrip("/") in matched})


def describe_overlap(files: List[str], other: List[str], files_label: str = "", other_label: str = "") -> List[str]:
    """The overlap of two pieces of work in words that name what each declared (#1069).

    A path both name is shown once. A directory one side declared is shown as that
    directory with the other side's paths inside it, e.g. `Tests/X/ (directory, claim #7),
    which contains: A.swift`, so a new file is not read as one the other work touches.
    Without `files_label` (`coord claim`, where `files` are the claimant's own), a
    directory of the claimant's is shown as the other side's paths `(inside Tests/X/)`.
    Bound the detail to what the board/claim command can display: nested directory
    claims must not multiply the snapshot's size by repeating every child path.
    """
    same, dirs = set(), {}  # dirs: (declaring side, directory) -> [count, up to three paths]
    for f, g in _overlap_pairs(files, other):
        if f == g:
            same.add(f)
            continue
        key, child = (("other", g), f) if len(f) > len(g) else (("files", f), g)
        count, sample = dirs.setdefault(key, [0, set()])
        dirs[key][0] = count + 1
        if len(sample) < 3:
            sample.add(child)
        elif child < max(sample):
            sample.remove(max(sample))
            sample.add(child)
    limit = 5  # coord claim displays five; the board displays only three
    out = sorted(same)[:limit]
    omitted = max(0, len(same) - limit)
    for (side, directory), (count, inside) in sorted(dirs.items(), key=lambda item: (item[0][1], item[0][0])):
        if len(out) == limit:
            omitted += 1
            continue
        label = (other_label if side == "other" else files_label).split(" (")[0]  # "claim #7 (agent)" -> "claim #7"
        if side == "files" and not files_label:
            names = ", ".join(sorted(inside))
            more = f", +{count - len(inside)} more" if count > len(inside) else ""
            out.append(f"{names}{more} (inside {directory}/)")
            continue
        names = ", ".join(sorted(p[len(directory) + 1:] for p in inside))
        more = f", +{count - len(inside)} more" if count > len(inside) else ""
        out.append(f"{directory}/ (directory{', ' + label if label else ''}), which contains: {names}{more}")
    if omitted:
        out.append(f"+{omitted} more overlap locations")
    return out


def overlaps(prs: List[Dict[str, Any]], claims: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Pairs of in-flight work touching the same files. A warning, never a lock."""
    items = [(label, files) for label, files, _ in work_items(prs, claims)]
    out = []
    for i in range(len(items)):
        for j in range(i + 1, len(items)):
            shared = overlapping(items[i][1], items[j][1])
            if shared:
                entry = {"a": items[i][0], "b": items[j][0], "files": shared}
                described = describe_overlap(items[i][1], items[j][1], items[i][0], items[j][0])
                if described != shared:  # a directory on one side: say whose (#1069)
                    entry["described"] = described
                out.append(entry)
    return out


# Attestations: records that name one head, and the PR field each sets. `review-clean`
# is what `coord train review` writes; `review-substitute` is what `train
# substitute-review` wrote before 2026-09-26, and still counts for the head it names.
#
# Anyone who can comment can write a marker, bots included: the Codex connector, whose
# text a PR can steer, and coord's own app, which has issues:write. So an attestation
# counts only when GitHub names a trusted user as its comment's author. The attestation
# commands always post on the user identity (cli.ATTESTATIONS never run on the app), so
# every real record passes.
HEAD_RECORDS = {
    "review-clean": "reviewedHead",
    "review-substitute": "reviewedHead",
    "owner-approve": "ownerApprovedHead",
    "alex-approve": "ownerApprovedHead",
}
# Shown for the reviewer app's login when config `reviewer_bot_login` is unset: not a valid
# GitHub login, so nothing (not even an author with no login) ever equals it.
NO_SIDECHAIN_LOGIN = "<reviewer-not-configured>"


def sidechain_login() -> str:
    """The reviewer app's login (config `reviewer_bot_login`, e.g. "my-bot[bot]"); the
    sentinel NO_SIDECHAIN_LOGIN when the reviewer is not configured."""
    return config.get("reviewer_bot_login") or NO_SIDECHAIN_LOGIN


def configured_app_logins() -> List[str]:
    """The app logins the repository names (config `coord_app_login`, `reviewer_bot_login`),
    as written."""
    return [login for login in (config.get("coord_app_login"), config.get("reviewer_bot_login")) if login]


def is_bot_login(login: Any) -> bool:
    """A GitHub App's login: "<slug>[bot]". No user account can have that name."""
    return isinstance(login, str) and len(login) > len("[bot]") and login.lower().endswith("[bot]")


def trusted_app_logins() -> FrozenSet[str]:
    """App logins whose coord records count (handoffs, acks, give-ups, mailbox posts), lower
    case: the app coord itself posts as in app mode (config `coord_app_login`) and the
    reviewer app (`reviewer_bot_login`). Repository settings, so every reader agrees, with or
    without an app config of its own. A value without the [bot] suffix trusts nobody: it
    would otherwise name a user account anyone could register (`coord doctor` warns)."""
    return frozenset(login.lower() for login in configured_app_logins() if is_bot_login(login))


def trusted_app_author(author: Optional[Dict[str, Any]]) -> bool:
    """Whether `author` is one of the trusted app logins (compared without case)."""
    login = str((author or {}).get("login") or "")
    return is_bot_login(login) and login.lower() in trusted_app_logins()


def __getattr__(name: str) -> Any:
    # SIDECHAIN_LOGIN stays an attribute for other modules, read from config on each access.
    if name == "SIDECHAIN_LOGIN":
        return sidechain_login()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def sidechain_blocks(comment: Dict[str, Any], payload: Dict[str, Any]) -> Optional[str]:
    """The head a comment blocks: a `review` marker with verdict `changes`, posted by the
    app itself (anyone can write a marker; Codex on #1049). Such a head is held whatever
    else is said of it (Codex's 👍 included); only a new head answers it."""
    author = comment.get("author")
    login = author.get("login") if isinstance(author, dict) else ((comment.get("user") or {}).get("login"))
    if login != sidechain_login():
        return None
    if payload.get("kind") == "review" and payload.get("verdict") == "changes" and isinstance(payload.get("head"), str):
        return payload["head"]
    return None


def trusted_attesters(repo: str) -> FrozenSet[str]:
    """Configured human approvers (`owner_logins` / `owner_login`), defaulting to the repo owner."""
    return frozenset(login.lower() for login in train.owner_logins(repo))


def comment_author(comment: Dict[str, Any]) -> Dict[str, str]:
    """A REST comment's author: its login and account type ("User", "Bot"; "" if absent)."""
    user = comment.get("user") or {}
    return {"login": str(user.get("login") or ""), "type": str(user.get("type") or "")}


def trusted_attestation(author: Optional[Dict[str, Any]], repo: str) -> bool:
    """Whether an attestation posted by `author` counts: a user, never a bot, whose
    login is in trusted_attesters(repo)."""
    login = str((author or {}).get("login") or "")
    account = str((author or {}).get("type") or "")
    if not login or login.endswith("[bot]") or account not in ("", "User"):
        return False
    return login.lower() in trusted_attesters(repo)


def attach_head_records(prs: List[Dict[str, Any]], comments: List[Dict[str, Any]], repo: str) -> None:
    """Set each PR's `reviewedHead`, `reviewedBy`, `ownerApprovedHead`, and `ownerApprovedBy`:
    the head and trusted author its newest review-clean/review-substitute or
    owner-approve/alex-approve comment names, counting only comments a trusted user posted
    (trusted_attestation) on the PR the record names, as train_step.train_added does."""
    latest: Dict[Tuple[int, str], Tuple[Any, str]] = {}
    for comment in comments:  # oldest first
        payload = comment["payload"]
        field = HEAD_RECORDS.get(payload.get("kind"))
        on_its_pr = isinstance(payload.get("pr"), int) and comment.get("on") == payload["pr"]
        if field and on_its_pr and trusted_attestation(comment.get("author"), repo):
            author_login = str(((comment.get("author") or {}).get("login")) or "")
            latest[(payload["pr"], field)] = (payload.get("head"), author_login)
    # For the board; the train re-reads each queued PR's whole history (train_step.train_added),
    # so a block older than this snapshot's comment window still holds there.
    blocked: Dict[int, set] = {}
    for comment in comments:
        head = sidechain_blocks(comment, comment["payload"])
        if head and comment.get("on") == comment["payload"].get("pr") and isinstance(comment.get("on"), int):
            blocked.setdefault(comment["payload"]["pr"], set()).add(head)
    for pr in prs:
        for field in set(HEAD_RECORDS.values()):
            head_val, by_login = latest.get((pr["number"], field), (None, ""))
            pr[field] = head_val
            if field == "ownerApprovedHead":
                pr["ownerApprovedBy"] = by_login or None
            elif field == "reviewedHead":
                pr["reviewedBy"] = by_login or None
        pr["alexApprovedHead"] = pr["ownerApprovedHead"]
        pr["sidechainBlockedHeads"] = sorted(blocked.get(pr["number"], ()))


def train_queue(prs: List[Dict[str, Any]], comments: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """PRs carrying the train label, in the order they were added."""
    added: Dict[int, Dict[str, Any]] = {}
    for comment in comments:
        payload = comment["payload"]
        if payload.get("kind") == "train-add" and isinstance(payload.get("pr"), int) and comment.get("on") == payload["pr"]:
            added[payload["pr"]] = {"at": comment["createdAt"], "agent": payload.get("agent"), "head": payload.get("head")}
    queue = []
    for pr in prs:
        if TRAIN_LABEL not in pr["labels"]:
            continue
        entry = added.get(pr["number"], {})
        queue.append({
            "pr": pr["number"],
            "addedAt": entry.get("at"),
            "agent": entry.get("agent"),
            "headAtAdd": entry.get("head"),
            "headMoved": bool(entry.get("head")) and entry.get("head") != pr["head"],
        })
    queue.sort(key=lambda q: (q["addedAt"] or "9999", q["pr"]))
    return queue


def labelled_records() -> Dict[str, Tuple[str, ...]]:
    """The label that says a PR has a record, and the record's kind (any of them)."""
    return {
        train.REVIEWED_LABEL: ("review-clean", "review-substitute"),
        train.owner_approved_label(): ("owner-approve", "alex-approve"),
        TRAIN_LABEL: ("train-add",),
    }


def with_aged_head_records(gh: GitHub, prs: List[Dict[str, Any]], comments: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """`comments` plus the whole history of each PR whose label promises a record the
    window does not hold: `reviewed`, `<owner_approved_label>` or `train` on a PR whose
    review, approval or train-add was last touched more than CLAIM_WINDOW_DAYS ago.

    API cost: one paginated call per such PR per snapshot, and none for a PR whose
    records are all in the window, so it fires only when a head has sat that long.
    For head records and the train queue only: old claims, messages and leases stay
    out of the rest of the snapshot."""
    seen = {(c["payload"].get("pr"), c["payload"].get("kind")) for c in comments
            if c.get("on") == c["payload"].get("pr")
            and (c["payload"].get("kind") not in HEAD_RECORDS or trusted_attestation(c.get("author"), gh.repo))}
    extra: List[Dict[str, Any]] = []
    for pr in prs:
        number = pr["number"]
        if not any(label in pr["labels"] and not any((number, kind) in seen for kind in kinds)
                   for label, kinds in labelled_records().items()):
            continue
        for raw in gh.rest_paginated(f"repos/{{repo}}/issues/{number}/comments?per_page=100"):
            comment = coord_comment(raw)
            if comment is not None and comment["on"] == number and comment["payload"].get("pr") == number:
                extra.append(comment)
    if not extra:
        return comments
    merged = {c["id"]: c for c in comments}
    merged.update({c["id"]: c for c in extra})
    return sorted(merged.values(), key=lambda c: c["id"] or 0)


def build(gh: GitHub, now: Optional[dt.datetime] = None) -> Dict[str, Any]:
    now = now or now_utc()
    main, pr_nodes = fetch_prs(gh)
    prs = [summarize_pr(node, repo=gh.repo) for node in pr_nodes]
    runs = fetch_runs(gh)
    comments = fetch_coord_comments(gh, now - dt.timedelta(days=CLAIM_WINDOW_DAYS))
    claim_payloads = [c["payload"] for c in latest_claims(comments)]
    targets = fetch_targets(
        gh,
        [p["issue"] for p in claim_payloads if isinstance(p.get("issue"), int)],
        [p.get("branch") or "" for p in claim_payloads],
    )
    records = with_aged_head_records(gh, prs, comments)
    attach_head_records(prs, records, gh.repo)
    closed = [n for n, t in targets["issues"].items() if (t or {}).get("state") in ("CLOSED", "MERGED")]
    branches, since = merged_candidates(comments, prs, closed)
    targets["merged"] = fetch_merged_branches(gh, branches, since) if since else {}
    outage_windows = outage.windows(comments)
    resolved = resolve_claims(comments, targets, prs, now, outage_windows)
    # A claim whose PR merged is done: out of flight and overlaps, kept here (#1110).
    claims = [c for c in resolved if c["mergedPr"] is None]
    # A `send` message, or any other record addressed to someone (the train's held notice).
    messages = [c for c in comments if c["payload"].get("kind") == "msg" or marker.recipients(c["payload"])]
    return {
        "schema": 1,
        "generatedAt": iso(now),
        "repo": gh.repo,
        "main": main,
        "prs": prs,
        "claims": claims,
        "overlaps": overlaps(prs, claims),
        "train": train_queue(prs, records),
        "runs": runs,
        "messages": messages,
        # Outage windows of the last CLAIM_WINDOW_DAYS; `active` ones are what the board shows.
        "outages": [outage.serialize(w) for w in outage_windows],
        "conductor": {"hosts": lease.hosts(comments, now, gh.repo), "pause": lease.pause(comments, now, gh.repo),
                      "escalations": lease.escalations(comments, now, gh.repo)},
        "staleClaims": [c for c in resolved if c["mergedPr"] is not None],
        "claimComments": [c for c in comments if c["payload"].get("kind") in ("claim", "release")],
        "apiCalls": gh.calls,
    }
