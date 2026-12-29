#!/usr/bin/env python3
"""Runs the CI of a private repository on the free machines of this public one.

The logs here are public, the project is not. So everything the project prints
goes to files that are never uploaded, and this log shows only which step
passed or failed. Details go to the commit status in the private repository.

What is run is not written down here: the jobs and commands come from the
project's own .github/workflows/ci.yml, or Tools/ci-mac.yml and
Tools/ci-iphone.yml for the tests on a Mac. Anything in it that this program does
not understand is an error, never skipped.

  ci.py plan     finds the commit and its jobs, marks them as pending
  ci.py source   fetches the commit, a pull request merged with its base branch
  ci.py develop  fetches a branch, for an upload to Apple (testflight.yml)
  ci.py run      runs the steps of one job (gets no token)
  ci.py pictures copies screenshots of the running game, the only thing that is
                 made public; the game itself is public, too
  ci.py report   writes the result of the job to the commit
"""
import base64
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

RECIPES = {"ci": ".github/workflows/ci.yml", "mac": "Tools/ci-mac.yml", "iphone": "Tools/ci-iphone.yml"}
RECIPE = RECIPES[os.environ.get("RECIPE") or "ci"]
MACHINES = {"ubuntu-24.04", "ubuntu-24.04-arm", "ubuntu-latest",
            "macos-15", "macos-15-intel", "macos-26", "macos-26-intel", "xcode-27"}  # free for public repositories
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

    def call(self, path, body=None):
        request = urllib.request.Request(
            f"{self._api}/repos/{self.repo}/{path}", None if body is None else json.dumps(body).encode(),
            {"Authorization": f"Bearer {self._token}", "User-Agent": "tinkerengine-ci",
             "Accept": "application/vnd.github+json"})
        for attempt in itertools.count(1):
            try:
                with self._opener.open(request, timeout=30) as answer:
                    return json.load(answer)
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
    """Every job of the file with its matrix written out: [{"job", "name", "matrix", "machine", "race"}].

    If a matrix gives several jobs the same name, they are one test that waits
    for different machines: a race, which the first to get a machine wins."""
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
    for j in found:
        j["race"] = sum(other["name"] == j["name"] for other in found) > 1
    if (not found or len(found) > 20 or len({(j["name"], j["machine"]) for j in found}) != len(found)
            or len({j["name"] for j in found}) != len({(j["name"], j["job"]) for j in found})):
        raise Problem("ci.yml: no jobs, too many, or two with the same name")
    return found


# --- plan and source --------------------------------------------------------

def find_commits(github, target):
    """The commit of a branch, or the base branch of the first pull request
    followed by the pull requests to merge into it. The last gets the result."""
    if target in BRANCHES:
        return [github.call(f"branches/{target}")["commit"]["sha"]]
    if not re.fullmatch(r"[1-9][0-9]{0,6}(\+[1-9][0-9]{0,6}){0,19}", target):
        raise Problem("bad target", "give a pull request number, several like 7+9, develop or main")
    pulls = [github.call(f"pulls/{number}") for number in target.split("+")]
    for pull in pulls:
        if (pull["head"]["repo"] or {}).get("full_name") != github.repo:
            raise Problem("pull request from a fork", "pull requests from forks are not built")
        if pull["state"] != "open":
            raise Problem("pull request is closed", "the pull request is not open")
    base = urllib.parse.quote(pulls[0]["base"]["ref"])
    return [github.call(f"branches/{base}")["commit"]["sha"], *(pull["head"]["sha"] for pull in pulls)]


def plan(github, token, target):
    commits = find_commits(github, target)
    head = commits[-1]
    try:
        source(token, github.repo, commits)
        with open(os.path.join("src", RECIPE)) as f:
            jobs = jobs_of(f.read())
    except Problem as e:
        github.status(head, STATUS_PREFIX + "plan", "error", str(e))
        raise
    except (yaml.YAMLError, OSError, KeyError, TypeError, AttributeError):
        github.status(head, STATUS_PREFIX + "plan", "error", "ci.yml cannot be read")
        raise Problem("ci.yml cannot be read") from None
    for name in dict.fromkeys(job["name"] for job in jobs):
        github.status(head, STATUS_PREFIX + name, "pending", "Queued")
    with open(os.environ["GITHUB_OUTPUT"], "a") as f:
        f.write(f"head={head}\ncommits={' '.join(commits)}\njobs={json.dumps(jobs)}\n")
    print(f"{len(jobs)} jobs for {target}: " + " + ".join(sha[:7] for sha in commits))


