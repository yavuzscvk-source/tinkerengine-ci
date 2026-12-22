#!/usr/bin/env python3
"""Runs the CI of a private repository on the free machines of this public one.

The logs here are public, the project is not. So everything the project prints
goes to files that are never uploaded, and this log shows only which step
passed or failed. Details go to the commit status in the private repository.

What is run is not written down here: the jobs and commands come from the
project's own .github/workflows/ci.yml. Anything in it that this program does
not understand is an error, never skipped.

  ci.py plan     finds the commit and its jobs, marks them as pending
  ci.py source   fetches the commit
  ci.py run      runs the steps of one job (gets no token)
  ci.py report   writes the result of the job to the commit
"""
import itertools
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

import yaml

RECIPE = ".github/workflows/ci.yml"
MACHINES = {"ubuntu-24.04", "ubuntu-24.04-arm", "ubuntu-latest"}  # free for public repositories
SKIPPED_ACTIONS = {"actions/checkout", "actions/cache", "actions/cache/restore", "actions/cache/save"}
BRANCHES = {"main", "develop"}
STATUS_PREFIX = "tinkerengine-ci: "
WAIT = float(os.environ.get("WAIT_SECONDS", 2))


class Problem(Exception):
    """A message for the commit status, which is private. In the public log only
    if public is set."""

    def __init__(self, text, public=""):
        super().__init__(text)
        self.public = public or "stopped, see the commit status"


# --- GitHub -----------------------------------------------------------------

class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None  # the token goes to the API address only


class GitHub:
    def __init__(self, repo, token, api=None):
        if not re.fullmatch(r"[\w.-]+/[\w.-]+", repo):
            raise Problem("bad repository name")
        if not token:
            raise Problem("no token", "the secret SOURCE_TOKEN is missing")
        self.repo = repo
        self._token = token
        self._api = (api or os.environ.get("GITHUB_API_URL") or "https://api.github.com").rstrip("/")
        self._opener = urllib.request.build_opener(NoRedirect)

    def call(self, path, body=None, raw=False):
        request = urllib.request.Request(
            f"{self._api}/repos/{self.repo}/{path}", None if body is None else json.dumps(body).encode(),
            {"Authorization": f"Bearer {self._token}", "User-Agent": "tinkerengine-ci",
             "Accept": "application/vnd.github.raw+json" if raw else "application/vnd.github+json"})
        for attempt in itertools.count(1):
            try:
                with self._opener.open(request, timeout=30) as answer:
                    data = answer.read()
                return data.decode() if raw else json.loads(data)
            except urllib.error.HTTPError as e:
                hint = {401: "token invalid or expired", 403: "token lacks a permission",
                        404: "not found, or the token may not see it"}.get(e.code, "")
                if e.code < 500 or attempt == 3:
                    what = path.split("/")[0].split("?")[0]
                    raise Problem(f"GitHub {what}: {e.code} {hint}", f"GitHub {what}: {e.code} {hint}") from None
            except (urllib.error.URLError, TimeoutError, ConnectionError):
                if attempt == 3:
                    raise Problem("GitHub is not reachable", "GitHub is not reachable") from None
            time.sleep(WAIT * attempt)

    def status(self, sha, context, state, text):
        self.call(f"statuses/{sha}", {"state": state, "context": context, "description": one_line(text, 140),
                                      "target_url": os.environ.get("RUN_URL") or None})


def one_line(text, limit):
    text = " ".join("".join(c if c.isprintable() else " " for c in text).split())
    return text if len(text) <= limit else text[:limit - 1] + "…"


# --- The project's ci.yml ---------------------------------------------------

def substitute(text, matrix):
    """Fills in ${{ matrix.x }}, the only expression that is supported."""
    def value(match):
        name = re.fullmatch(r"\s*matrix\.([\w-]+)\s*", match[1])
        if not name or name[1] not in matrix:
            raise Problem(f"ci.yml: expression not supported: {match[1].strip()}")
        return str(matrix[name[1]])
    return re.sub(r"\$\{\{(.*?)\}\}", value, str(text), flags=re.S)


