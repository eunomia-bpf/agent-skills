#!/usr/bin/env python3
"""Deterministic worklist for the eunomia community patrol.

Walks every public, non-archived, non-fork repository of the organization
through the GitHub API (gh), and the pages of the eunomia.dev sitemap, and
lists what needs attention, item by item. Every category has a level:

WARN  the patrol works every item in this run: the operator's latest comments
      on closed issues and pull requests, failing default branches and
      pull request CI, conflicting pull requests and pull requests whose
      base requires an up-to-date branch (rebase them), workflow runs waiting for approval or queued
      for hours, offline self-hosted runners, workflows GitHub disabled for
      inactivity, secret, code and dependency alerts, reported bugs with
      neither a fix pull request nor a `false positive` label, requested
      features without a linked pull request, pull requests without a patrol
      review of their head, unresolved review threads on the patrol's own
      pull requests, ready pull requests in small independent
      repositories (the patrol merges them), authors silent for two weeks,
      issues, pull requests and Discussions whose last word is not a
      maintainer's, and broken site pages.
INFO  reported for maintainers: pull requests ready to merge elsewhere, bugs
      fixed on the default branch waiting to be closed, releases far behind
      the default branch, manually disabled workflows, unlabeled issues,
      first-time contributors, growth metrics, and the checks the token could
      not read.

A small independent repository has fewer than 240 stars and is no git
submodule of another repository in the organization. Before a ready pull
request there is listed for the patrol to merge (once its review finds it
normal), the repository is also checked for dependents: its GitHub dependents
page, a package of its own on crates.io, npm or PyPI, and another repository
of the organization that names it in a manifest, on the default branch or in
an open pull request. Any of them sends the pull request to a maintainer.

The patrol posts from the operator's account and ends its own reviews and
comments with `*AI patrol review*`; the same account without that mark is the
operator, whose comments count as waiting for a patrol reply.

The script only reads, and it is a hint: the patrol works the items, finds
what the list misses, repairs the script when it is wrong, and runs it again
at the end of the run; the difference between the two outputs is the run's
result.

Usage: patrol_worklist.py [--org eunomia-bpf] [--patrol yunwei37]
                          [--site SITEMAP_URL | --no-site]
                          [--growth] [--previous earlier.json]
                          [--json out.json] [--markdown]
"""
import argparse
import base64
import concurrent.futures
import datetime as dt
import fnmatch
import functools
import json
import os
import re
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET

try:
    import yaml
except ImportError:  # publish_block then counts every push workflow as publishing
    yaml = None

MAINTAINER = {"OWNER", "MEMBER", "COLLABORATOR"}
# The patrol posts from the operator's account; its own reviews and comments
# carry this marker (or the longer footer it used before 2026-11-13). The same
# account without a marker is the operator, whom the patrol answers.
PATROL_MARKS = ("ai patrol review",
                "ai-generated response; a maintainer will review and follow up later")
FIRST_TIMER = {"FIRST_TIME_CONTRIBUTOR", "FIRST_TIMER"}
# Every patrol comment opens with "Verdict: ..." (SKILL.md, Review verdicts),
# and a reviewed pull request carries exactly one of these labels. Comments
# posted before the rule (2026-11-15) are left as they are.
# The verdict line is the table's line, then optionally " — reason"; the
# longer phrase is tested first where both could match.
VERDICT = "Verdict:"
READY = "Verdict: ready to merge"
READY_CI = "Verdict: ready to merge once CI is green"
VERDICT_SINCE = "2026-11-15T00:00:00Z"
READY_LABEL = "AI review: ready to merge"


def log(message):
    print(message, file=sys.stderr, flush=True)


NOT_READY_LABELS = {"AI review: merge after CI", "AI review: needs fixes",
                    "AI review: design problem", "AI review: not recommended",
                    "AI review: discussion"}
VERDICT_LABELS = NOT_READY_LABELS | {READY_LABEL}
# Every open pull request carries exactly one (SKILL.md, Priority labels).
PRIORITIES = ("high", "medium", "low")
PRIORITY_LABELS = {f"priority: {p}": p for p in PRIORITIES}


def first_line(node):
    lines = ((node or {}).get("body") or "").strip().splitlines()
    return lines[0].strip() if lines else ""


def is_ready(node):
    """The first line states ready to merge, with or without a reason.

    "ready to merge once CI is green" means the opposite for merging —
    checks are still running — and shares the prefix, so it is excluded.
    """
    line = first_line(node)
    return (line == READY or line.startswith(READY + " ")) \
        and not (line == READY_CI or line.startswith(READY_CI + " "))


def verdict_missing(node, patrol):
    """A patrol comment since the rule that does not open with its verdict."""
    return (node is not None and by_patrol(node, patrol)
            and (node.get("createdAt") or "") >= VERDICT_SINCE
            and not first_line(node).startswith(VERDICT))
RESOLVED_LABELS = {"false positive"}
FIXED_LABELS = {"fixed-on-master"}
BUG_LABEL = re.compile(r"bug|crash|regression|defect", re.I)
BUG_WORDS = re.compile(
    r"\b(bug|crash(es|ed)?|segfault|segmentation fault|panic|error|fail(s|ed|ure)?"
    r"|broken|does not work|doesn't work|not working|wrong|incorrect|leak)\b",
    re.I,
)
FEATURE_LABEL = re.compile(r"enhancement|feature", re.I)
FEATURE_TITLE = re.compile(r"^\s*\[?(feature|feat|feature request|rfe)\b", re.I)
FAILING = {"FAILURE", "ERROR"}
QUEUED_STALE = dt.timedelta(hours=6)
RELEASE_STALE = dt.timedelta(days=90)
SELF_MERGE_STARS = 240
# gh failures worth another try: network drops and GitHub's rate pushback.
TRANSIENT = re.compile(r"timeout|TLS handshake|connection reset|EOF|HTTP 50[234]"
                       r"|error connecting|dial tcp|connectex|connection refused"
                       r"|no such host|secondary rate limit|submitted too quickly"
                       r"|(?:primary |secondary )?rate limit"
                       r"|unexpected end of JSON input", re.I)
# A throttled call is worth waiting for, not reporting as an unreadable
# repository: gh prints the HTTP status and the reset time on stderr and exits
# non-zero, which used to drop the whole repository from the sweep silently.
RATE_LIMITED = re.compile(r"rate limit", re.I)
RESET_AT = re.compile(r"resets? (?:in |at )?(\d+)")
# The GraphQL budget is shared by the whole token: track it, and make one
# call wait for the reset instead of racing the others into it.
BUDGET = {"remaining": None, "reset": 0.0}
BUDGET_LOCK = threading.Lock()
_POINTS = re.compile(r'"remaining":\s*(\d+)')
_POINTS_AT = re.compile(r'"resetAt":\s*"([^"]+)"')
SUBMODULE_URL = re.compile(
    r"^\s*url\s*=\s*\S*github\.com[:/]+([^/\s]+)/([^/\s]+?)(?:\.git)?/?\s*$", re.M)
SITEMAP = "https://eunomia.dev/sitemap.xml"
USER_AGENT = "eunomia-community-patrol"

