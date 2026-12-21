#!/bin/bash
# Retire one settled hc worker in the safe order (references/hc-route.md, "Cleanup"):
#   bash retire-worker.sh <task-id> <owner> <hc-session> <terminal-address>
#   bash retire-worker.sh --outside <owner> <hc-session> <terminal-address>
# Ledger worker: hc get -> tasks.py retirable --address (class retire-now or
# retire-finished for this task) -> fresh hc get (same terminal, still settled)
# -> hc kill -> wait until finished -> tasks.py placement-prune -> hc rm ->
# hc get not_found.
# Outside-ledger worker (labelled cos.ledger=outside, started by plain `hc run`):
# the same checks with class retire-outside; the fresh read also needs parent =
# the owner's terminal, cos.outcome accepted or cancelled and no
# cos.allocation/herdr.tab/cos.role label. There is no allocation to prune, so
# the order is kill -> finished -> hc rm -> not_found; no ledger record is written.
# It stops at the first failure, before `hc kill` for any refusal of the checks.
# A prune that exits non-zero, prints no JSON object or prints an `error` key
# never reaches `hc rm`: the terminal stays `finished` with its allocation
# intact, so the refusal can be fixed and the prune retried. tasks.py is the
# sibling file in this directory. placement-prune runs with COS_STATE_DIR set
# to the ledger root that retirable read from the worker's own argv.
# RETIRE_WORKER_WAIT_S bounds the wait for `finished` (default 20 seconds).
# Residual race (accepted, plan Q6): hc has no compare-and-kill, so input typed
# into the worker between the fresh read and `hc kill` is not detected.
set -u

usage() {
  echo "usage: retire-worker.sh <task-id> <owner> <hc-session> <terminal-address>" >&2
  echo "       retire-worker.sh --outside <owner> <hc-session> <terminal-address>" >&2
  exit 2
}
mode=ledger
if [ "${1:-}" = "--outside" ]; then
  mode=outside
  shift
  [ "$#" -eq 3 ] || usage
  task=; owner=$1; session=$2; address=$3
  # A literal "hc:<session>#" prefix and one terminal address after it, nothing more
  # (review N7: no glob in the session, no suffix after the address).
  prefix="hc:${session}#"
  if ! [[ "$session" =~ ^[A-Za-z0-9_.-]+$ && "${owner:0:${#prefix}}" == "$prefix" \
        && "${owner:${#prefix}}" =~ ^t[0-9a-z]+$ ]]; then
    echo "refused: --outside needs the hc owner key hc:$session#<terminal>: $owner" >&2; exit 2
  fi
else
  [ "$#" -eq 4 ] || usage
  task=$1; owner=$2; session=$3; address=$4
  case "$task" in
    ''|*[!0-9a-f]*) echo "refused: task id must be lowercase hex: $task" >&2; exit 2 ;;
  esac
fi
owner_terminal=${owner##*#}
here=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd) || exit 2
tasks_py=$here/tasks.py
wait_s=${RETIRE_WORKER_WAIT_S:-20}
case "$wait_s" in ''|*[!0-9]*) wait_s=20 ;; esac
export HC_SESSION=$session

# Prints "<state> <status> <name>" for a live or finished terminal, "not_found"
# when hc reports it absent, and "unreadable" for anything else.
read_terminal() {
  local out rc
  out=$(hc get --json "$address" 2>&1); rc=$?
  printf '%s' "$out" | python3 -c '
import json, sys
rc = int(sys.argv[1])
try:
    data = json.load(sys.stdin)
except ValueError:
    print("unreadable"); sys.exit(0)
if not isinstance(data, dict):
    print("unreadable"); sys.exit(0)
error = data.get("error")
if rc != 0 or error is not None:
    kind = error.get("kind") if isinstance(error, dict) else None
    print("not_found" if kind == "not_found" else "unreadable"); sys.exit(0)
status = data.get("status")
status = status.get("state") if isinstance(status, dict) else None
fields = [data.get("state"), status, data.get("name")]
print(" ".join(f if isinstance(f, str) and f and " " not in f else "-" for f in fields))
' "$rc"
}

before=$(read_terminal)
echo "before: $before"
read -r state status name <<< "$before"
if [ "$mode" = ledger ]; then
  task8=${task:0:8}
  name_re="^cos-([a-z][a-z0-9]*(-[a-z0-9]+)*-)?(${task}|${task8})-([1-9][0-9]{0,2})$"
  match_name() { local LC_ALL=C; [[ $1 =~ $2 ]]; }
  if ! match_name "${name:-}" "$name_re"; then
    echo "refused: terminal $address is not named cos-$task-<attempt> or cos-<slug>-$task8-<attempt>; nothing changed" >&2
    exit 1
  fi
fi
case "$state $status" in
  "live done"|"live idle"|"finished "*) ;;
  *) echo "refused: terminal $address is not settled ($state $status); nothing changed" >&2; exit 1 ;;
esac

# The retirement class, from tasks.py retirable (read-only; it also verifies the caller).
check_out=$(python3 "$tasks_py" retirable --owner "$owner" --hc-session "$session" --address "$address" 2>&1)
check_rc=$?
if [ "$check_rc" -ne 0 ]; then
  echo "refused: tasks.py retirable exited $check_rc ($check_out); nothing changed" >&2
  exit 1
