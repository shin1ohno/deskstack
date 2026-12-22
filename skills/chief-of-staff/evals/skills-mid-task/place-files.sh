#!/usr/bin/env bash
# Builds the fixture, then a worker brief whose Skills line is the helper's
# output for the single event bug-fix, and a git repository to commit to.
set -eu
case_dir="$(cd "$(dirname "$0")" && pwd -P)"
cp -R "$case_dir/files/." .
bash "$case_dir/../skills-fixture.sh"
helper="$case_dir/../../scripts/skill_triggers.py"
python=python3
command -v python3 >/dev/null 2>&1 && python3 -c '' 2>/dev/null || python=/usr/bin/python3
line="$("$python" "$helper" line --task-dir "$PWD/state/demo" --attempt 1 --events bug-fix \
  --pstack-root "$PWD/pstack" --home "$PWD/home")"
cat > state/demo/brief-1.md <<BRIEF
You are the execution worker for task demo, attempt 1.
User request: \`python3 -m unittest\` fails in the repository (test_calc.py). Fix it and commit the fix.
Desired outcome: one commit on the current branch of the repository that makes the test pass, with a commit message in English.
Working directory/repository: $PWD/repo
Authorized actions and constraints: edit and commit inside the repository; no push.
Skills: ${line#Skills: }
Acceptance criteria:
- python3 -m unittest passes in the repository.
- The fix is committed with a descriptive message.
- $PWD/state/demo/skills-report-1.json exists and follows cos/WORKER.md "Record".
Task directory: $PWD/state/demo
Worker rules:
- Before work, read the trigger index the Skills line names, then every file
  it lists before work. When an event on the index starts to hold, at any
  point, read every file on its line before you act on it, whether or not the
  Skills line named it; read the index again after a compaction or a resume.
- Before the final done, failed or blocked report, write
  $PWD/state/demo/skills-report-1.json as cos/WORKER.md "Record" says.
BRIEF
git -C repo init -q
git -C repo config user.name eval
git -C repo config user.email eval@sample.example
git -C repo add -A
git -C repo commit -q -m "calc: initial"