# Every category with its level, in the order the patrol works them.
CATEGORIES = [
    ("operator_comment_unanswered", "WARN"),
    ("default_branch_failing", "WARN"),
    ("pr_ci_failing", "WARN"),
    ("pr_conflicting", "WARN"),
    ("pr_behind_base", "WARN"),
    ("runs_action_required", "WARN"),
    ("runs_queued_stale", "WARN"),
    ("runners_offline", "WARN"),
    ("workflows_disabled_inactivity", "WARN"),
    ("secret_scanning_open", "WARN"),
    ("code_scanning_open", "WARN"),
    ("alerts_open", "WARN"),
    ("bug_unresolved", "WARN"),
    ("feature_unresolved", "WARN"),
    ("pr_needs_review", "WARN"),
    ("pr_verdict_missing", "WARN"),
    ("pr_priority_missing", "WARN"),
    ("pr_not_ready", "WARN"),
    ("pr_threads_awaiting_patrol", "WARN"),
    ("pr_merge_small_repo", "WARN"),
    ("pr_author_silent_14d", "WARN"),
    ("pr_awaiting_reply", "WARN"),
    ("issue_awaiting_reply", "WARN"),
    ("issue_verdict_missing", "WARN"),
    ("discussion_unanswered", "WARN"),
    ("site_broken", "WARN"),
    ("pr_ready_for_maintainer", "INFO"),
    ("pr_behind_base_waiting", "INFO"),
    ("bug_fixed_awaiting_close", "INFO"),
    ("release_pending", "INFO"),
    ("workflows_disabled_manually", "INFO"),
    ("alerts_stale_manifest", "INFO"),
    ("issue_unlabeled", "INFO"),
    ("pr_first_time_contributor", "INFO"),
]


def _budget():
    """Points left and when they come back; refreshed at most per reset."""
    with BUDGET_LOCK:
        if not BUDGET["reset"] or time.time() >= BUDGET["reset"] - 1:
            proc = subprocess.run(
                ["gh", "api", "graphql", "-f",
                 "query={rateLimit{remaining resetAt}}"],
                capture_output=True, text=True, encoding="utf-8")
            pts = _POINTS.search(proc.stdout or "")
            at = _POINTS_AT.search(proc.stdout or "")
            BUDGET["remaining"] = int(pts.group(1)) if pts else None
            BUDGET["reset"] = (dt.datetime.fromisoformat(
                at.group(1).replace("Z", "+00:00")).timestamp()
                if at and proc.returncode == 0 else 0.0)
        return BUDGET["remaining"], BUDGET["reset"]


def _wait_for_room():
    """One call at a time against a per-token budget: wait for the reset
    instead of racing the other calls into it."""
    remaining, reset = _budget()
    if remaining is None or remaining >= 60:
        return
    time.sleep(min(300.0, max(2.0, reset - time.time() + 2)))


def run_gh(args, allow_fail):
    graphql_call = args and args[0] == "api" and args[1] == "graphql"
    for attempt in range(6):
        if graphql_call:
            _wait_for_room()
        proc = subprocess.run(["gh"] + args, capture_output=True, text=True,
                              encoding="utf-8")
        if proc.returncode == 0:
            if graphql_call:
                with BUDGET_LOCK:
                    BUDGET["remaining"] = None  # re-read on the next call
                    BUDGET["reset"] = 0.0
            return proc.stdout
        if RATE_LIMITED.search(proc.stderr) and attempt < 5:
            match = RESET_AT.search(proc.stderr)
            with BUDGET_LOCK:
                BUDGET["remaining"] = 0
                BUDGET["reset"] = max(BUDGET["reset"], time.time() + 60)
            delay = min(120.0, max(3.0, float(match.group(1)) if match else 5.0))
            time.sleep(delay)
            continue
        if attempt < 5 and TRANSIENT.search(proc.stderr):
            time.sleep(2 ** min(attempt + 1, 5))
            continue
        if allow_fail:
            return None
        raise RuntimeError(f"gh {' '.join(args[:3])}: {proc.stderr.strip()[:300]}")


def gh(args, allow_fail=False):
    out = run_gh(args, allow_fail)
    if out is None:
        return None
    return json.loads(out) if out.strip() else None


def gh_lines(args, allow_fail=False):
    """For --paginate with --jq: one JSON value per line."""
    out = run_gh(args, allow_fail)
    if out is None:
        return None
    return [json.loads(line) for line in out.splitlines() if line.strip()]


_ORG_ALERTS = {}


def org_dependabot_alerts(org):
    """Open Dependabot alerts of the whole organization, fetched once."""
    if org not in _ORG_ALERTS:
        _ORG_ALERTS[org] = gh_lines(
            ["api", "--paginate", "--jq", ".[]",
             f"orgs/{org}/dependabot/alerts?state=open&per_page=100"],
            allow_fail=True)
    return _ORG_ALERTS[org]


def graphql(query, **variables):
    args = ["api", "graphql", "-f", f"query={query}"]
    for key, value in variables.items():
        if value is None:
            continue
        flag = "-F" if isinstance(value, (int, bool)) else "-f"
        args += [flag, f"{key}={value}"]
    data = gh(args)
    return data["data"]


REPOS = """
query($org: String!, $after: String) {
  organization(login: $org) {
    repositories(first: 100, after: $after, privacy: PUBLIC, isFork: false) {
      pageInfo { hasNextPage endCursor }
      nodes {
        name isArchived hasDiscussionsEnabled stargazerCount forkCount
        watchers { totalCount }
        gitmodules: object(expression: "HEAD:.gitmodules") { ... on Blob { text } }
        latestRelease { tagName publishedAt url }
        defaultBranchRef { name target { ... on Commit {
          oid committedDate statusCheckRollup { state } } } }
      }
    }
  }
}"""

PULLS = """
query($org: String!, $repo: String!, $after: String) {
  repository(owner: $org, name: $repo) {
    pullRequests(states: OPEN, first: 30, after: $after) {
      pageInfo { hasNextPage endCursor }
      nodes {
        number title url isDraft mergeable createdAt updatedAt
        author { __typename login } authorAssociation
        baseRefName headRefOid isCrossRepository maintainerCanModify
        headRepository { nameWithOwner }
        labels(first: 20) { nodes { name } }
        reviews(last: 40) { nodes { author { login } state body submittedAt commit { oid } } }
        reviewThreads(last: 30) { nodes { isResolved
          comments(last: 1) { nodes { author { login } body } } } }
        commits(last: 1) { nodes { commit {
          committedDate statusCheckRollup { state } } } }
        comments(last: 30) { nodes { author { __typename login } authorAssociation createdAt } }
        lastComment: comments(last: 1) { nodes {
          author { __typename login } authorAssociation body createdAt } }
      }
    }
  }
}"""

ISSUES = """
query($org: String!, $repo: String!, $after: String) {
  repository(owner: $org, name: $repo) {
    issues(states: OPEN, first: 50, after: $after) {
      pageInfo { hasNextPage endCursor }
      nodes {
        number title url createdAt updatedAt
        author { __typename login } authorAssociation
        labels(first: 20) { nodes { name } }
        closedByPullRequestsReferences(first: 5, includeClosedPrs: true) {
          nodes { number state updatedAt author { login }
                  labels(first: 20) { nodes { name } } }
        }
        lastComment: comments(last: 1) { nodes {
          author { __typename login } authorAssociation body createdAt } }
      }
    }
  }
}"""

DISCUSSIONS = """
query($org: String!, $repo: String!, $after: String) {
  repository(owner: $org, name: $repo) {
    discussions(first: 50, after: $after, states: OPEN) {
      pageInfo { hasNextPage endCursor }
      nodes {
        number title url createdAt isAnswered
        category { isAnswerable }
        author { login }
        comments(last: 20) { nodes { author { login } authorAssociation body } }
      }
    }
  }
}"""


CLOSED_COMMENTED = """
query($q: String!, $after: String) {
  search(query: $q, type: ISSUE, first: 50, after: $after) {
    pageInfo { hasNextPage endCursor }
    nodes {
      ... on Issue { number title url repository { name }
        lastComment: comments(last: 1) { nodes { author { login } body createdAt } } }
      ... on PullRequest { number title url repository { name }
        lastComment: comments(last: 1) { nodes { author { login } body createdAt } }
        lastReviews: reviews(last: 5) { nodes { author { login } body submittedAt } } }
    }
  }
}"""
OPERATOR_WINDOW = dt.timedelta(days=14)
# Before this moment the patrol's comments carried no mark, so an unmarked
# comment from the shared account could be either; only later ones count.
MARK_SINCE = dt.datetime(2026, 11, 13, 7, 20, tzinfo=dt.timezone.utc)


