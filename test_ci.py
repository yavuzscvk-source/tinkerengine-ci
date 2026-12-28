"""Runs the real program against a small project and a fake GitHub."""
import http.server
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path

import ci

HERE = Path(__file__).resolve().parent
TOKEN = "test-token-SECRET123"
REPO = "owner/project"
RECIPE = """
name: CI
on: [push]
env: {TOP: top}
jobs:
  linux:
    name: Linux (${{ matrix.compiler }})
    runs-on: ubuntu-24.04
    strategy: {fail-fast: false, matrix: {compiler: [gcc, clang]}}
    steps:
      - uses: actions/checkout@v4
      - name: Select compiler
        run: echo "CC=${{ matrix.compiler }}" >> "$GITHUB_ENV"
      - name: Build
        env: {EXTRA: more}
        run: |
          echo "private-output $CC $TOP $EXTRA"
          env > env.txt
          ./build.sh
      - name: Test
        run: ./test.sh
      - uses: actions/upload-artifact@v4
        with: {name: shot, path: shot.png, if-no-files-found: error}
"""
PASSED = "echo '100% tests passed, 0 tests failed out of 3'"
FAILED = """printf '50%% tests passed, 1 tests failed out of 2\\n\\nThe following tests FAILED:\\n\\t  2 - SecretTests (Failed)\\n'; exit 8"""
SKIPPED = PASSED + """; printf '\\nThe following tests did not run:\\n\\t  3 - VulkanTests (Skipped)\\n'"""


class FakeGitHub(http.server.ThreadingHTTPServer):
    def __init__(self, api):
        super().__init__(("127.0.0.1", 0), Handler)
        self.api, self.statuses, self.claims, self.fail = api, [], [], []
        self.url = f"http://127.0.0.1:{self.server_port}"
        threading.Thread(target=self.serve_forever, daemon=True).start()


class Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def answer(self, code, body, **headers):
        self.send_response(code)
        for name, value in headers.items():
            self.send_header(name, value)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def handle_any(self, body=None):
        if self.server.fail:
            code = self.server.fail.pop(0)
            return self.answer(code, b"{}", **({"Location": "http://127.0.0.1:1/"} if code == 302 else {}))
        if self.headers["Authorization"] != f"Bearer {TOKEN}":
            return self.answer(401, b"{}")
        path = self.path.removeprefix(f"/repos/{REPO}/")
        if path.startswith("statuses/"):
            self.server.claims.insert(0, body)  # newest first, as GitHub does
            self.server.statuses.append((path.split("/")[1], body["context"], body["state"], body["description"]))
            return self.answer(201, b"{}")
        if path.startswith("commits/"):
            page = int(path.rpartition("=")[2])
            return self.answer(200, json.dumps(self.server.claims[100 * (page - 1):100 * page]).encode())
        value = self.server.api(path)
        if value is None:
            return self.answer(404, b"{}")
        return self.answer(200, json.dumps(value).encode())

    def do_GET(self):
        self.handle_any()

    def do_POST(self):
        self.handle_any(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))


class CiTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.dir = Path(temp.name)
        self.repo = self.dir / "server" / REPO
        self.repo.mkdir(parents=True)
        self.git("init", "-q", "-b", "develop")
        self.git("config", "uploadpack.allowAnySHA1InWant", "true")
        self.develop = self.commit(RECIPE, "touch shot.png", PASSED)
        self.pull = {"state": "open", "head": {"repo": {"full_name": REPO}},
                     "base": {"ref": "develop"}}
        self.pulls = {"pulls/7": self.pull}
        self.github = FakeGitHub(self.api)
        self.addCleanup(self.github.server_close)
        self.addCleanup(self.github.shutdown)
        self.public = ""  # everything that would be in the public log

    def git(self, *args):
        return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args], cwd=self.repo,
                              check=True, capture_output=True, text=True).stdout.strip()

    def commit(self, recipe=None, build=None, test=None):
        (self.repo / ".github/workflows").mkdir(parents=True, exist_ok=True)
        if recipe:
            (self.repo / ".github/workflows/ci.yml").write_text(recipe)
        for name, text in (("build.sh", build), ("test.sh", test)):
            if text:
                (self.repo / name).write_text(f"#!/bin/bash\n{text}\n")
                (self.repo / name).chmod(0o755)
        self.git("add", "-A")
        self.git("commit", "-q", "--allow-empty", "-m", "private-subject")
        return self.git("rev-parse", "HEAD")

    def pull_request(self, **files):
        self.git("checkout", "-q", "-b", "feature")
        self.pull["head"]["sha"] = self.commit(**files)
        self.git("checkout", "-q", "develop")
        (self.repo / "new-in-develop").write_text("")
        self.develop = self.commit()

    def api(self, path):
        if path == "branches/develop":
            return {"commit": {"sha": self.develop}}
        if path in self.pulls:
            return self.pulls[path]
        return None

    def ci(self, command, ok=True, **env):
        done = subprocess.run(
            [sys.executable, HERE / "ci.py", command], cwd=self.dir, capture_output=True, text=True, check=False,
            env={"PATH": os.environ["PATH"], "HOME": str(self.dir), "RUNNER_TEMP": str(self.dir), "SOURCE_REPO": REPO,
                 "GITHUB_API_URL": self.github.url, "GITHUB_SERVER_URL": f"file://{self.dir}/server",
                 "GITHUB_OUTPUT": str(self.dir / "output"), "WAIT_SECONDS": "0", "ACTIONS_RUNTIME_TOKEN": "actions-secret",
                 **env})
        self.public += done.stdout + done.stderr
        self.assertEqual(done.returncode == 0, ok, done.stdout + done.stderr)
        return done.stdout

    def new_machine(self):
        for name in ("src", "logs"):
            shutil.rmtree(self.dir / name, ignore_errors=True)

    def plan(self, target="develop", ok=True, **env):
        self.new_machine()
        said = self.ci("plan", ok, **{"TOKEN": TOKEN, "TARGET": target, **env})
        if ok:
            self.out = dict(line.split("=", 1) for line in (self.dir / "output").read_text().splitlines())
        return said

    def build(self, ok=True, number=0):
        shas = {"HEAD": self.out["head"], "COMMITS": self.out["commits"]}
        job = json.dumps(json.loads(self.out["jobs"])[number])
        self.new_machine()
        self.ci("source", TOKEN=TOKEN, JOB=job, **shas)
        said = self.ci("run", ok, JOB=job, **shas)
        self.ci("report", TOKEN=TOKEN, JOB=job, RESULT="success" if ok else "failure", **shas)
        return said

    def tearDown(self):
        for secret in (TOKEN, "private-output", "private-subject", "SecretTests", "secret.cpp"):
            self.assertNotIn(secret, self.public)

    def test_develop(self):
        self.plan()
        self.assertEqual([j["name"] for j in json.loads(self.out["jobs"])], ["Linux (gcc)", "Linux (clang)"])
        said = self.build(number=1)
        self.assertIn("ok   Test", said)
        self.assertEqual(self.github.statuses, [
            (self.develop, "tinkerengine-ci: Linux (gcc)", "pending", "Queued"),
            (self.develop, "tinkerengine-ci: Linux (clang)", "pending", "Queued"),
            (self.develop, "tinkerengine-ci: Linux (clang)", "success", "3 tests passed")])
        self.assertIn("private-output clang top more", (self.dir / "logs/3.txt").read_text())

    def test_the_first_machine_of_a_race_runs_it(self):
        axis = "matrix: {compiler: [gcc, clang]}"
        race = RECIPE.replace("Linux (${{ matrix.compiler }})", "Linux").replace("runs-on: ubuntu-24.04", "runs-on: ${{ matrix.machine }}")
        self.develop = self.commit(race.replace(axis, "matrix: {compiler: [gcc], machine: [macos-15, macos-26, xcode-27]}"))
        self.plan()
        self.assertEqual([s[1] for s in self.github.statuses], ["tinkerengine-ci: Linux"])
        jobs = json.loads(self.out["jobs"])

        def start(number, run):
            self.new_machine()
            (self.dir / "output").write_text("")
            self.ci("source", TOKEN=TOKEN, JOB=json.dumps(jobs[number]), HEAD=self.out["head"], COMMITS=self.out["commits"], RUN=run)
            self.assertEqual((self.dir / "src").exists(), "won=yes" in (self.dir / "output").read_text())
            return (self.dir / "src").exists()

        self.assertEqual([start(1, "5.1"), start(0, "5.1"), start(2, "5.1")], [True, False, False])
        self.github.claims[:0] = [{"context": "other", "description": ""}] * 150  # on the next page
        self.assertEqual([start(2, "5.1"), start(0, "5.2"), start(1, "5.2")], [False, True, False])

    def test_same_name_twice_is_an_error(self):
        same = RECIPE.replace("Linux (${{ matrix.compiler }})", "Linux")
        self.develop = self.commit(same)  # on the same machine: not a race
        self.assertIn("see the commit status", self.plan(ok=False))

    def test_measurements_go_to_the_status_only(self):
        self.develop = self.commit(test="echo '3: REPORT: walk 16ms'; " + PASSED)
        self.plan()
        self.assertNotIn("walk", self.build())
        self.assertEqual(self.github.statuses[-1][3], "3 tests passed; walk 16ms")

    def test_summary_of_newer_ctest(self):
        self.assertEqual(ci.tests_in("100% tests passed out of 9\n"), (9, []))
        self.assertEqual(ci.tests_in("100% tests passed, 0 tests failed out of 3\n"), (3, []))

    def test_project_code_sees_no_secret(self):
        self.plan()
        self.build()
        for path in ("src/env.txt", "src/.git/config"):
            text = (self.dir / path).read_text()
            for secret in (TOKEN, "actions-secret", "basic", "HEAD=", "COMMITS=", "JOB="):
                self.assertNotIn(secret, text)

    def test_the_merge_is_built_and_the_head_gets_the_result(self):
        self.pull_request(build="touch shot.png; touch merged")
        self.plan("7")
        self.assertEqual((self.out["head"], self.out["commits"]),
                         (self.pull["head"]["sha"], f"{self.develop} {self.pull['head']['sha']}"))
        self.build()
        self.assertTrue((self.dir / "src/merged").exists())
        self.assertTrue((self.dir / "src/new-in-develop").exists())
        self.assertEqual(self.github.statuses[-1][:3],
                         (self.pull["head"]["sha"], "tinkerengine-ci: Linux (gcc)", "success"))

    def failing(self, description, **files):
        self.develop = self.commit(**files)
        self.plan()
        self.build(ok=False)
        self.assertEqual(self.github.statuses[-1][2:], ("failure", description))

    def test_failing_test(self):
        self.failing("Test: failed: SecretTests", test=FAILED)

    def test_long_reason_is_continued(self):
        many = "".join(f"echo '  FAILED x.cpp:{n}: CHECK(something quite long, number {n})'; " for n in range(6))
        self.develop = self.commit(test=many + FAILED)
        self.plan()
        self.build(ok=False)
        name = "tinkerengine-ci: Linux (gcc)"
        said = [s for s in self.github.statuses if s[1].startswith(name) and s[2] == "failure"]
        self.assertEqual([s[1] for s in said], [name + ", continued 1", name + ", continued 2", name])
        whole = said[2][3][:-1] + said[0][3] + said[1][3]
        for n in range(6):
            self.assertIn(f"number {n})", whole)

    def test_test_that_did_not_run(self):
        self.failing("Test: did not run: VulkanTests", test=SKIPPED)

    def test_no_tests(self):
        self.failing("no tests were run", test="true")

    def test_compiler_error(self):
        self.failing("Build: secret.cpp:9:2: error: private-output",
                     build="echo '/work/src/secret.cpp:9:2: error: private-output' >&2; exit 1")

    def test_missing_screenshot(self):
        self.failing("step 5: no file shot.png", build="true")

    def test_token_in_the_output_of_a_failed_step_stays_private(self):
        self.failing(f"Build: {TOKEN}", build=f"echo {TOKEN}; exit 1")

    def test_what_is_not_understood_is_an_error(self):
        for old, new, message in (
                ("runs-on: ubuntu-24.04", "runs-on: ubuntu-24.04-64core",
                 "ci.yml: linux: machine not allowed: ubuntu-24.04-64core"),
                ("name: Linux (${{ matrix.compiler }})", "name: ${{ secrets.X }}", "ci.yml: expression not supported: secrets.X"),
                ("    strategy:", "    services: {}\n    strategy:", "ci.yml: linux: not supported: services"),
                (RECIPE, "- broken: [", "ci.yml cannot be read")):
            self.develop = self.commit(recipe=RECIPE.replace(old, new))
            self.plan(ok=False)
            self.assertEqual(self.github.statuses, [(self.develop, "tinkerengine-ci: plan", "error", message)])
            self.github.statuses.clear()

    def test_steps_that_are_not_understood_fail(self):
        for old, new, message in (
                ("actions/checkout@v4", "someone/else@v1", "ci.yml: step 1: action not supported: someone/else"),
                ("- name: Build\n", "- name: Build\n        if: false\n", "ci.yml: Build: not supported: if")):
            self.develop = self.commit(recipe=RECIPE.replace(old, new))
            self.plan()
            self.build(ok=False)
            self.assertEqual(self.github.statuses[-1][2:], ("failure", message))

    def test_pull_requests_that_are_not_built(self):
        self.pull_request()
        for change, message in (({"head": {"repo": {"full_name": "stranger/project"}, "sha": "0" * 40}}, "forks"),
                                ({"head": {"repo": None, "sha": "0" * 40}}, "forks"), ({"state": "closed"}, "not open")):
            self.pulls["pulls/7"] = {**self.pull, **change}
            self.assertIn(message, self.plan("7", ok=False))
        self.assertEqual(self.github.statuses, [])

    def test_conflicts(self):
        self.pull_request(build="echo one")
        self.develop = self.commit(build="echo two")
        self.assertIn("Conflicts with the base branch", self.plan("7", ok=False))
        head = self.pull["head"]["sha"]
        self.assertEqual(self.github.statuses, [
            (head, "tinkerengine-ci: plan", "error", f"Conflicts with the base branch ({head[:7]})")])

    def test_several_pull_requests_in_order(self):
        self.pull_request(build="touch shot.png; touch merged")
        # The second one starts from the first, and its base is not develop.
        self.git("checkout", "-q", "feature")
        self.git("checkout", "-q", "-b", "stacked")
        (self.repo / "from-stacked").write_text("")
        self.pulls["pulls/9"] = {**self.pull, "head": {**self.pull["head"], "sha": self.commit()}, "base": {"ref": "feature"}}
        self.git("checkout", "-q", "develop")
        self.plan("7+9")
        first, second = (self.pulls[p]["head"]["sha"] for p in ("pulls/7", "pulls/9"))
        self.assertEqual(self.out["commits"], f"{self.develop} {first} {second}")
        self.build()
        for name in ("merged", "new-in-develop", "from-stacked"):
            self.assertTrue((self.dir / "src" / name).exists())
        self.assertEqual({s[0] for s in self.github.statuses}, {second})
        self.pulls["pulls/9"]["head"]["repo"] = None
        self.assertIn("forks", self.plan("7+9", ok=False))

    def test_bad_input(self):
        for target in ("", "0", "feature", "7; id", "../7", "$(id)", "7+", "+7", "7+develop"):
            self.assertIn("pull request number", self.plan(target, ok=False))
        self.assertIn("404", self.plan("8", ok=False))
        self.assertIn("SOURCE_TOKEN is missing", self.plan(ok=False, TOKEN=""))
        self.assertIn("401", self.plan(ok=False, TOKEN="other-token"))

    def test_github_problems(self):
        self.github.fail = [502, 503]
        self.plan()
        self.github.fail = [302]
        self.assertIn("302", self.plan(ok=False))

    def test_the_project_never_gets_the_token(self):
        self.plan()
        self.ci("run", False, TOKEN=TOKEN, JOB=json.dumps(json.loads(self.out["jobs"])[0]))

    def test_cancelled(self):
        self.plan()
        self.ci("report", TOKEN=TOKEN, HEAD=self.develop, JOB=json.dumps(json.loads(self.out["jobs"])[0]), RESULT="cancelled")
        self.assertEqual(self.github.statuses[-1][2:], ("error", "Cancelled or timed out"))