def check_keys(where, mapping, known):
    extra = set(mapping) - known
    if extra:
        raise Problem(f"ci.yml: {where}: not supported: {', '.join(sorted(map(str, extra)))}")


def jobs_of(recipe):
    """Every job of the file with its matrix written out: [{"job", "name", "matrix", "machine"}]."""
    recipe = yaml.safe_load(recipe)
    check_keys("file", recipe, {"name", True, "on", "concurrency", "permissions", "env", "jobs"})
    found = []
    for key, job in recipe["jobs"].items():
        check_keys(key, job, {"name", "runs-on", "strategy", "steps", "env", "timeout-minutes", "permissions"})
        strategy = job.get("strategy") or {}
        check_keys(f"{key}: strategy", strategy, {"fail-fast", "matrix", "max-parallel"})
        axes = strategy.get("matrix") or {}
        if not all(isinstance(values, list) for values in axes.values()) or {"include", "exclude"} & set(axes):
            raise Problem(f"ci.yml: {key}: matrix not supported")
        for values in itertools.product(*axes.values()):
            matrix = dict(zip(axes, values))
            machine = substitute(job["runs-on"], matrix)
            if machine not in MACHINES:
                raise Problem(f"ci.yml: {key}: machine not allowed: {machine}")
            found.append({"job": key, "name": substitute(job.get("name", key), matrix), "matrix": matrix,
                          "machine": machine})
    if not found or len(found) > 20 or len({j["name"] for j in found}) != len(found):
        raise Problem("ci.yml: no jobs, too many, or two with the same name")
    return found


# --- plan and source --------------------------------------------------------

def find_commit(github, target):
    """(commit that gets the result, commit to build). For a pull request the
    second is its merge with the base branch, as in GitHub's own CI."""
    if target in BRANCHES:
        sha = github.call(f"branches/{target}")["commit"]["sha"]
        return sha, sha
    if not re.fullmatch(r"[1-9][0-9]{0,6}", target):
        raise Problem("bad target", "give a pull request number, develop or main")
    for _ in range(15):
        pull = github.call(f"pulls/{target}")
        if (pull["head"]["repo"] or {}).get("full_name") != github.repo:
            raise Problem("pull request from a fork", "pull requests from forks are not built")
        if pull["state"] != "open":
            raise Problem("pull request is closed", "the pull request is not open")
        head, merge = pull["head"]["sha"], pull["merge_commit_sha"]
        if pull["mergeable"] is False:
            github.status(head, STATUS_PREFIX + "merge", "failure", "Conflicts with the base branch")
            raise Problem("conflicts", "the pull request conflicts with its base branch")
        if pull["mergeable"] and merge:
            # GitHub makes the merge in the background. After a change of the
            # base branch it can still be the old one.
            base = github.call("branches/" + urllib.parse.quote(pull["base"]["ref"]))["commit"]["sha"]
            if [p["sha"] for p in github.call(f"git/commits/{merge}")["parents"]] == [base, head]:
                return head, merge
        time.sleep(WAIT)
    raise Problem("no merge", "GitHub has not merged the latest commits yet, start again")


def plan(github, target):
    head, build = find_commit(github, target)
    try:
        jobs = jobs_of(github.call(f"contents/{RECIPE}?ref={build}", raw=True))
    except Problem as e:
        github.status(head, STATUS_PREFIX + "plan", "error", str(e))
        raise
    except (yaml.YAMLError, KeyError, TypeError, AttributeError):
        github.status(head, STATUS_PREFIX + "plan", "error", "ci.yml cannot be read")
        raise Problem("ci.yml cannot be read") from None
    for job in jobs:
        github.status(head, STATUS_PREFIX + job["name"], "pending", "Queued")
    with open(os.environ["GITHUB_OUTPUT"], "a") as f:
        f.write(f"head={head}\nbuild={build}\njobs={json.dumps(jobs)}\n")
    print(f"{len(jobs)} jobs for {target}, commit {head[:7]}")