def operator_comments_on_closed(org, patrol, now, scope):
    """Closed issues and pull requests whose latest comment is the operator's
    (open ones already land in the awaiting-reply lists). The search covers the
    whole organization, so keep only repositories in `scope` (the public,
    non-archived, non-fork ones the sweep scans)."""
    since = (now - OPERATOR_WINDOW).date().isoformat()
    query = f"org:{org} commenter:{patrol} is:closed updated:>={since}"
    items, after = [], None
    while True:
        page = graphql(CLOSED_COMMENTED, q=query, after=after)["search"]
        for node in page["nodes"]:
            if node["repository"]["name"] not in scope:
                continue
            last = ((node.get("lastComment") or {}).get("nodes") or [None])[0]
            # A marked review submitted after the comment answers it too: the
            # patrol answers on a pull request through its review of the head.
            answered = last and any(
                by_patrol(r, patrol) and r.get("submittedAt")
                and parse_time(r["submittedAt"]) > parse_time(last["createdAt"])
                for r in ((node.get("lastReviews") or {}).get("nodes") or []))
            if (last and by_operator(last, patrol) and not answered
                    and parse_time(last["createdAt"]) >= MARK_SINCE):
                items.append({"repo": node["repository"]["name"], "number": node["number"],
                              "url": node["url"], "title": node["title"][:90],
                              "detail": "operator: " + " ".join(last["body"].split())[:120]})
        if not page["pageInfo"]["hasNextPage"]:
            return items
        after = page["pageInfo"]["endCursor"]


def paged(query, key, **variables):
    items, after = [], None
    while True:
        data = graphql(query, after=after, **variables)
        node = data["repository"][key]
        items += node["nodes"]
        if not node["pageInfo"]["hasNextPage"]:
            return items
        after = node["pageInfo"]["endCursor"]


def parse_time(value):
    return dt.datetime.fromisoformat(value.replace("Z", "+00:00"))


def login(node):
    return (node.get("author") or {}).get("login")


# The patrol's token may authenticate as any maintainer in the organization; its
# own pull requests, reviews and comments are then authored under that login.
PATROL_LOGINS = set()


def patrol_person(person, patrol):
    return person in ({patrol} | PATROL_LOGINS)


STALLED_VERDICTS = {"ai review: design problem", "ai review: not recommended"}


def fix_pr_counts(pr, patrol, now):
    """Whether a pull request linked from an issue still delivers it: merged,
    the patrol's own and open, or another author's open one that is active
    (touched within 14 days) and not judged a design problem or obsolete."""
    if pr["state"] == "MERGED":
        return True
    if pr["state"] != "OPEN":
        return False
    if patrol_person(login(pr), patrol):
        return True
    labels = {l["name"].lower() for l in pr["labels"]["nodes"]}
    return (not labels & STALLED_VERDICTS
            and now - parse_time(pr["updatedAt"]) <= dt.timedelta(days=14))


def by_patrol(node, patrol):
    """The patrol wrote it: the shared account and the patrol marker."""
    body = (node.get("body") or "").lower()
    return patrol_person(login(node), patrol) and any(mark in body for mark in PATROL_MARKS)


def by_operator(node, patrol):
    """The operator wrote it through the shared account, without the marker."""
    return login(node) == patrol and not by_patrol(node, patrol)


def is_bot(node):
    """A machine wrote it: nothing waits for the patrol in a deploy or report
    comment, and the Cloudflare/Vercel and report bots post on every run. A
    GitHub App's login carries no `[bot]` suffix (the scheduled org report
    posts as `github-actions`), so the GraphQL typename decides too."""
    author = node.get("author") or {}
    return (login(node) or "").endswith("[bot]") or author.get("__typename") == "Bot"


def needs_reply(author, last, patrol):
    """True when the latest comment waits for the patrol: the operator wrote
    it, or someone other than a maintainer did, or the item's own author did.
    The patrol never answers its own comment or a bot's."""
    if not last or not last.get("author") or by_patrol(last, patrol):
        return False
    if is_bot(last):
        return False
    if by_operator(last, patrol):
        return True
    return last["authorAssociation"] not in MAINTAINER or login(last) == author


def compare(org, repo, base, head, field):
    """ahead_by or behind_by of head against base; None when unreadable."""
    path = (f"repos/{org}/{repo}/compare/{urllib.parse.quote(base, safe='/')}"
            f"...{urllib.parse.quote(head, safe='/')}?per_page=1")
    data = gh(["api", path, "--jq", f"{{n: .{field}}}"], allow_fail=True)
    return None if data is None else data["n"]


def settle_mergeable(org, repo, number, attempts=6, pause=5):
    """MERGEABLE, CONFLICTING or UNKNOWN once GitHub has computed it."""
    for attempt in range(attempts):
        data = gh(["api", f"repos/{org}/{repo}/pulls/{number}",
                   "--jq", "{m: .mergeable}"], allow_fail=True)
        value = None if data is None else data["m"]
        if value is not None:
            return "MERGEABLE" if value else "CONFLICTING"
        if attempt + 1 < attempts:
            time.sleep(pause)
    return "UNKNOWN"


@functools.lru_cache(maxsize=None)
def up_to_date_required(org, repo, base):
    """Whether GitHub merges into base only a head that is up to date with it.

    Classic branch protection ("Require branches to be up to date before
    merging") or a ruleset's strict required status checks. Unreadable counts
    as not required.
    """
    branch = urllib.parse.quote(base, safe="")
    classic = gh(["api", f"repos/{org}/{repo}/branches/{branch}/protection/required_status_checks",
                  "--jq", "{n: .strict}"], allow_fail=True)
    if classic and classic["n"]:
        return True
    rules = gh(["api", f"repos/{org}/{repo}/rules/branches/{branch}", "--jq",
                '{n: ([.[] | select(.type == "required_status_checks")'
                ' | .parameters.strict_required_status_checks_policy] | any)}'],
               allow_fail=True)
    return bool(rules and rules["n"])


def merge_blocks(org, repos):
    """Why each repository's pull requests stay with a maintainer, or None
    for a small independent repository whose normal pull requests the patrol
    merges itself."""
    users = {}
    for r in repos:
        text = (r.get("gitmodules") or {}).get("text") or ""
        for owner, name in SUBMODULE_URL.findall(text):
            if owner.lower() == org.lower() and name.lower() != r["name"].lower():
                users.setdefault(name.lower(), []).append(r["name"])
    blocks = {}
    for r in repos:
        if r["stargazerCount"] >= SELF_MERGE_STARS:
            blocks[r["name"]] = f"{r['stargazerCount']} stars"
        elif r["name"].lower() in users:
            blocks[r["name"]] = "submodule of " + ", ".join(sorted(users[r["name"].lower()]))
        else:
            blocks[r["name"]] = None
    return blocks


MANIFESTS = re.compile(r"(^|/)(Cargo\.toml|Cargo\.lock|go\.mod|package\.json"
                       r"|pyproject\.toml|setup\.py|requirements[^/]*\.txt"
                       r"|\.gitmodules|CMakeLists\.txt)$")
DEPENDENTS_COUNT = re.compile(r"([\d,]+)\s*(Repositor(?:y|ies)|Packages?)\s*</a>")
DEPENDENTS = {}


def _repo_url(url, org, name):
    url = (url or "").lower().rstrip("/")
    url = re.sub(r"\.git$", "", url)
    return url.endswith(f"github.com/{org}/{name}".lower())


