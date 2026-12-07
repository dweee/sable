"""Prepare a reproducible upstream merge and promote its exact checked PR head."""
import json
import os
import subprocess
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import HTTPRedirectHandler, Request, build_opener

PREFIX = "automation/fork-sync/"
API = "https://git.monke.fail/api/v1"
CONFLICT_MARKER = "<!-- fork-sync-conflict -->"
MAX_CONFLICT_LINES = 50


def load_policy():
    return json.loads(Path(".fork-ci.json").read_text())


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        raise ValueError("Forgejo API redirect refused")


class ApiError(SystemExit):
    def __init__(self, method, path, code):
        self.status_code = code
        super().__init__(f"Forgejo {method} {path}: HTTP {code}")


def git(*args, data=None):
    return subprocess.check_output(["git", *args], input=data, text=True).strip()


def api(path, payload=None, method=None, repo=None):
    slug = repo or os.environ["GITHUB_REPOSITORY"]
    request = Request(API + "/repos/" + slug + path,
                      method=method, headers={"Authorization": "token " + os.environ["TOKEN"],
                               "Content-Type": "application/json"},
                      data=None if payload is None else json.dumps(payload).encode())
    try:
        with build_opener(NoRedirect()).open(request, timeout=30) as response:
            body = response.read()
    except HTTPError as error:
        error.close()
        raise ApiError(request.get_method(), path, error.code) from None
    return json.loads(body) if body else None


def save_json(path, value):
    blob = git("hash-object", "-w", "--stdin", data=json.dumps(value, indent=2) + "\n")
    git("update-index", "--add", "--cacheinfo", "100644", blob, path)


def current_login():
    request = Request(API + "/user", headers={"Authorization": "token " + os.environ["TOKEN"]})
    with build_opener(NoRedirect()).open(request, timeout=30) as response:
        login = json.load(response)["login"]
    if not login or login == "forgejo-actions":
        raise SystemExit("UPDATE_TOKEN must belong to an account that can trigger PR checks")
    return login


def attribution_line(login, role="report"):
    return (f"> **Posted by:** `Forgejo Actions` · **Content:** `none (no model used)` · "
            f"**Model:** `none (no model used)` · **Account:** `{login}` · "
            f"**Evidence:** `none (no model used)` · **Role:** `{role}`")


def find_open_conflict_issue(repo):
    for page in range(1, 101):
        batch = api(f"/issues?state=open&type=issues&limit=50&page={page}", repo=repo)
        for issue in batch or []:
            if not issue.get("pull_request") and CONFLICT_MARKER in (issue.get("body") or ""):
                return issue
        if len(batch or []) < 50:
            break
    return None


def extract_conflict_lines(output):
    raw_lines = [line.strip()[:240] for line in (output or "").splitlines() if line.strip()]
    conflicts = [line for line in raw_lines if line.startswith("CONFLICT ")]
    selected = conflicts or raw_lines
    if len(selected) > MAX_CONFLICT_LINES:
        extra = len(selected) - MAX_CONFLICT_LINES
        return selected[:MAX_CONFLICT_LINES] + [f"... ({extra} more lines omitted)"]
    return selected


def report_conflict_issue(policy, repo, base, upstream, reason, output=""):
    login = current_login()
    lines = extract_conflict_lines(output)
    title = f"Upstream merge conflict: {policy['branch']} {upstream[:12]}"
    body_parts = [
        attribution_line(login, role="report"),
        "",
        CONFLICT_MARKER,
        reason,
        "",
        f"- **Base (`{policy['base']}`):** `{base}`",
        f"- **Upstream (`{policy['upstream']}` `{policy['branch']}`):** `{upstream}`",
    ]
    if lines:
        body_parts.extend(["", "```text", *lines, "```"])
    body = "\n".join(body_parts) + "\n"
    try:
        existing = find_open_conflict_issue(repo)
        if existing:
            if existing.get("title") == title and (existing.get("body") or "") == body:
                print("Existing upstream conflict issue is current:", existing.get("html_url", existing["number"]))
                return
            updated = api(f"/issues/{existing['number']}", {"title": title, "body": body}, method="PATCH", repo=repo)
            print("Updated conflict issue:", (updated or existing).get("html_url", existing["number"]))
            return
        created = api("/issues", {"title": title, "body": body}, repo=repo)
        print("Opened conflict issue:", (created or {}).get("html_url", "created"))
    except ApiError as error:
        if error.status_code == 410:
            print("Issues are disabled; skipping upstream conflict issue")
            return
        raise


def close_conflict_issue(repo, upstream):
    if not os.environ.get("UPDATE_TOKEN") or not os.environ.get("TOKEN"):
        return
    try:
        existing = find_open_conflict_issue(repo)
        if existing:
            api(f"/issues/{existing['number']}", {"state": "closed"}, method="PATCH", repo=repo)
            print("Closed resolved conflict issue:", existing.get("html_url", existing["number"]), "at", upstream)
    except ApiError as error:
        if error.status_code in (403, 404, 410):
            return
        raise


def checks_pass(pr, head, policy, repo):
    # Bind each required workflow to this PR and its current immutable commit.
    required = set(policy["required_workflows"])
    seen = {}
    page = 1
    while required - seen.keys():
        query = urlencode({"event": "pull_request", "head_sha": head, "limit": 50, "page": page})
        runs = api("/actions/runs?" + query, repo=repo)["workflow_runs"]
        for run in runs or []:
            workflow = run["workflow_id"]
            if (workflow in required and run["event"] == "pull_request"
                    and run["commit_sha"] == head
                    and run["prettyref"] == f"#{pr['number']}"):
                seen.setdefault(workflow, run["status"])
        if len(runs or []) < 50 or runs[-1]["created"] < pr["created_at"]:
            break
        page += 1
    if required != seen.keys() or any(value != "success" for value in seen.values()):
        print("Awaiting successful PR workflows", sorted(required), seen)
        return False
    statuses = api("/commits/" + head + "/status", repo=repo)
    return statuses["sha"] == head and statuses["state"] == "success"