def source(token, repo, head, build, directory="src"):
    if not all(re.fullmatch(r"[0-9a-f]{40}", sha) for sha in (head, build)):
        raise Problem("bad commit")
    import base64
    server = (os.environ.get("GITHUB_SERVER_URL") or "https://github.com").rstrip("/")
    login = base64.b64encode(f"x-access-token:{token}".encode()).decode()
    # In the environment of these commands only: not in a file, not in a command line.
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0", "GIT_CONFIG_COUNT": "1",
           "GIT_CONFIG_KEY_0": f"http.{server}/.extraheader", "GIT_CONFIG_VALUE_0": f"Authorization: basic {login}"}
    env.pop("TOKEN", None)

    def git(*args):
        done = subprocess.run(["git", "-C", directory, *args], env=env, stdout=subprocess.PIPE,
                              stderr=subprocess.DEVNULL, text=True, check=False)
        if done.returncode:
            raise Problem(f"git {args[0]} failed", f"git {args[0]} failed")
        return done.stdout.strip()

    os.makedirs(directory)
    git("init", "-q")
    git("fetch", "-q", "--depth=2", f"{server}/{repo}", build)
    git("checkout", "-q", "--detach", build)
    if head != build and git("rev-parse", "HEAD^2") != head:
        raise Problem("the pull request changed meanwhile", "the pull request changed meanwhile, start again")
    print("source fetched")


# --- run --------------------------------------------------------------------

def explain(output):
    """The most useful line of a failed step."""
    failed = re.search(r"The following tests FAILED:\n((?:[ \t]+\d+ - .*\n?)+)", output)
    if failed:
        return "failed: " + ", ".join(re.findall(r"\d+ - (\S+)", failed[1]))
    error = re.search(r"^(?:\S*/)?([\w.+-]+:\d+(?::\d+)?: (?:fatal )?error: .*)$", output, re.M)
    if error:
        return error[1]
    lines = output.strip().splitlines()
    return lines[-1] if lines else ""


def tests_in(output):
    """(tests that passed, tests that did not run) as ctest reports them."""
    total = re.findall(r"tests passed, \d+ tests failed out of (\d+)", output)
    skipped = re.search(r"The following tests did not run:\n((?:[ \t]+\d+ - .*\n?)+)", output)
    return sum(map(int, total)), re.findall(r"\d+ - (\S+)", skipped[1]) if skipped else []


def read_env_file(path):
    """What a step added with echo "NAME=value" >> "$GITHUB_ENV"."""
    added = {}
    with open(path) as f:
        for line in f.read().splitlines():
            name, equals, value = line.partition("=")
            if not equals or not re.fullmatch(r"[A-Za-z_]\w*", name):
                raise Problem("ci.yml: GITHUB_ENV: only NAME=value lines are supported")
            added[name] = value
    return added