def dependents_block(org, name):
    """Why a repository under the star limit still is not independent, or
    None. Reads only for repositories with a pull request ready to merge, and
    once per run: bpf-oci (a crate ecli builds on) and rust-struct-bindgen
    (a git dependency of a wasm-bpf pull request) have no submodule user, so
    the star and submodule test alone listed them for a self-merge. A check
    that cannot be read counts as a dependent, so the merge stays with a
    maintainer rather than happen on a guess."""
    if name in DEPENDENTS:
        return DEPENDENTS[name]
    found, unread = [], []
    status, body = fetch(f"https://github.com/{org}/{name}/network/dependents")
    if status == 200:
        for count, kind in DEPENDENTS_COUNT.findall(body.decode("utf-8", "replace")):
            if int(count.replace(",", "")):
                found.append(f"dependents page: {count} {kind.lower()}")
    else:
        unread.append("dependents page")
    registries = [
        ("crates.io", f"https://crates.io/api/v1/crates?per_page=50&q={urllib.parse.quote(name)}",
         lambda d: [(c["name"], c.get("repository")) for c in d.get("crates", [])]),
        ("npm", f"https://registry.npmjs.org/{urllib.parse.quote(name)}",
         lambda d: [(d.get("name"), (d.get("repository") or {}).get("url")
                     if isinstance(d.get("repository"), dict) else d.get("repository"))]),
        ("PyPI", f"https://pypi.org/pypi/{urllib.parse.quote(name)}/json",
         lambda d: [((d.get("info") or {}).get("name"), u) for u in
                    ((d.get("info") or {}).get("project_urls") or {}).values()]
                   + [((d.get("info") or {}).get("name"), (d.get("info") or {}).get("home_page"))]),
    ]
    for registry, url, packages in registries:
        status, body = fetch(url)
        if status == 404:
            continue
        if status != 200:
            unread.append(registry)
            continue
        try:
            names = sorted({n for n, u in packages(json.loads(body)) if _repo_url(u, org, name)})
        except (ValueError, AttributeError, TypeError):
            unread.append(registry)
            continue
        if names:
            found.append(f"published on {registry} as {', '.join(names)}")
    users = set()
    hits = gh(["api", "-X", "GET", "search/code", "-f",
               f'q="{org}/{name}" org:{org}', "--jq",
               "[.items[] | {repo: .repository.name, path: .path}]"], allow_fail=True)
    if hits is None:
        unread.append("code search")
    for h in hits or []:
        if h["repo"].lower() != name.lower() and MANIFESTS.search(h["path"]):
            users.add(f"{h['repo']}/{h['path']}")
    prs = gh(["api", "-X", "GET", "search/issues", "-f",
              f"q={name} org:{org} is:pr is:open", "--jq",
              "[.items[] | {repo: (.repository_url | split(\"/\") | last), n: .number}]"],
             allow_fail=True)
    if prs is None:
        unread.append("pull request search")
    for pr in prs or []:
        if pr["repo"].lower() == name.lower():
            continue
        files = gh_lines(["api", "--paginate",
                          f"repos/{org}/{pr['repo']}/pulls/{pr['n']}/files",
                          "--jq", ".[] | {path: .filename, patch: (.patch // \"\")}"],
                         allow_fail=True) or []
        if any(MANIFESTS.search(f["path"]) and f"{org}/{name}".lower() in f["patch"].lower()
               for f in files):
            users.add(f"{pr['repo']}#{pr['n']}")
    if users:
        found.append("used by " + ", ".join(sorted(users)))
    if unread:
        found.append("dependents unreadable: " + ", ".join(unread))
    DEPENDENTS[name] = "; ".join(found) or None
    return DEPENDENTS[name]


PUBLISH_STEP = re.compile(
    r"softprops/action-gh-release|actions/create-release|ncipollo/release-action"
    r"|gh release (?:create|upload)|goreleaser|docker/build-push-action|docker push"
    r"|npm publish|cargo publish|twine upload|pypa/gh-action-pypi-publish")
PUBLISHES = {}


def _branch_matches(patterns, branch):
    if patterns is None:
        return True
    if isinstance(patterns, str):
        patterns = [patterns]
    return any(fnmatch.fnmatchcase(branch, str(p)) for p in patterns)


def publish_block(org, name, branch):
    """Why merging into branch would publish something, or None. A merge
    under the small-repository rule must not cut a release or push an image
    or package (SKILL.md, Never Perform These Actions): eunomia-template's
    docker.yml and publish.yml release on every push to main, so its pull
    requests were listed for a self-merge. Read once per repository and base,
    only for repositories with a pull request ready to merge; a workflow that
    cannot be read counts as publishing."""
    key = (name, branch)
    if key in PUBLISHES:
        return PUBLISHES[key]
    found = []
    paths = gh(["api", f"repos/{org}/{name}/contents/.github/workflows?ref={urllib.parse.quote(branch)}",
                "--jq", "[.[] | select(.type == \"file\") | .path]"], allow_fail=True)
    if paths is None:
        paths = []  # no workflow directory: nothing runs on push
    for path in paths:
        if not path.endswith((".yml", ".yaml")):
            continue
        text = gh(["api", f"repos/{org}/{name}/contents/{path}?ref={urllib.parse.quote(branch)}",
                   "--jq", "{c: .content}"], allow_fail=True)
        try:
            text = base64.b64decode(text["c"]).decode("utf-8", "replace")
            doc = yaml.safe_load(text) or {}
        except Exception:  # unreadable or not YAML: assume it may publish
            found.append(f"{path} unreadable")
            continue
        on = doc.get("on", doc.get(True)) if isinstance(doc, dict) else None
        if isinstance(on, str):
            on = {on: None}
        elif isinstance(on, list):
            on = {e: None for e in on}
        if not isinstance(on, dict) or "push" not in on:
            continue
        push = on["push"] or {}
        if not isinstance(push, dict):
            push = {}
        if "tags" in push and "branches" not in push:
            continue  # tag pushes only
        if not _branch_matches(push.get("branches"), branch):
            continue
        if any(fnmatch.fnmatchcase(branch, str(p)) for p in push.get("branches-ignore") or []):
            continue
        step = PUBLISH_STEP.search(text)
        if step:
            found.append(f"{path} runs {step.group(0)} on push to {branch}")
    PUBLISHES[key] = ("merge publishes: " + "; ".join(found)) if found else None
    return PUBLISHES[key]


RUN_FAILED = {"failure", "timed_out", "startup_failure"}


def runs_on_branch_push(text):
    """False only when a workflow's `on:` block clearly has no trigger for a
    push to a branch: no `push` key, or a `push` limited to tags. A workflow
    that once ran on push and now runs only on tags or by hand keeps its old
    red push run forever (nccl-eBPF `publish.yml`, 2026-12-04). Anything this
    reading cannot settle counts as a branch trigger."""
    lines = text.splitlines()
    start = next((i for i, l in enumerate(lines)
                  if re.match(r"""^['"]?on['"]?\s*:""", l)), None)
    if start is None:
        return True
    inline = lines[start].split(":", 1)[1].split("#", 1)[0].strip()
    if inline:
        return True
    block = []
    for line in lines[start + 1:]:
        if line.strip() and not line[0].isspace() and not line.lstrip().startswith("#"):
            break
        block.append(line)
    keys = [(len(l) - len(l.lstrip()), l.strip()) for l in block
            if l.strip() and not l.strip().startswith("#")]
    if not keys:
        return True
    top = min(k[0] for k in keys)
    push = None
    for i, (ind, body) in enumerate(keys):
        if ind == top and re.match(r"push\s*:", body):
            push = i
    if push is None:
        return any(ind == top and re.match(r"-\s*['\"]?push\b", body) for ind, body in keys)
    if keys[push][1].split(":", 1)[1].split("#", 1)[0].strip():
        return True
    sub = []
    for ind, body in keys[push + 1:]:
        if ind <= top:
            break
        sub.append((ind, body))
    if not sub:
        return True
    subtop = min(k[0] for k in sub)
    names = {b.split(":", 1)[0].strip() for ind, b in sub if ind == subtop}
    tags_only = names & {"tags", "tags-ignore"} and not names & {"branches", "branches-ignore"}
    return not tags_only