def source(token, repo, commits, directory="src"):
    """Fetches the commits and merges them in this order, as merging the pull
    requests would. GitHub's own test merge is not used: it can be older than
    the base branch."""
    if not commits or not all(re.fullmatch(r"[0-9a-f]{40}", sha) for sha in commits):
        raise Problem("bad commit")
    server = (os.environ.get("GITHUB_SERVER_URL") or "https://github.com").rstrip("/")
    login = base64.b64encode(f"x-access-token:{token}".encode()).decode()
    # In the environment of these commands only: not in a file, not in a command line.
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0", "GIT_CONFIG_COUNT": "1",
           "GIT_CONFIG_KEY_0": f"http.{server}/.extraheader", "GIT_CONFIG_VALUE_0": f"Authorization: basic {login}"}

    def git(*args, problem=""):
        done = subprocess.run(["git", "-C", directory, *args], env=env, stdout=subprocess.DEVNULL,
                              stderr=subprocess.DEVNULL, check=False)
        if done.returncode:
            problem = problem or f"git {args[0]} failed"
            raise Problem(problem, problem)

    os.makedirs(directory)
    git("init", "-q")
    git("fetch", "-q", "--no-tags", f"{server}/{repo}", *commits)
    git("checkout", "-q", "--detach", commits[0])
    for sha in commits[1:]:
        git("-c", "user.name=ci", "-c", "user.email=ci@localhost", "merge", "-q", "--no-ff", "-m", "merge", sha,
            problem=f"Conflicts with the base branch ({sha[:7]})")
    print("source fetched")


def wins(github, sha, job, run):
    """Whether this machine is the first of its race. Each writes a status, and
    GitHub numbers them, so also two at the same time agree on who was first."""
    context, mine = f"{STATUS_PREFIX}{job['name']}, machine", f"{job['machine']}, run {run}"
    github.status(sha, context, "success", mine)
    time.sleep(WAIT)
    for page in itertools.count(1):
        claims = github.call(f"commits/{sha}/statuses?per_page=100&page={page}")
        for claim in claims:  # newest first
            if claim["context"] == context and claim["description"].endswith(f", run {run}"):
                first = claim["description"]
        if len(claims) < 100:
            return first == mine


# --- run --------------------------------------------------------------------

def explain(output):
    """The most useful line of a failed step."""
    failed = re.search(r"The following tests FAILED:\n((?:[ \t]+\d+ - .*\n?)+)", output)
    if failed:
        reasons = list(dict.fromkeys(re.findall(r"(?:FAILED (?:\S*/)?|FAIL: )(.+)$", output, re.M)))[:8]
        return "; ".join(["failed: " + ", ".join(re.findall(r"\d+ - (\S+)", failed[1])), *reasons])
    error = re.search(r"^(?:\S*/)?([\w.+-]+:\d+(?::\d+)?: (?:fatal )?error: .*)$", output, re.M)
    if error:
        return error[1]
    lines = output.strip().splitlines()
    return lines[-1] if lines else ""


def tests_in(output):
    """(tests that passed, tests that did not run) as ctest reports them."""
    total = re.findall(r"tests passed(?:, \d+ tests failed)? out of (\d+)", output)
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
    ours = {"RECIPE", "TOKEN", "JOB", "HEAD", "COMMITS", "RESULT", "SOURCE_REPO", "RUN_URL", "RUN"}
    env = {**{k: v for k, v in os.environ.items()
              if k not in ours and not k.startswith(("GITHUB_", "ACTIONS_", "INPUT_", "RUNNER_"))},
           "CI": "true", "GITHUB_ACTIONS": "true", "GITHUB_WORKSPACE": directory}
    for level in (recipe, recipe["jobs"][job["job"]]):
        env.update({k: substitute(v, matrix) for k, v in (level.get("env") or {}).items()})
    passed, reports = 0, []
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
        # Measurements for the commit status, e.g. from ctest --verbose.
        reports += re.findall(r"^(?:\d+: )?REPORT: (.+)$", output, re.M)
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
    return "; ".join([f"{passed} tests passed", *reports])


# --- pictures ---------------------------------------------------------------