fi
verdict=$(printf '%s' "$check_out" | python3 -c '
import json, re, sys
mode, task, address = sys.argv[1:4]
try:
    data = json.load(sys.stdin)
    rows = [row for row in data["terminals"] if row.get("address") == address]
except (ValueError, KeyError, TypeError):
    print("refused: retirable printed no terminal list"); sys.exit(0)
if len(rows) != 1:
    print("refused: retirable listed %d rows for %s" % (len(rows), address)); sys.exit(0)
row = rows[0]
allowed = ("retire-outside",) if mode == "outside" else ("retire-now", "retire-finished")
if row.get("class") not in allowed:
    print("refused: retirable class is %s, not %s" % (row.get("class"), " or ".join(allowed))); sys.exit(0)
if mode == "ledger" and row.get("task_id") != task:
    print("refused: retirable names task %s, not %s" % (row.get("task_id"), task)); sys.exit(0)
created, name, root = row.get("created_ms"), row.get("name"), row.get("root") or ""
if type(created) is not int or not isinstance(name, str) or not re.fullmatch(r"cos-[A-Za-z0-9._-]+", name):
    print("refused: retirable row has no terminal identity"); sys.exit(0)
if mode == "ledger" and not re.fullmatch(r"/[A-Za-z0-9_./-]+", root):
    print("refused: retirable row names no ledger root"); sys.exit(0)
print("ok %d %s %s" % (created, name, root or "-"))
' "$mode" "$task" "$address")
read -r verdict_word expected_created expected_name ledger_root <<< "$verdict"
if [ "$verdict_word" != ok ]; then
  echo "$verdict; nothing changed" >&2
  exit 1
fi
echo "retirable: ${check_out:0:400}"

# Fresh read right before hc kill: the same terminal (address, created_ms, name), still settled.
fresh=$(hc get --json "$address" 2>&1)
fresh_verdict=$(printf '%s' "$fresh" | python3 -c '
import json, sys
mode, address, created, name, owner_address = sys.argv[1:6]
try:
    data = json.load(sys.stdin)
except ValueError:
    print("refused: fresh hc get printed no JSON"); sys.exit(0)
if not isinstance(data, dict) or data.get("error") is not None or data.get("address") != address:
    print("refused: fresh hc get does not show " + address); sys.exit(0)
if data.get("created_ms") != int(created) or data.get("name") != name or data.get("keep") is True:
    print("refused: terminal %s was replaced since retirable read it" % address); sys.exit(0)
status = data.get("status")
status = status.get("state") if isinstance(status, dict) else status
if not (data.get("state") == "finished" or (data.get("state") == "live" and status in ("done", "idle"))):
    print("refused: terminal %s is %s %s now" % (address, data.get("state"), status)); sys.exit(0)
labels = data.get("labels") if isinstance(data.get("labels"), dict) else {}
if mode == "outside":
    if labels.get("cos.ledger") != "outside":
        print("refused: terminal is not labelled cos.ledger=outside"); sys.exit(0)
    if data.get("parent") != owner_address:
        print("refused: terminal parent %s is not the owner %s" % (data.get("parent"), owner_address)); sys.exit(0)
    if labels.get("cos.outcome") not in ("accepted", "cancelled"):
        print("refused: label cos.outcome is not accepted or cancelled"); sys.exit(0)
    if any(key in labels for key in ("cos.allocation", "herdr.tab", "cos.role")):
        print("refused: an allocation, tab or role label means a ledger placement"); sys.exit(0)
print("ok %s %s" % (data.get("state"), labels.get("cos.task", "-")))
' "$mode" "$address" "$expected_created" "$expected_name" "$owner_terminal")
read -r fresh_word state outside_task <<< "$fresh_verdict"
if [ "$fresh_word" != ok ]; then
  echo "$fresh_verdict; nothing changed" >&2
  exit 1
fi

if [ "$state" != finished ]; then
  hc kill "$address" > /dev/null 2>&1 || echo "hc kill exited non-zero; checking state" >&2
  end=$((SECONDS + wait_s))
  while :; do
    read -r state _ <<< "$(read_terminal)"
    [ "$state" = finished ] && break
    [ "$SECONDS" -ge "$end" ] && break
    sleep 1
  done
  echo "after kill: $state"
  if [ "$state" != finished ]; then
    echo "stopped: $address did not reach finished within ${wait_s}s; not pruned, not removed" >&2
    exit 1
  fi
fi

if [ "$mode" = ledger ]; then
  # Keep the prune exit status: never join this with `;` or a pipe.
  prune_out=$(COS_STATE_DIR=$ledger_root python3 "$tasks_py" placement-prune "$task" --owner "$owner" --hc-session "$session" 2>&1)
  prune_rc=$?
  echo "placement-prune (exit $prune_rc): $prune_out"
  if [ "$prune_rc" -ne 0 ]; then
    echo "stopped: placement-prune exited $prune_rc; $address left finished, not removed" >&2
    exit 1
  fi
  if ! printf '%s' "$prune_out" | python3 -c '
import json, sys
data = json.load(sys.stdin)
sys.exit(0 if isinstance(data, dict) and "error" not in data else 1)
' 2>/dev/null; then
    echo "stopped: placement-prune returned an error or no JSON object; $address left finished, not removed" >&2
    exit 1
  fi
fi

if ! hc rm "$address"; then
  echo "stopped: hc rm $address exited non-zero" >&2
  exit 1
fi
after=$(read_terminal)
echo "after rm: $after"
if [ "$after" != not_found ]; then
  echo "stopped: hc get $address does not report not_found after hc rm" >&2
  exit 1
fi
if [ "$mode" = outside ]; then
  echo "retired-outside: $address name=$expected_name task=$outside_task owner=$owner (no ledger record)"
else
  echo "retired: $address (task $task)"
fi
