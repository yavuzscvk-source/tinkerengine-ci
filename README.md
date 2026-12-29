# tinkerengine-ci

Builds and tests TinkerEngine, a private project, on GitHub's machines. This
repository has only the program that does it. The project's code is not here and
does not appear in the logs.

**Use:** Actions, Build, Run workflow, then a pull request number or `develop`.
The recipe `mac` runs the project's `Tools/ci-mac.yml` on a Mac instead: Metal
and Safari. `7+9` tests what the base branch will be after merging 7 and then 9.
The result appears next to the commit in the private repository.

## How it works

1. `plan` finds the commit. For a pull request that is its merge with the base
   branch, as in GitHub's own CI. The jobs come from the project's
   `.github/workflows/ci.yml`, so there is no second list of tests to maintain.
2. Each job gets a machine of its own, fetches the commit and runs the steps of
   that file. Something in it that `ci.py` does not understand is an error.
   Jobs of one matrix with the same name are one test that waits for several
   kinds of machines: the first machine runs it, the others stop at once. GitHub
   ends the ones still waiting after 15 minutes and calls the whole run
   cancelled; the commit status is what counts.
3. The result is written as a commit status, with the reason of a failure.

## What stays private

- The output of every step goes to a file on the machine, which GitHub deletes
  after the job. The public log shows step names, results and times.
- No logs and no cache are uploaded. The recipe `iphone` (`Tools/ci-iphone.yml`,
  the game in the iPhone simulator) uploads screenshots of the running game for
  three days, and nothing else: the game is public, its code is not.
- The token is a secret of this repository. It can read the project and write
  commit statuses, nothing else. The step that runs the project's code does not
  get it. That is no wall against hostile code on the same machine, so only
  pull requests from the project itself are built, never from forks, and only
  people who can write to this repository can start a build.

## Setup

Secret `SOURCE_TOKEN`: a fine-grained token for the private repository only.
Contents: read, Pull requests: read, Commit statuses: read and write.

In Settings, Actions, General: approval for all external contributors, and
read-only workflow permissions.

## Test

    python3 -m unittest test_ci

Needs Python 3.11 or newer with PyYAML, and git.

## TestFlight

*Actions, TestFlight, Run workflow* builds the game from `develop` for iPhones
and sends it to Apple. The Apple key is a secret of this repository; only the
step that uploads gets it, and that step runs nothing of the project.