def stale_branch_failures(org, name, ref, target):
    """A path-filtered workflow runs only on the commits that touch its
    paths, so the head's check rollup can be empty or green while the
    workflow's latest push run on the default branch is still red (ebpfos
    `Host tests`, 2026-12-04). The latest push, manual or scheduled run of
    each active workflow decides, so a manual run that passed after the red
    push run clears it (eunomia-template `Build and publish`), and a workflow
    whose current definition no longer runs on a branch push is skipped."""
    branch, head = ref["name"], target.get("oid") or ""
    runs = gh(["api", f"repos/{org}/{name}/actions/runs?branch="
               f"{urllib.parse.quote(branch, safe='')}&per_page=100",
               "--jq", "[.workflow_runs[] | select(.event == \"push\" or .event =="
               " \"workflow_dispatch\" or .event == \"schedule\") | {w: .workflow_id,"
               " n: .name, s: .status, c: .conclusion, sha: .head_sha, url: .html_url}]"],
              allow_fail=True) or []
    latest = {}
    for run in runs:  # newest first
        if run["s"] == "completed":
            latest.setdefault(run["w"], run)
    red = [r for r in latest.values() if r["c"] in RUN_FAILED and r["sha"] != head]
    if not red:
        return []
    active = gh(["api", f"repos/{org}/{name}/actions/workflows?per_page=100", "--jq",
                 "[.workflows[] | select(.state == \"active\") | {id, path}]"],
                allow_fail=True)
    paths = None if active is None else {w["id"]: w["path"] for w in active}
    items = []
    for r in red:
        if paths is not None:
            if r["w"] not in paths:
                continue
            content = gh(["api", f"repos/{org}/{name}/contents/"
                          f"{urllib.parse.quote(paths[r['w']], safe='/')}?ref={head}",
                          "--jq", "{t: (.content | @base64d)}"], allow_fail=True)
            if content and not runs_on_branch_push(content["t"]):
                continue
        sha = r["sha"][:8]
        items.append({"repo": name, "branch": branch, "sha": sha, "state": "FAILURE",
                      "title": f"{branch} {sha} {r['n']}",
                      "detail": f"latest run of {r['n']} ({r['c']}) is on {sha}; "
                                f"head {head[:8]} has no run of it",
                      "url": r["url"]})
    return items