def pictures(directory="src", to="pictures"):
    """Screenshots only: a few PNG files of a moderate size, without the text
    that such files can hold. Everything else stays here."""
    folder, kept = os.path.join(directory, "build", "pictures"), 0
    os.makedirs(to, exist_ok=True)
    for name in sorted(os.listdir(folder)) if os.path.isdir(folder) else []:
        path = os.path.join(folder, name)
        if kept == 6 or not re.fullmatch(r"[a-z0-9-]{1,30}\.png", name) or os.path.islink(path) or os.path.getsize(path) > 8_000_000:
            continue
        with open(path, "rb") as f:
            data = f.read()
        clean, at = data[:8], 8
        if clean != b"\x89PNG\r\n\x1a\n":
            continue
        while at + 12 <= len(data):
            end = at + 12 + int.from_bytes(data[at:at + 4], "big")
            if data[at + 4:at + 8] in (b"IHDR", b"PLTE", b"IDAT", b"IEND"):
                clean += data[at:end]
            at = end
        with open(os.path.join(to, name), "wb") as f:
            f.write(clean)
        kept += 1
    print(f"{kept} pictures")


# --- Command line -----------------------------------------------------------

def main(command):
    env = os.environ
    token = env.pop("TOKEN", "")
    result = os.path.join(env["RUNNER_TEMP"], "result.txt")
    if command == "plan":
        plan(GitHub(env["SOURCE_REPO"], token), token, env["TARGET"].strip())
    elif command == "source":
        job = json.loads(env["JOB"])
        won = not job["race"] or wins(GitHub(env["SOURCE_REPO"], token), env["HEAD"], job, env["RUN"])
        with open(env["GITHUB_OUTPUT"], "a") as f:
            f.write(f"won={'yes' if won else 'no'}\n")
        if won:
            source(token, env["SOURCE_REPO"], env["COMMITS"].split())
        else:
            print("another machine was faster and runs this test")
    elif command == "develop":
        repo = env["SOURCE_REPO"]
        branch = env.get("BRANCH", "").strip() or "develop"
        if not re.fullmatch(r"develop|main|(feature|fix)/[\w.-]{1,80}", branch):
            raise Problem("bad branch", "give develop, main, feature/... or fix/...")
        found = GitHub(repo, token).call(f"branches/{urllib.parse.quote(branch, safe='')}")
        source(token, repo, [found["commit"]["sha"]])
    elif command == "why":
        # The public log only says that it failed; the commit, which is private, says why.
        lines = []
        for name in ("libraries.txt", "build.txt"):
            path = os.path.join(env["RUNNER_TEMP"], name)
            if os.path.exists(path):
                with open(path, errors="replace") as f:
                    lines += [line for line in f if re.search(r"\berror\b", line, re.I)]
        head = subprocess.run(["git", "-C", "src", "rev-parse", "HEAD"], capture_output=True, text=True, check=True).stdout.strip()
        whole = one_line(" | ".join(re.sub(r"\S*/src/", "", line) for line in lines[:4]) or "no line with an error", 4 * 139)
        for part in range(0, (len(whole) - 1) // 139 + 1):
            GitHub(env["SOURCE_REPO"], token).status(head, f"{STATUS_PREFIX}TestFlight {part + 1}", "failure", whole[139 * part:139 * (part + 1)])
        print("reported")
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
        print(text.split(";")[0])  # measurements stay private
    elif command == "pictures":
        pictures()
    elif command == "report":
        state = {"success": "success", "failure": "failure"}.get(env["RESULT"], "error")
        text = "Cancelled or timed out" if state == "error" else "Failed before the first step"
        if state != "error" and os.path.exists(result):
            with open(result) as f:
                text = f.read()
        github, name = GitHub(env["SOURCE_REPO"], token), STATUS_PREFIX + json.loads(env["JOB"])["name"]
        # GitHub cuts a status off at 140 characters; the rest of a failure goes into more of them.
        whole = one_line(text, 4 * 139)
        for part in range(1, 4 if state == "failure" else 1):
            if rest := whole[139 * part:139 * (part + 1)]:
                github.status(env["HEAD"], f"{name}, continued {part}", state, rest)
        github.status(env["HEAD"], name, state, text)
        print("reported")
    else:
        raise Problem("usage", "usage: ci.py plan|source|develop|why|run|pictures|report")


if __name__ == "__main__":
    try:
        main(*sys.argv[1:2] or [""])
    except Problem as e:
        print("Error:", e.public)
        sys.exit(1)
    except Exception as e:  # a traceback could show parts of the project
        print("Error:", type(e).__name__)
        sys.exit(1)