class Pictures(unittest.TestCase):
    def test_only_clean_screenshots_leave(self):
        def chunk(kind, data=b"x"):
            return len(data).to_bytes(4, "big") + kind + data + b"crc!"
        head = b"\x89PNG\r\n\x1a\n"
        with tempfile.TemporaryDirectory() as folder:
            source, to = Path(folder) / "src", Path(folder) / "out"
            made = source / "build" / "pictures"
            made.mkdir(parents=True)
            (made / "game.png").write_bytes(head + chunk(b"IHDR") + chunk(b"tEXt", b"secret") + chunk(b"IDAT") + chunk(b"IEND") + b"secret")
            (made / "code.png").write_bytes(b"int main")
            (made / "notes.txt").write_bytes(head)
            (made / "Main.cpp.png").write_bytes(head)
            (source / "real.png").write_bytes(head)
            (made / "link.png").symlink_to(source / "real.png")
            ci.pictures(str(source), str(to))
            self.assertEqual([p.name for p in to.iterdir()], ["game.png"])
            self.assertEqual((to / "game.png").read_bytes(), head + chunk(b"IHDR") + chunk(b"IDAT") + chunk(b"IEND"))
            ci.pictures(str(Path(folder) / "nothing"), str(to))


if __name__ == "__main__":
    unittest.main()