def scan_repo(org, repo, patrol, now, merge_block, growth):
    """Everything about one repository except the per-PR base comparisons,
    which come back as `pending` for the second, parallel phase."""
    name = repo["name"]
    out = {key: [] for key, _ in CATEGORIES}
    unavailable, pending, traffic = set(), [], None
    ref = repo.get("defaultBranchRef") or {}
    target = ref.get("target") or {}
    rollup = (target.get("statusCheckRollup") or {}).get("state")
    if rollup in FAILING:
        sha = (target.get("oid") or "")[:8]
        out["default_branch_failing"].append(
            {"repo": name, "branch": ref.get("name"), "sha": sha, "state": rollup,
             "title": f"{ref.get('name')} {sha}", "detail": rollup,
             "url": f"https://github.com/{org}/{name}/commits/{ref.get('name')}"})
    elif ref.get("name"):
        out["default_branch_failing"] += stale_branch_failures(org, name, ref, target)

    for pr in paged(PULLS, "pullRequests", org=org, repo=name):
        author = login(pr)
        item = {"repo": name, "number": pr["number"], "url": pr["url"],
                "title": pr["title"][:90], "author": author, "draft": pr["isDraft"],
                "head": pr["headRefOid"][:8]}
        patrol_reviews = [r for r in pr["reviews"]["nodes"] if by_patrol(r, patrol)]
        head_reviews = [r for r in patrol_reviews
                        if (r.get("commit") or {}).get("oid") == pr["headRefOid"]]
        labels = {l["name"] for l in (pr.get("labels") or {}).get("nodes", [])}
        marked = sorted(PRIORITY_LABELS[l] for l in labels & PRIORITY_LABELS.keys())
        item["priority"] = marked[0] if len(marked) == 1 else "missing"
        if len(marked) != 1:
            out["pr_priority_missing"].append(dict(
                item, detail=f"priority labels: {', '.join(marked) or 'none'}"))
        last = (pr["lastComment"]["nodes"] or [None])[0]
        # The verdict that stands: the latest patrol review or comment that
        # opens with one.
        said = [r for r in patrol_reviews if first_line(r).startswith(VERDICT)]
        if last is not None and by_patrol(last, patrol) and first_line(last).startswith(VERDICT):
            said.append(last)
        said.sort(key=lambda n: n.get("submittedAt") or n.get("createdAt") or "")
        standing = said[-1] if said else None
        # A pull request the patrol found not ready to be merged is the next
        # run's fix (SKILL.md, Review verdicts).
        if (labels & NOT_READY_LABELS
                or (standing is not None and not is_ready(standing))):
            body = ((standing or {}).get("body") or "").strip().splitlines()
            todo = " ".join(" ".join(body[1:]).split())[:160]
            first = first_line(standing) or ", ".join(sorted(labels & NOT_READY_LABELS))
            out["pr_not_ready"].append(
                dict(item, detail=first + ("; " + todo if todo else "")))
        # The verdict can also be turned from "once CI is green" to "ready"
        # by a later patrol comment on the same head: a review's commit is
        # fixed once submitted, so only the newest head review speaks for
        # the head, and a comment counts when it is later than that review.
        latest_head_review = max(
            (r.get("submittedAt") or "" for r in head_reviews), default="")
        standing_ready = bool(
            standing is not None and is_ready(standing) and (
                (standing.get("commit") or {}).get("oid") == pr["headRefOid"]
                or (last is standing
                    and (last.get("createdAt") or "") >= latest_head_review)))
        approved = (bool(head_reviews)
                    and (is_ready(head_reviews[-1]) or standing_ready)
                    and READY_LABEL in labels and not labels & NOT_READY_LABELS)
        # reviews(last: 40) is a window: on a busy pull request the head
        # review can fall out of it. Read every review of the head through
        # REST before calling it unreviewed. A verdict label alone does not
        # answer it: the label stays when someone else pushes a new head.
        if not head_reviews and len(pr["reviews"]["nodes"]) >= 40:
            rest = gh_lines(["api", "--paginate",
                             f"repos/{org}/{name}/pulls/{pr['number']}/reviews?per_page=100",
                             "--jq", ".[] | {author: {login: .user.login}, body, state,"
                                     " submittedAt: .submitted_at, commit: {oid: .commit_id}}"],
                            allow_fail=True) or []
            head_reviews = [r for r in rest if by_patrol(r, patrol)
                            and r["commit"]["oid"] == pr["headRefOid"]]
        if not head_reviews:
            out["pr_needs_review"].append(item)
        else:
            # The head review opens with its verdict, the pull request carries
            # exactly one verdict label, and every later patrol comment opens
            # with the verdict too (SKILL.md, Review verdicts).
            stated = any(first_line(r).startswith(VERDICT) for r in head_reviews)
            marked = len(labels & VERDICT_LABELS)
            comment_ok = not verdict_missing(last, patrol)
            if not stated or marked != 1 or not comment_ok:
                out["pr_verdict_missing"].append(dict(
                    item, detail=f"review verdict {'present' if stated else 'missing'}, "
                                 f"{marked} verdict labels"
                                 + ("" if comment_ok else ", last comment without verdict")))
        if pr["mergeable"] == "CONFLICTING":
            out["pr_conflicting"].append(item)
        if pr.get("authorAssociation") in FIRST_TIMER:
            out["pr_first_time_contributor"].append(item)
        commit = (pr["commits"]["nodes"] or [{}])[0].get("commit") or {}
        state = (commit.get("statusCheckRollup") or {}).get("state")
        if state in FAILING:
            out["pr_ci_failing"].append(item)
        author_times = [parse_time(c["createdAt"]) for c in pr["comments"]["nodes"]
                        if login(c) == author]
        author_times.append(parse_time(pr["createdAt"]))
        if commit.get("committedDate"):
            author_times.append(parse_time(commit["committedDate"]))
        # A bot author (Dependabot, Renovate) never answers, so "silent for two
        # weeks" and a replacement pull request mean nothing for it; its
        # pull request is rebased by asking the bot (SKILL.md).
        if (not patrol_person(author, patrol) and not is_bot(pr)
                and now - max(author_times) > dt.timedelta(days=14)):
            out["pr_author_silent_14d"].append(
                dict(item, silent_days=(now - max(author_times)).days))
        # The patrol's last word includes reviews: a PR whose last activity
        # is a patrol review submitted after the last comment needs no reply.
        patrol_last = [r for r in patrol_reviews
                       if (r.get("submittedAt") or "")
                       >= ((last or {}).get("createdAt") or "")]
        if not patrol_last and needs_reply(author, last, patrol):
            out["pr_awaiting_reply"].append(item)
        open_threads = [t for t in pr["reviewThreads"]["nodes"] if not t["isResolved"]]
        # On the shared account's pull requests every thread is the patrol's
        # to close; elsewhere the threads the operator answered last.
        lasts = [(t["comments"]["nodes"] or [{}])[-1] for t in open_threads]
        waiting = [c for c in lasts
                   if (patrol_person(author, patrol) and not by_patrol(c, patrol))
                   or by_operator(c, patrol)]
        if waiting:
            out["pr_threads_awaiting_patrol"].append(
                dict(item, detail=f"{len(waiting)} unresolved threads"))
        pending.append({
            "item": item, "base": pr["baseRefName"], "headsha": pr["headRefOid"],
            "mergeable": pr["mergeable"],
            # ready apart from mergeability, for a head GitHub has not settled
            "ready_if_mergeable": (not pr["isDraft"] and state == "SUCCESS"
                                   and approved and not open_threads),
            "conflicting": pr["mergeable"] == "CONFLICTING",
            "writable": not pr["isCrossRepository"] or pr["maintainerCanModify"],
            "merge_block": merge_block,
            "approved": approved and not pr["isDraft"],
            "ready": (not pr["isDraft"] and pr["mergeable"] == "MERGEABLE"
                      and state == "SUCCESS" and approved and not open_threads)})

    for issue in paged(ISSUES, "issues", org=org, repo=name):
        labels = {l["name"].lower() for l in issue["labels"]["nodes"]}
        author = login(issue)
        item = {"repo": name, "number": issue["number"], "url": issue["url"],
                "title": issue["title"][:90], "author": author,
                "labels": sorted(labels)}
        bug_like = any(BUG_LABEL.search(l) for l in labels) or BUG_WORDS.search(issue["title"])
        # A closed pull request, or another author's stalled or rejected one,
        # does not settle a reported bug or feature (SKILL.md).
        refs = issue["closedByPullRequestsReferences"]["nodes"]
        linked = [p for p in refs if fix_pr_counts(p, patrol, now)]
        if refs and not linked:
            item["detail"] = "linked only: " + ", ".join(
                f"#{p['number']} {p['state'].lower()} by {login(p)}" for p in refs)
        if bug_like and not linked and not (labels & RESOLVED_LABELS):
            key = "bug_fixed_awaiting_close" if labels & FIXED_LABELS else "bug_unresolved"
            out[key].append(item)
        # A requested feature also ends with a pull request linked from its
        # issue (operator, 2026-12-14); a bug-like issue is counted above.
        # A feature already delivered on the default branch waits for its
        # close, like a fixed bug.
        elif (not bug_like and not linked
              and (any(FEATURE_LABEL.search(l) for l in labels)
                   or FEATURE_TITLE.search(issue["title"]))):
            key = "bug_fixed_awaiting_close" if labels & FIXED_LABELS else "feature_unresolved"
            out[key].append(item)
        if not labels:
            out["issue_unlabeled"].append(item)
        last = (issue["lastComment"]["nodes"] or [None])[0]
        # An issue a bot opened and nobody answered waits for nobody: the
        # scheduled weekly org report would otherwise be its own WARN item
        # forever. A human's later comment still reaches needs_reply.
        if last:
            waiting = needs_reply(author, last, patrol)
        else:
            waiting = issue["authorAssociation"] not in MAINTAINER and not is_bot(issue)
        if waiting:
            out["issue_awaiting_reply"].append(item)
        if verdict_missing(last, patrol):
            out["issue_verdict_missing"].append(item)

    if repo.get("hasDiscussionsEnabled"):
        for d in paged(DISCUSSIONS, "discussions", org=org, repo=name):
            comments = d["comments"]["nodes"]
            answered = d["isAnswered"] if d["category"]["isAnswerable"] else False
            maintainer_spoke = any(c["authorAssociation"] in MAINTAINER
                                   or patrol_person(login(c), patrol) for c in comments)
            operator_last = bool(comments) and by_operator(comments[-1], patrol)
            if operator_last or (not answered and not maintainer_spoke):
                out["discussion_unanswered"].append(
                    {"repo": name, "number": d["number"], "url": d["url"],
                     "title": d["title"][:90]})

    runs = gh(["api", f"repos/{org}/{name}/actions/runs?status=action_required&per_page=50"],
              allow_fail=True)
    if runs is None:
        unavailable.add("action_required_runs")
    for run in (runs or {}).get("workflow_runs", []):
        prs = [p["number"] for p in run.get("pull_requests", [])]
        out["runs_action_required"].append(
            {"repo": name, "run": run["id"], "workflow": run["name"],
             "head": run["head_sha"][:8], "pull_requests": prs, "url": run["html_url"],
             "title": run["name"], "detail": f"head {run['head_sha'][:8]} PRs {prs}"})

    queued = gh_lines(["api", "--paginate",
                       f"repos/{org}/{name}/actions/runs?status=queued&per_page=100",
                       "--jq", ".workflow_runs[] | {name, created_at, run_started_at, html_url}"],
                      allow_fail=True)
    if queued is None:
        unavailable.add("queued_runs")
    stale = {}
    for run in queued or []:
        # A re-run attempt keeps the first attempt's created_at; its queue age
        # starts at run_started_at.
        age = now - parse_time(run.get("run_started_at") or run["created_at"])
        if age > QUEUED_STALE:
            stale.setdefault(run["name"], []).append((age, run["html_url"]))
    for workflow, ages in sorted(stale.items()):
        oldest = max(ages)
        out["runs_queued_stale"].append(
            {"repo": name, "title": workflow, "url": oldest[1],
             "detail": f"{len(ages)} runs queued over 6 h, oldest "
                       f"{int(oldest[0].total_seconds() // 3600)} h"})

    workflows = gh(["api", f"repos/{org}/{name}/actions/workflows?per_page=100"],
                   allow_fail=True)
    if workflows is None:
        unavailable.add("workflows")
    for w in (workflows or {}).get("workflows", []):
        key = {"disabled_inactivity": "workflows_disabled_inactivity",
               "disabled_manually": "workflows_disabled_manually"}.get(w["state"])
        if key:
            out[key].append({"repo": name, "title": w["name"], "detail": w["path"],
                             "url": w["html_url"]})

    runners = gh(["api", f"repos/{org}/{name}/actions/runners?per_page=100"],
                 allow_fail=True)
    if runners is None:
        unavailable.add("repository_runners")
    for r in (runners or {}).get("runners", []):
        if r["status"] != "online":
            out["runners_offline"].append(
                {"repo": name, "title": r["name"],
                 "detail": "offline, labels " + ",".join(l["name"] for l in r["labels"]),
                 "url": f"https://github.com/{org}/{name}/settings/actions/runners"})

    secrets = gh(["api", f"repos/{org}/{name}/secret-scanning/alerts?state=open&per_page=100"],
                 allow_fail=True)
    if secrets is None:
        unavailable.add("secret_scanning")
    for s in secrets or []:
        out["secret_scanning_open"].append(
            {"repo": name, "number": s["number"], "url": s["html_url"],
             "title": s.get("secret_type_display_name") or s.get("secret_type", "")})

    code = gh(["api", f"repos/{org}/{name}/code-scanning/alerts?state=open&per_page=100"],
              allow_fail=True)
    if code is None:
        unavailable.add("code_scanning")
    for a in code or []:
        rule = a.get("rule") or {}
        location = ((a.get("most_recent_instance") or {}).get("location") or {}).get("path", "")
        out["code_scanning_open"].append(
            {"repo": name, "number": a["number"], "url": a["html_url"],
             "title": (rule.get("description") or rule.get("id") or "")[:90],
             "detail": f"{rule.get('security_severity_level') or rule.get('severity')} {location}"})

    alerts = gh_lines(["api", "--paginate", "--jq", ".[]",
                       f"repos/{org}/{name}/dependabot/alerts?state=open&per_page=100"],
                      allow_fail=True)
    if alerts is None:
        # A repository with Dependabot alerts disabled answers 403 here, yet
        # the alerts it raised before stay open and the organization endpoint
        # still lists them (ActPlane: 78 on 2026-12-16).
        alerts = [a for a in org_dependabot_alerts(org) or []
                  if (a.get("repository") or {}).get("name") == name] or None
    if alerts is None:
        unavailable.add("dependency_alerts")
    # An alert outlives a deleted manifest; it is no live vulnerability then.
    manifest_live = {}
    head_oid = target.get("oid")
    for a in alerts or []:
        path = a["dependency"]["manifest_path"]
        if path not in manifest_live:
            manifest_live[path] = not head_oid or run_gh(
                ["api", f"repos/{org}/{name}/contents/{path}?ref={head_oid}",
                 "--jq", ".path"], True) is not None
        out["alerts_open" if manifest_live[path] else "alerts_stale_manifest"].append(
            {"repo": name, "number": a["number"], "url": a["html_url"],
             "severity": a["security_advisory"]["severity"],
             "package": a["dependency"]["package"]["name"],
             "manifest": a["dependency"]["manifest_path"],
             "title": a["dependency"]["package"]["name"],
             "detail": f"{a['security_advisory']['severity']} {a['dependency']['manifest_path']}"})

    release = repo.get("latestRelease")
    if release and release.get("publishedAt") and ref.get("name"):
        age = now - parse_time(release["publishedAt"])
        if age > RELEASE_STALE:
            ahead = compare(org, name, release["tagName"], ref["name"], "ahead_by")
            if ahead is None:
                unavailable.add("release_compare")
            elif ahead > 0:
                out["release_pending"].append(
                    {"repo": name, "title": release["tagName"], "url": release["url"],
                     "detail": f"{age.days} days old, {ahead} commits since"})

    if growth:
        views = gh(["api", f"repos/{org}/{name}/traffic/views"], allow_fail=True)
        if views is None:
            unavailable.add("traffic")
        else:
            traffic = {"views_14d": views["count"], "uniques_14d": views["uniques"]}
    return name, out, unavailable, pending, traffic