def run(job, logs, directory="src"):
    """Runs the job's steps and returns a summary."""
    directory = os.path.abspath(directory)
    with open(os.path.join(directory, RECIPE)) as f:
        text = f.read()
    if job not in jobs_of(text):
        raise Problem("ci.yml does not have this job")
    recipe = yaml.safe_load(text)
    steps, matrix = recipe["jobs"][job["job"]]["steps"], job["matrix"]
    os.makedirs(logs)
    ours = {"TOKEN", "JOB", "HEAD", "BUILD", "RESULT", "SOURCE_REPO", "RUN_URL"}
    env = {**{k: v for k, v in os.environ.items()
              if k not in ours and not k.startswith(("GITHUB_", "ACTIONS_", "INPUT_", "RUNNER_"))},
           "CI": "true", "GITHUB_ACTIONS": "true", "GITHUB_WORKSPACE": directory}
    for level in (recipe, recipe["jobs"][job["job"]]):
        env.update({k: substitute(v, matrix) for k, v in (level.get("env") or {}).items()})
    passed = 0
    for number, step in enumerate(steps, 1):
        name = substitute(step.get("name") or f"step {number}", matrix)
        if "uses" in step:
            action = step["uses"].split("@")[0]
            if action == "actions/upload-artifact":
                # Not uploaded, that would be public. But the file has to be there.
                path = os.path.join(directory, substitute(step["with"]["path"], matrix))
                if step["with"].get("if-no-files-found") == "error" and not os.path.exists(path):
                    print(f"FAIL {name}", flush=True)
                    raise Problem(f"{name}: no file {os.path.basename(path)}")
            elif action not in SKIPPED_ACTIONS:
                raise Problem(f"ci.yml: {name}: action not supported: {action}")
            continue
        check_keys(name, step, {"name", "id", "run", "env"})
        files = {key: os.path.join(logs, f"{number}-{key.lower()}") for key in
                 ("GITHUB_ENV", "GITHUB_OUTPUT", "GITHUB_PATH", "GITHUB_STEP_SUMMARY")}
        for path in files.values():
            open(path, "w").close()
        script, log = os.path.join(logs, f"{number}.sh"), os.path.join(logs, f"{number}.txt")
        with open(script, "w") as f:
            f.write(substitute(step["run"], matrix))
        extra = {k: substitute(v, matrix) for k, v in (step.get("env") or {}).items()}
        began = time.monotonic()
        with open(log, "wb") as output:
            code = subprocess.run(["bash", "-e", script], cwd=directory, env={**env, **files, **extra},
                                  stdin=subprocess.DEVNULL, stdout=output, stderr=subprocess.STDOUT,
                                  check=False).returncode
        with open(log, errors="replace") as f:
            output = f.read()
        count, skipped = tests_in(output)
        print(f"{'FAIL' if code or skipped else 'ok  '} {name} ({time.monotonic() - began:.0f} s)", flush=True)
        if code:
            raise Problem(f"{name}: {explain(output)}" if output.strip() else f"{name}: exit code {code}")
        if skipped:
            raise Problem(f"{name}: did not run: {', '.join(skipped)}")
        if os.path.getsize(files["GITHUB_PATH"]):
            raise Problem("ci.yml: GITHUB_PATH is not supported")
        env.update(read_env_file(files["GITHUB_ENV"]))
        passed += count
    if not passed:
        raise Problem("no tests were run")
    return f"{passed} tests passed"


# --- Command line -----------------------------------------------------------

def main(command):
    env = os.environ
    token = env.pop("TOKEN", "")
    result = os.path.join(env["RUNNER_TEMP"], "result.txt")
    if command == "plan":
        plan(GitHub(env["SOURCE_REPO"], token), env["TARGET"].strip())
    elif command == "source":
        source(token, env["SOURCE_REPO"], env["HEAD"], env["BUILD"])
    elif command == "run":
        if token:
            raise Problem("the project's code must not get the token")
        text = "The CI program itself failed"
        try:
            text = run(json.loads(env["JOB"]), os.path.join(env["RUNNER_TEMP"], "logs"))
        except Problem as e:
            text = str(e)
            raise
        finally:
            # A file, because GitHub shows outputs and variables in the log.
            with open(result, "w") as f:
                f.write(text)
        print(text)
    elif command == "report":
        state = {"success": "success", "failure": "failure"}.get(env["RESULT"], "error")
        text = "Cancelled or timed out" if state == "error" else "Failed before the first step"
        if state != "error" and os.path.exists(result):
            with open(result) as f:
                text = f.read()
        GitHub(env["SOURCE_REPO"], token).status(
            env["HEAD"], STATUS_PREFIX + json.loads(env["JOB"])["name"], state, text)
        print("reported")
    else:
        raise Problem("usage", "usage: ci.py plan|source|run|report")


if __name__ == "__main__":
    try:
        main(*sys.argv[1:2] or [""])
    except Problem as e:
        print("Error:", e.public)
        sys.exit(1)
    except Exception as e:  # a traceback could show parts of the project
        print("Error:", type(e).__name__)
        sys.exit(1)