def resolve_upstream(policy):
    git("fetch", "--no-tags", policy["upstream"], policy["branch"])
    return git("rev-parse", "FETCH_HEAD^{commit}")


def sync():
    policy = load_policy()
    base_branch = policy["base"]
    repo = os.environ["GITHUB_REPOSITORY"]
    base = git("rev-parse", "HEAD")
    upstream = resolve_upstream(policy)
    ancestry = subprocess.run(["git", "merge-base", "--is-ancestor", upstream, base])
    if ancestry.returncode == 0:
        close_conflict_issue(repo, upstream)
        print("Current at", upstream)
        return
    if ancestry.returncode != 1:
        ancestry.check_returncode()

    if not os.environ.get("UPDATE_TOKEN"):
        raise SystemExit("UPDATE_TOKEN is required to publish a PR that triggers Forgejo checks")
    # Construct the candidate in Git's object database. The writer never
    # checks out the candidate or executes upstream scripts.
    try:
        tree = git("merge-tree", "--write-tree", base, upstream)
    except subprocess.CalledProcessError as error:
        if error.output:
            print(error.output, end="", flush=True)
        report_conflict_issue(
            policy, repo, base, upstream,
            "Upstream merge failed with deterministic conflicts; manual integration is required.",
            error.output or "",
        )
        return
    protected = [".forgejo", ".github", ".gitea", ".gitmodules", ".gitattributes",
                 "ci", ".fork-ci", ".fork-ci.json"]
    protected_changes = git("diff", "--name-only", base, tree, "--", *protected)
    if protected_changes:
        report_conflict_issue(
            policy, repo, base, upstream,
            "Automation or control paths changed upstream; manual integration is required.",
            protected_changes,
        )
        return
    git("read-tree", tree)
    save_json(".fork-ci/upstream-state.json", {"last_merged_upstream": upstream})
    tree = git("write-tree")
    # Stable identity makes publication retryable after a push or API failure.
    date = git("show", "-s", "--format=%cI", upstream)
    for role in ("AUTHOR", "COMMITTER"):
        os.environ.update({f"GIT_{role}_DATE": date, f"GIT_{role}_NAME": "Forgejo upstream sync",
                           f"GIT_{role}_EMAIL": "fork-sync@monke.fail"})
    head = git("commit-tree", tree, "-p", base, "-p", upstream, "-m", "Merge upstream " + upstream)
    branch = PREFIX + base[:12] + "-" + upstream[:12]
    prs = []
    for page in range(1, 101):
        batch = api(f"/pulls?state=open&limit=50&page={page}", repo=repo)
        prs.extend(batch)
        if len(batch) < 50:
            break
    else:
        raise SystemExit("Open PR inventory exceeds 100 pages")
    stale = []
    for pr in prs:
        if pr["base"]["ref"] != base_branch:
            continue
        if pr["head"]["repo"] and pr["head"]["repo"]["full_name"] == repo and pr["head"]["ref"] == branch:
            if pr["head"]["sha"] != head:
                raise SystemExit("Candidate branch differs from computed merge")
            if os.environ["AUTO"] == "true" and checks_pass(pr, head, policy, repo):
                # Forgejo checks head_commit_id and fast-forward ancestry under its merge lock.
                api(f"/pulls/{pr['number']}/merge", {"Do": "fast-forward-only", "head_commit_id": head}, repo=repo)
                print("Merged", pr["html_url"], "at", head)
            elif os.environ["AUTO"] != "true":
                print("Awaiting manual merge for", pr["html_url"])
            return
        if (pr["head"]["repo"] and pr["head"]["repo"]["full_name"] == repo
                and pr["head"]["ref"].startswith(PREFIX) and pr["title"].startswith("Sync upstream ")):
            stale.append(pr)
        if "upstream" in pr["title"].lower() and not pr["head"]["ref"].startswith(PREFIX):
            print("Existing upstream integration PR", pr["number"])
            return
    login = current_login()
    attribution = attribution_line(login, role="report")
    git("push", "origin", head + ":refs/heads/" + branch)
    pr = api("/pulls", {"title": "Sync upstream " + upstream[:12], "head": branch, "base": base_branch,
                        "body": attribution + "\n\nCandidate from " + base + " and " + upstream + "."}, repo=repo)
    if pr["user"]["login"] != login:
        raise SystemExit("Unexpected Forgejo PR author")
    print("Opened", pr["html_url"])
    for previous in stale:
        git("fetch", "--no-tags", "origin", previous["head"]["ref"])
        old = git("rev-parse", "FETCH_HEAD")
        if old != previous["head"]["sha"]:
            continue
        parents = git("show", "-s", "--format=%P", old).split()
        if len(parents) == 2 and all(subprocess.run(
                ["git", "merge-base", "--is-ancestor", parent, head]).returncode == 0
                for parent in parents):
            # Only retire our own deterministic merge, never a manually edited branch.
            subject = git("show", "-s", "--format=%s", old)
            if subject == "Merge upstream " + parents[1]:
                api(f"/pulls/{previous['number']}", {"state": "closed"}, method="PATCH", repo=repo)


if __name__ == "__main__":
    sync()