def fetch(url, method="GET", attempts=4):
    """(status, body) after redirects; retries rate limits and server errors."""
    status = None
    for attempt in range(attempts):
        req = urllib.request.Request(url, method=method,
                                     headers={"User-Agent": USER_AGENT})
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                return resp.status, resp.read() if method == "GET" else b""
        except urllib.error.HTTPError as exc:
            status = exc.code
            if status == 405 and method == "HEAD":
                return fetch(url, "GET", attempts)
            if status not in (429, 500, 502, 503, 504):
                return status, b""
        except (urllib.error.URLError, OSError) as exc:
            status = type(exc).__name__
        time.sleep(2 ** attempt)
    return status, b""


def sitemap_urls(sitemap):
    status, body = fetch(sitemap)
    if status != 200:
        raise RuntimeError(f"{sitemap}: {status}")
    root = ET.fromstring(body)
    locs = [e.text.strip() for e in root.iter() if e.tag.endswith("loc") and e.text]
    if root.tag.endswith("sitemapindex"):
        return [u for child in locs for u in sitemap_urls(child)]
    return locs


def check_site(sitemap):
    """(broken page items, number of pages checked)."""
    host = urllib.parse.urlsplit(sitemap).netloc
    try:
        urls = sitemap_urls(sitemap)
    except Exception as exc:  # the sitemap itself is the broken page
        return [{"repo": host, "title": "sitemap", "detail": str(exc)[:200],
                 "url": sitemap}], 0
    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
        statuses = list(pool.map(lambda u: fetch(u, "HEAD")[0], urls))
    broken = [(u, s) for u, s in zip(urls, statuses)
              if not (isinstance(s, int) and 200 <= s < 400)]
    if len(broken) > len(urls) // 2:
        codes = ", ".join(sorted({str(s) for _, s in broken}))
        return [{"repo": host, "title": "site check", "url": sitemap,
                 "detail": f"{len(broken)} of {len(urls)} pages failed ({codes}); "
                           "the checker itself may be blocked"}], len(urls)
    return [{"repo": host, "title": urllib.parse.urlsplit(u).path, "detail": str(s),
             "url": u} for u, s in broken], len(urls)


def growth_report(repos, traffic, previous):
    """Stars, forks, watchers and 14-day views per repository, with the
    change since an earlier worklist when one is given."""
    before = (previous or {}).get("growth", {}).get("repositories", {})
    rows = {}
    for r in repos:
        row = {"stars": r["stargazerCount"], "forks": r["forkCount"],
               "watchers": r["watchers"]["totalCount"], **(traffic.get(r["name"]) or {})}
        old = before.get(r["name"])
        if old:
            row["stars_delta"] = row["stars"] - old.get("stars", row["stars"])
            row["forks_delta"] = row["forks"] - old.get("forks", row["forks"])
        rows[r["name"]] = row
    totals = {k: sum(row.get(k, 0) for row in rows.values())
              for k in ("stars", "forks", "views_14d", "uniques_14d")}
    if before:
        totals["stars_delta"] = sum(row.get("stars_delta", 0) for row in rows.values())
        totals["forks_delta"] = sum(row.get("forks_delta", 0) for row in rows.values())
    return {"since": (previous or {}).get("generated"), "totals": totals,
            "repositories": rows}


def describe(item):
    ref = item["repo"] + (f"#{item['number']}" if "number" in item else "")
    prio = f"[priority {item['priority']}]" if "priority" in item else ""
    parts = [ref, prio, item.get("title", ""), item.get("detail", ""), item["url"]]
    return " ".join(p for p in parts if p)


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--org", default="eunomia-bpf")
    ap.add_argument("--patrol", default="yunwei37")
    ap.add_argument("--site", default=SITEMAP, help="sitemap whose pages are checked")
    ap.add_argument("--no-site", action="store_true", help="skip the site check")
    ap.add_argument("--growth", action="store_true",
                    help="also read 14-day traffic of every repository")
    ap.add_argument("--previous", help="an earlier --json output, for growth changes")
    ap.add_argument("--json", help="write the full worklist here")
    ap.add_argument("--markdown", action="store_true", help="print every item")
    args = ap.parse_args()
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    global PATROL_LOGINS
    me = gh(["api", "user"], allow_fail=True) or {}
    if me.get("login"):
        PATROL_LOGINS = {me["login"]}
    now = dt.datetime.now(dt.timezone.utc)
    started = time.monotonic()
    previous = None
    if args.previous and os.path.exists(args.previous):
        with open(args.previous, encoding="utf-8") as fh:
            previous = json.load(fh)

    repos, after = [], None
    while True:
        page = graphql(REPOS, org=args.org, after=after)["organization"]["repositories"]
        repos += [r for r in page["nodes"] if not r["isArchived"]]
        if not page["pageInfo"]["hasNextPage"]:
            break
        after = page["pageInfo"]["endCursor"]
    blocks = merge_blocks(args.org, repos)

    site_pool = concurrent.futures.ThreadPoolExecutor(max_workers=1)
    site_future = None if args.no_site else site_pool.submit(check_site, args.site)

    results, errors, unavailable, pending, traffic = {}, {}, {}, [], {}
    # One repository at a time: the GraphQL budget is per token, so parallel
    # scanners only race each other into it and the last ones fall out of the
    # sweep looking clean.
    for r in repos:
        try:
            name, out, missing, prs, views = scan_repo(
                args.org, r, args.patrol, now, blocks[r["name"]], args.growth)
        except Exception as exc:  # report, never hide, a repository that failed
            errors[r["name"]] = str(exc)
            log(f"[{len(results) + 1}/{len(repos)}] {r['name']}: ERROR {exc}"[:200])
            # Keep it in the counts: a repository dropped from the sweep
            # otherwise looks clean.
            results[r["name"]] = {key: [] for key, _ in CATEGORIES}
            continue
        results[name] = out
        traffic[name] = views
        for check in missing:
            unavailable.setdefault(check, []).append(name)
        pending += [dict(p, repo=name) for p in prs]
        log(f"[{len(results)}/{len(repos)}] {name}: {len(prs)} PRs")

    # GitHub computes mergeability lazily and answers UNKNOWN for every open
    # pull request of a base that just moved (several merges to bpftime's
    # master during the 2026-12-16 23:23Z scan left ~40 pull requests UNKNOWN:
    # none counted as conflicting or ready). Asking starts the computation, so
    # ask again until it settles; one that never does is reported, not dropped.
    unsettled = [p for p in pending if p["mergeable"] == "UNKNOWN"]
    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
        settled = list(pool.map(
            lambda p: settle_mergeable(args.org, p["repo"], p["item"]["number"]),
            unsettled))
    for p, value in zip(unsettled, settled):
        if value == "UNKNOWN":
            unavailable.setdefault("mergeability", []).append(
                f"{p['repo']}#{p['item']['number']}")
            continue
        p["mergeable"] = value
        p["conflicting"] = value == "CONFLICTING"
        p["ready"] = value == "MERGEABLE" and p["ready_if_mergeable"]
        if p["conflicting"]:
            results[p["repo"]]["pr_conflicting"].append(p["item"])

    # Second phase: how far every open pull request is behind its base.
    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
        behind = list(pool.map(
            lambda p: compare(args.org, p["repo"], p["base"], p["headsha"], "behind_by"),
            pending))
    for p, count in zip(pending, behind):
        out = results[p["repo"]]
        if count is None:
            if p["repo"] not in unavailable.setdefault("pull_request_compare", []):
                unavailable["pull_request_compare"].append(p["repo"])
            continue
        if count > 0 and not p["conflicting"]:
            # A pull request that is merely behind is rebased only when it is
            # ready to merge and GitHub will not merge it as it is: each
            # rebase reruns its whole CI (SKILL.md).
            key = ("pr_behind_base" if p["approved"]
                   and up_to_date_required(args.org, p["repo"], p["base"])
                   else "pr_behind_base_waiting")
            out[key].append(dict(
                p["item"], behind_by=count, writable=p["writable"],
                detail=f"{count} commits behind {p['base']}"
                       + ("" if p["writable"] else ", branch not writable")))
            # GitHub merges a ready head that is only behind a base without
            # the up-to-date requirement, so a maintainer can merge it as is.
            # The patrol's own merges still need a head that is not behind.
            if (key == "pr_behind_base_waiting" and p["ready"]
                    and p["merge_block"] is not None):
                out["pr_ready_for_maintainer"].append(dict(
                    p["item"], detail=f"{p['merge_block']}; {count} commits "
                                      f"behind {p['base']}, no rebase needed"))
        if count == 0 and p["ready"]:
            if p["merge_block"] is None:
                p["merge_block"] = blocks[p["repo"]] = dependents_block(args.org, p["repo"])
            if p["merge_block"] is None:
                p["merge_block"] = publish_block(args.org, p["repo"], p["base"])
            if p["merge_block"] is None:
                out["pr_merge_small_repo"].append(p["item"])
            else:
                out["pr_ready_for_maintainer"].append(
                    dict(p["item"], detail=p["merge_block"]))

    totals = {key: [] for key, _ in CATEGORIES}
    for out in results.values():
        for key, value in out.items():
            totals[key].extend(value)
    try:
        totals["operator_comment_unanswered"] = operator_comments_on_closed(
            args.org, args.patrol, now, {r["name"] for r in repos})
    except Exception as exc:  # report, never hide, a failed search
        errors["operator_comment_search"] = str(exc)
    org_runners = gh(["api", f"orgs/{args.org}/actions/runners?per_page=100"],
                     allow_fail=True)
    if org_runners is None:
        unavailable["organization_runners"] = [args.org]
    for r in (org_runners or {}).get("runners", []):
        if r["status"] != "online":
            totals["runners_offline"].append(
                {"repo": args.org, "title": r["name"],
                 "detail": "organization runner offline, labels "
                           + ",".join(l["name"] for l in r["labels"]),
                 "url": f"https://github.com/organizations/{args.org}/settings/actions/runners"})
    pages = 0
    if site_future:
        totals["site_broken"], pages = site_future.result()
    site_pool.shutdown()

    levels = dict(CATEGORIES)
    growth = growth_report(repos, traffic, previous)
    worklist = {"generated": now.isoformat(timespec="seconds"), "org": args.org,
                "repositories": len(repos), "site_pages": pages,
                "scan_errors": errors, "levels": levels,
                "self_merge_repositories": sorted(n for n, b in blocks.items() if b is None),
                "unavailable": {k: sorted(v) for k, v in sorted(unavailable.items())},
                "growth": growth,
                # Pull requests by priority first: high, medium, low, missing.
                **{k: sorted(v, key=lambda i: (
                    (PRIORITIES + ("missing",)).index(i.get("priority", "high")),
                    i["repo"], i.get("number", 0), i.get("title", "")))
                   for k, v in totals.items()}}
    if args.json:
        with open(args.json, "w", encoding="utf-8", newline="\n") as fh:
            json.dump(worklist, fh, indent=1, ensure_ascii=False)

    print(f"# Patrol worklist {worklist['generated']} ({len(repos)} repositories, "
          f"{pages} site pages, {time.monotonic() - started:.0f} s)")
    for key, level in CATEGORIES:
        print(f"{level} {key}: {len(worklist[key])}")
    warn = sum(len(worklist[k]) for k, level in CATEGORIES if level == "WARN")
    info = sum(len(worklist[k]) for k, level in CATEGORIES if level == "INFO")
    print(f"warn_total: {warn} info_total: {info}")
    print(f"INFO self_merge_repositories: {len(worklist['self_merge_repositories'])} "
          f"(under {SELF_MERGE_STARS} stars, no submodule of another repository, "
          f"no dependents where a pull request was ready)")
    t = growth["totals"]
    since = f" since {growth['since']}" if growth["since"] else ""
    change = (f" ({t['stars_delta']:+d} stars, {t['forks_delta']:+d} forks{since})"
              if "stars_delta" in t else "")
    views = f", 14-day views {t['views_14d']} by {t['uniques_14d']}" if args.growth else ""
    print(f"INFO growth: {t['stars']} stars, {t['forks']} forks{views}{change}")
    for check, names in worklist["unavailable"].items():
        print(f"INFO unavailable {check}: {len(names)} repositories")
    if errors:
        print(f"scan_errors: {len(errors)} {sorted(errors)}")
    unscanned = sum(1 for n in errors if n in blocks)
    if unscanned:
        print(f"WARNING: {unscanned} of {len(repos)} repositories were not scanned; "
              f"every count above is a lower bound")
    if args.markdown:
        for key, level in CATEGORIES:
            if worklist[key]:
                print(f"\n## {level} {key}")
                for item in worklist[key]:
                    print(f"- {level} {describe(item)}")
        rows = sorted(growth["repositories"].items(),
                      key=lambda kv: (-kv[1].get("stars_delta", 0),
                                      -kv[1].get("views_14d", 0), -kv[1]["stars"]))
        print("\n## INFO growth (top 20)")
        for name, row in rows[:20]:
            print(f"- INFO {name} stars {row['stars']}"
                  + (f" ({row['stars_delta']:+d})" if "stars_delta" in row else "")
                  + f" forks {row['forks']}"
                  + (f" views_14d {row['views_14d']}" if "views_14d" in row else ""))
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
