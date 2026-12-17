#!/usr/bin/env python3
"""temper audit: read compact run records and bundles, report the success-target measures.

Usage:
  temper_audit.py [--run <run id> ... | --since <date> | file ...] [--json] [--gh <command>] [--no-gh] [--repo <dir> ...]

Which runs (records RC8.1): with no arguments, every local compact record
(`.temper/runs/*/run.jsonl` at the main checkout root). `--run <run id>`
(repeatable) picks local records by id; `--since <date>` (YYYY-MM-DD or
YYYYMMDD) picks local records whose run id date is on or after it. File
arguments are compact records (run.jsonl) or export bundles (several records
joined into one file); both are read the same way, one run per `run` header
line. Run ids and `--since` can't be combined, and neither combines with files.
With no arguments or `--since`, runs with no compact record yet (still running,
or stopped and waiting to resume) are skipped and named in a note.

Stage times (RC8.2): each run's timeline is split into segments, each ending
at a completion and belonging to that completion's stage (design, build,
review, checks, paused, waiting on you, wrap-up and other); per stage, wall
time and agent time (recorded dispatch durations), and build minutes per run,
grouped by gear with totals and medians.

For each run that has a PR number, the merge commit is resolved
with `gh pr view` when `gh` is available and added as `merged`; when it is not,
the PR number is reported and the audit continues. A run belongs to a repo when
its merge-base (or `merged`) commit exists there; `gh` is only asked, and Q1 only
counted, for runs a given repo (`--repo <dir>`, repeatable; default for `gh`: the
current directory) confirms. Q1 is partial: commits carrying `Fixes-Run: <run id>`
within 30 days of the merge, per repo; fixes made by other means need the hand
check the target describes. Runs that cannot be confirmed are "not checked", never 0.
A figure no selected run recorded reads "not recorded", never 0.

Nothing is uploaded, written, or changed. Python 3 standard library only
(records RC6, RC7, RC8; docs/design/success-targets.md).
"""

import datetime
import json
import math
import os
import re
import statistics
import subprocess
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from temper_record import NOT_RUN_MARK, SECOND_FAMILY, TIMELINE_CAP, RecordError, is_not_run, runs_dir  # noqa: E402


class AuditError(Exception):
    """An audit failure whose message names the fix."""


def read_runs(path):
    """Return (runs, warnings) from a record or bundle. A run is a list of compact lines."""
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            raw = fh.readlines()
    except OSError as exc:
        raise AuditError("cannot read %s (%s); check the path, or run `temper_record.py compact <run id>` first" % (path, exc))
    runs, warnings, bad, orphan = [], [], 0, 0
    anon = False
    for line in raw:
        if not line.strip():
            continue
        try:
            obj = json.loads(line)
        except ValueError:
            bad += 1
            continue
        if not isinstance(obj, dict):
            bad += 1
        elif obj.get("k") == "bundle":
            anon = bool(obj.get("salt"))  # a salted bundle has hashed run ids and paths
            for n in (obj.get("notes") if isinstance(obj.get("notes"), list) else []):
                warnings.append("%s: bundle note: %s" % (path, n))
        elif obj.get("k") == "run":
            if anon:
                obj = dict(obj, _anon=True)
            runs.append([obj])
        elif runs:
            runs[-1].append(obj)
        else:
            orphan += 1
    if bad:
        warnings.append("%s: %d unreadable line(s) skipped" % (path, bad))
    if orphan:
        warnings.append("%s: %d line(s) before any run header skipped" % (path, orphan))
    if not runs:
        warnings.append("%s: no run header lines; is it a compact record or an export bundle?" % path)
    return runs, warnings


# finding outcomes the specs define. FIX_OUTCOMES mean the review asked for a
# fix; the rest are known non-fix outcomes. Anything else (missing, or scrubbed
# to "x" in a stripped bundle) is unknown: counted and reported separately, and
# a task whose first review has only unknown outcomes is left out of the pass rate.
FIX_OUTCOMES = ("fix", "fix-ruling")
KNOWN_NON_FIX = ("advisory", "alert", "defer", "fork", "stop", "resolved", "unverified")
WINDOW_SECONDS = 30 * 24 * 3600
FORGE_Q1_BASELINE = 0.37
MIN_JUDGED_RUNS = 10


def clean_text(v, limit=120):
    """Untrusted text made safe to print: control and escape characters removed, length clipped."""
    text = "".join(c for c in str(v) if c.isprintable() and not (0x80 <= ord(c) <= 0x9f))
    return text if len(text) <= limit else text[:limit - 3] + "..."


IDENTITY_NOTE = ("Repo identity is the merge-base commit existing in a repo; it cannot tell a fork "
                 "from its upstream, so confirm which repo a run belongs to yourself.")

SHA_RE = re.compile(r"[0-9a-f]{7,40}")
RUN_ID_RE = re.compile(r"[0-9]{8}-[a-z0-9]+(?:-[a-z0-9]+)*-[0-9a-f]{4}")


def _clean_pr(v):
    """A PR number from untrusted record data: an int, or an all-digit string; else None."""
    if isinstance(v, bool):
        return None
    if isinstance(v, int) and v >= 1:
        return v
    if isinstance(v, str) and v.isascii() and v.isdigit() and int(v) >= 1:
        return int(v)
    return None


# No time, count or token figure in a record comes near this; a larger one (or a
# JSON number too big for a float, which parses as inf) is corrupt or hostile.
MAX_FIGURE = 1e12


def _num(v):
    """A figure from untrusted record data: a finite number of sane size, else None
    (so it reads as not recorded, never a crash)."""
    if not isinstance(v, (int, float)) or isinstance(v, bool):
        return None
    try:
        ok = math.isfinite(v) and abs(v) <= MAX_FIGURE
    except OverflowError:  # an int too large to compare as a float
        return None
    return v if ok else None


# Stage times (RC8.2). A timeline entry is [t, code, ...] (temper_record.timeline_line):
# a dispatch is [t, "d", role, task, duration?]; a gate, spec gate or stop is
# [t, "g"|"gs"|"s", wait?]. Times are seconds from the run start. A second-family
# reviewer recorded "not run" that started and then failed is marked
# [t, "d", "second-family", task, duration, "nr"]: it ends a review segment but is
# never an agent lap (RC8.2).
STAGES = ("design", "build", "review", "checks", "paused", "waiting", "other")
STAGE_LABELS = {"design": "design", "build": "build", "review": "review", "checks": "checks",
                "paused": "paused", "waiting": "waiting on you", "other": "wrap-up and other"}
BUILD_ROLES = ("builder", "fixer")
REVIEW_ROLES = ("reviewer", "second-family", "gap-finder")
CHECK_CODES = ("a", "tp", "c", "f", "rs")  # acceptance, tamper, commit, finish; run.start after approval
SPEC_GATE = "gs"
WAIT_CODES = ("g", SPEC_GATE, "s")
MEDIAN_LEFT_OUT = ("abandoned", "unfinished")
NOT_RECORDED = "not recorded"


def read_timeline(lines):
    """(entries, state) from a run's compact lines. state is "ok", "missing" (no
    timeline line: compacted before timelines) or "cut" (past the completion cap);
    entries is None unless state is "ok". Malformed entries are skipped."""
    tl = next((l for l in lines if l.get("k") == "tl"), None)
    if tl is None or not isinstance(tl.get("c"), list):
        return None, "missing"
    if (_num(tl.get("cut")) or 0) > 0:
        return None, "cut"
    entries = []
    for e in tl["c"]:
        if isinstance(e, list) and len(e) >= 2 and _num(e[0]) is not None and e[0] >= 0 and isinstance(e[1], str):
            if _never_started(e):
                continue  # not a completion (RC5.4); records from before the not-run mark wrote these
            entries.append(e)
    return entries, "ok"


def _never_started(e):
    """A second-family timeline dispatch with a duration of 0 and no not-run mark:
    a reviewer that never started, recorded before never-started ones were left
    out of the timeline."""
    if e[1] != "d" or len(e) < 5 or e[2] != SECOND_FAMILY or _not_run_entry(e):
        return False
    return _num(e[4]) == 0


def _not_run_entry(e):
    return e[1] == "d" and len(e) > 5 and e[5] == NOT_RUN_MARK


def _ms(v):
    return int(round(v * 1000))


def stage_times(entries):
    """Split a timeline into stage segments (RC8.2). Each segment runs from the
    previous completion (or the run start) to the next and belongs to the stage of
    the completion that ends it, so the stage walls add up to the run's wall time.
    Times are summed in whole milliseconds so the sum is exact."""
    approval = next((i for i, e in enumerate(entries) if e[1] == SPEC_GATE), None)
    if approval is None:  # gear 1: no spec gate; the user's go is the run.start
        approval = next((i for i, e in enumerate(entries) if e[1] == "rs"), -1)
    wall = {s: 0 for s in STAGES}
    agent = {s: 0 for s in STAGES}
    count = {s: 0 for s in STAGES}
    timed = {s: 0 for s in STAGES}
    prev = 0
    for i, e in enumerate(entries):
        code = e[1]
        end = max(prev, _ms(e[0]))  # out-of-order stamps make an empty segment, never a negative one
        seg = end - prev
        prev = end
        if code in WAIT_CODES and len(e) > 2:
            w = _num(e[2])
            if w is not None and w > 0:
                take = min(_ms(w), seg)
                wall["waiting"] += take
                seg -= take
        if i <= approval or code == SPEC_GATE:
            stage = "design"
        elif code == "d":
            role = e[2] if len(e) > 2 else None
            stage = "build" if role in BUILD_ROLES else "review" if role in REVIEW_ROLES else "other"
        elif code in CHECK_CODES:
            stage = "checks"
        elif code == "r":
            stage = "paused"
        else:  # the rest of a stop or a non-spec gate, run.end, unknown codes
            stage = "other"
        wall[stage] += seg
        if code == "d" and not _not_run_entry(e):  # a not-run reviewer is never an agent lap
            count[stage] += 1
            d = _num(e[4]) if len(e) > 4 else None
            if d is not None and d >= 0:
                timed[stage] += 1
                agent[stage] += _ms(d)
    stages = {}
    for s in STAGES:
        stages[s] = {"wall": wall[s] / 1000.0, "dispatches": count[s], "timed": timed[s],
                     "agent": agent[s] / 1000.0 if timed[s] or not count[s] else NOT_RECORDED}
    build = prev - wall["design"] - wall["paused"] - wall["waiting"]
    return {"wall": prev / 1000.0, "build_minutes": round(build / 60000.0, 2), "stages": stages}


def _median(values):
    return statistics.median(values) if values else None


def stage_summary(all_facts):
    """Stage times grouped by gear (RC8.2): totals over every run with a timeline,
    medians over the runs that were not abandoned or left unfinished. Spikes are
    left out; runs without a usable timeline are listed as not recorded."""
    groups, not_recorded, spikes = {}, [], 0
    for f in all_facts:
        if f.get("cls") == "spike":
            spikes += 1
            continue
        if f.get("stage_times") is None:
            not_recorded.append(f)
            continue
        groups.setdefault(str(f.get("gear")) if f.get("gear") is not None else "unknown", []).append(f)
    by_gear = {}
    for gear, runs in sorted(groups.items()):
        med = [f for f in runs if f.get("outcome") not in MEDIAN_LEFT_OUT]
        st = [f["stage_times"] for f in runs]
        mst = [f["stage_times"] for f in med]
        stages = {}
        for s in STAGES:
            n_disp = sum(x["stages"][s]["dispatches"] for x in st)
            n_timed = sum(x["stages"][s]["timed"] for x in st)
            agents = [x["stages"][s]["agent"] for x in st if x["stages"][s]["timed"]]
            stages[s] = {
                "label": STAGE_LABELS[s],
                "wall": round(sum(x["stages"][s]["wall"] for x in st), 3),
                "median_wall": _median([x["stages"][s]["wall"] for x in mst]),
                "agent": (round(sum(agents), 3) if n_timed else 0 if not n_disp else NOT_RECORDED),
                "median_agent": _median([x["stages"][s]["agent"] for x in mst if x["stages"][s]["timed"]]),
                "dispatches": n_disp,
                "timed": n_timed,
            }
        by_gear[gear] = {
            "runs": len(runs),
            "median_runs": len(med),
            "left_out_of_medians": len(runs) - len(med),
            "wall": round(sum(x["wall"] for x in st), 3),
            "median_wall": _median([x["wall"] for x in mst]),
            "build_minutes": round(sum(x["build_minutes"] for x in st), 2),
            "median_build_minutes": _median([x["build_minutes"] for x in mst]),
            "stages": stages,
        }
    return {"by_gear": by_gear, "not_recorded_runs": [f.get("run") for f in not_recorded],
            "spikes_left_out": spikes}


def run_facts(lines):
    """Per-run measures from one run's compact lines."""
    head = lines[0]
    tasks = [l for l in lines if l.get("k") == "t"]
    findings = [l for l in lines if l.get("k") == "f"]
    events = [l for l in lines if l.get("k") == "e"]
    attempt_total = repeated = 0.0
    reviewed = passed = unknown_findings = unknown_tasks = 0
    retries = verdict_retries = 0
    dispatches = timed = 0
    tokens_recorded = False
    for t in tasks:
        retries += _num(t.get("retry")) or 0  # acceptance re-runs
        verdict_retries += _num(t.get("vretry")) or 0  # reviewer dispatches with outcome invalid-verdict
        seen = {}
        has_review = False
        attempts = [a for a in (t.get("a") if isinstance(t.get("a"), list) else []) if isinstance(a, dict)]
        # a second-family reviewer recorded "not run" is never a lap: out of the counts, S3 and S7 (RC8.2)
        not_run = len([a for a in attempts if is_not_run(a.get("r"), a.get("y"))])
        attempts = [a for a in attempts if not is_not_run(a.get("r"), a.get("y"))]
        # a record past the attempt cap counts its not-run laps over every attempt (nr_n);
        # older records have only the kept attempts to go by
        if t.get("a_n") is not None and _num(t.get("nr_n")) is not None:
            not_run = max(not_run, _num(t.get("nr_n")))
        # attempts past the record's cap are counted (a_n) but have no duration here
        dispatches += max(len(attempts), (_num(t.get("a_n")) or 0) - not_run)
        for a in attempts:
            role = a.get("r", "?")
            seen[role] = seen.get(role, 0) + 1
            if _num(a.get("i")) is not None:
                tokens_recorded = True
            if role == "reviewer":
                has_review = True
            d = _num(a.get("d"))
            if d is None:
                continue  # no recorded duration: left out of S3 and S7, never counted as 0
            timed += 1
            n = _num(a.get("n")) or seen[role]
            attempt_total += d
            if n > 1:
                repeated += d
        if t.get("task") and has_review:
            first = [f for f in findings if f.get("task") == t.get("task") and (f.get("round") or 1) == 1]
            unknown = [f for f in first if f.get("out") not in FIX_OUTCOMES + KNOWN_NON_FIX]
            unknown_findings += len(unknown)
            if any(f.get("out") in FIX_OUTCOMES for f in first):
                reviewed += 1
            elif unknown:
                unknown_tasks += 1  # cannot tell whether it passed: excluded
            else:
                reviewed += 1
                passed += 1
    stops_n = len([e for e in events if e.get("ev") == "stop"])
    stops = _num(head.get("stops"))
    machine = _num(head.get("machine"))
    n_tasks = _num(head.get("tasks")) or len([t for t in tasks if t.get("task")])
    if (_num(head.get("tin")) or 0) > 0:
        tokens_recorded = True
    timeline, timeline_state = read_timeline(lines)
    return {
        "run": head.get("run"),
        "outcome": head.get("out"),
        "pr": _clean_pr(head.get("pr")),
        "pr_rejected": head.get("pr") if head.get("pr") is not None and _clean_pr(head.get("pr")) is None else None,
        "merged": head.get("merged"),
        "gear": head.get("gear"),
        "harness": head.get("harness"),
        "tasks": n_tasks,
        "stops": stops if stops is not None else stops_n,
        "machine": machine if machine is not None else attempt_total,
        "attempt_seconds": attempt_total,
        "repeated_seconds": repeated,
        "dispatches": dispatches,
        "timed_dispatches": timed,
        "cls": head.get("cls"),
        "timeline": timeline_state,
        "stage_times": stage_times(timeline) if timeline is not None else None,
        "anon": bool(head.get("_anon")),
        "mb": head.get("mb"),
        "unknown_outcome_findings": unknown_findings,
        "unknown_outcome_tasks": unknown_tasks,
        "reviewed_tasks": reviewed,
        "first_review_passed": passed,
        "acceptance_retries": retries,
        "verdict_retries": verdict_retries,
        "cold_resumes": _num(head.get("resumes_cold")) or 0,
        "deferrals": _num(head.get("deferrals")) or 0,
        "tokens_recorded": tokens_recorded,
        "tokens_in": _num(head.get("tin")) or 0,
        "tokens_out": _num(head.get("tout")) or 0,
        "findings": len(findings),
        "dropped": head.get("dropped"),
        "gap_findings": _num(head.get("gap_findings")) or 0,
        "gapfinders": _num(head.get("gapfinders")) or 0,
        "grills": _num(head.get("grills")) or 0,
        "grill_questions": _num(head.get("grill_q")) or 0,
        "explains": _num(head.get("explains")) or 0,
    }


def resolve_merge(pr, gh="gh", cwd=None):
    """Return (merge commit sha or None, merged-at or None, note). Never raises."""
    try:
        res = subprocess.run([gh, "pr", "view", str(pr), "--json", "mergeCommit,mergedAt"],
                             cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                             universal_newlines=True, timeout=60)
    except (OSError, subprocess.SubprocessError) as exc:
        return None, None, "PR #%s: `%s` is not available (%s); install it and run `gh auth login`, or pass --gh <command>" % (pr, gh, exc.__class__.__name__)
    if res.returncode != 0:
        why = (res.stderr or "").strip().splitlines()[:1]
        return None, None, "PR #%s: `%s pr view` failed (%s); run `gh auth status`, or pass --repo <the repo dir>" % (pr, gh, why[0] if why else "exit %d" % res.returncode)
    try:
        data = json.loads(res.stdout)
        oid = (data.get("mergeCommit") or {}).get("oid")
        at = data.get("mergedAt")
        if oid is not None and not (isinstance(oid, str) and SHA_RE.fullmatch(oid)):
            raise TypeError("mergeCommit.oid is not a sha")
        if at is not None and not isinstance(at, str):
            raise TypeError("mergedAt is not a string")
    except (ValueError, AttributeError, TypeError):
        return None, None, "PR #%s: unreadable `gh` output (unexpected pr view fields); upgrade gh" % pr
    if not oid:
        return None, None, "PR #%s: not merged yet" % pr
    return oid, at, None


# User git config must not change what git prints here (color, signatures, grep flavour).
GIT_SAFE_CONFIG = ("-c", "color.ui=never", "-c", "log.showSignature=false", "-c", "grep.patternType=basic",
                   "-c", "log.decorate=false")


def _git(repo, *args):
    try:
        res = subprocess.run(["git", *GIT_SAFE_CONFIG, *args], cwd=repo, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                             universal_newlines=True)
    except OSError:
        return None
    return res.stdout if res.returncode == 0 else None


def _has_commit(repo, sha):
    if not isinstance(sha, str) or not SHA_RE.fullmatch(sha):
        return False
    return _git(repo, "rev-parse", "--verify", "--quiet", "--end-of-options", sha + "^{commit}") is not None


def find_repo(facts, repos):
    """The first repo in which the run's merge-base or merged commit exists, else None."""
    for repo in repos:
        if _has_commit(repo, facts.get("mb")) or _has_commit(repo, facts.get("merged")):
            return repo
    return None


def _merge_time(repo, sha, merged_at):
    if isinstance(merged_at, str) and merged_at:
        try:
            return datetime.datetime.fromisoformat(merged_at.replace("Z", "+00:00")).timestamp()
        except ValueError:
            pass
    if not isinstance(sha, str) or not SHA_RE.fullmatch(sha):
        return None
    out = _git(repo, "show", "--no-color", "--no-show-signature", "-s", "--format=%ct", "--end-of-options", sha)
    try:
        return float(out.strip()) if out else None
    except ValueError:
        return None


def escaped_fixes(run_id, repo, merge_time):
    """Commits in `repo` with a `Fixes-Run: <run id>` trailer within 30 days after the merge.
    Returns the count, or None when git cannot answer."""
    if not isinstance(run_id, str) or not RUN_ID_RE.fullmatch(run_id):
        return None
    out = _git(repo, "log", "--no-color", "--no-show-signature", "--basic-regexp", "--all", "--format=%H %ct", "--grep=^Fixes-Run: %s$" % re.escape(run_id))
    if out is None:
        return None
    n = 0
    for line in out.splitlines():
        parts = line.split()
        if len(parts) == 2 and merge_time < float(parts[1]) <= merge_time + WINDOW_SECONDS:
            n += 1
    return n


def _ratio(a, b):
    return round(a / b, 4) if b else None


def _measured(runs, recorded, value):
    """None (n/a) with no runs to measure; "not recorded" when no figure was recorded, never 0."""
    if not runs:
        return None
    return value if recorded else NOT_RECORDED


def summarize(all_facts):
    facts = [f for f in all_facts if str(f.get("gear")) == "3"]
    n = len(facts)
    tasks = sum(f["tasks"] for f in facts)
    attempts = sum(f["attempt_seconds"] for f in facts)  # recorded durations only
    dispatches = sum(f["dispatches"] for f in facts)
    timed = sum(f["timed_dispatches"] for f in facts)
    token_runs = [f for f in facts if f["tokens_recorded"]]
    token_tasks = sum(f["tasks"] for f in token_runs)
    reviewed = sum(f["reviewed_tasks"] for f in facts)
    harnesses = sorted({str(f["harness"]) for f in facts if f.get("harness")})
    judged = n >= MIN_JUDGED_RUNS and len(harnesses) >= 2
    na = len(all_facts)
    return {
        "runs": na,
        "gear3_runs": n,
        "gear3_harnesses": harnesses,
        "judged": judged,
        "caveat": ("S/Q measures cover gear-3 runs only. Judging needs at least %d gear-3 runs across at least 2 repos "
                   "and both harnesses; this audit has %d gear-3 run(s) on %s. %s"
                   % (MIN_JUDGED_RUNS, n, ", ".join(harnesses) or "no harness",
                      "Repo count is not in the records; check it yourself." if judged else "Reported, not judged.")),
        "tasks": tasks,
        "stops_per_run": _ratio(sum(f["stops"] for f in facts), n),
        "repeated_work_share": _measured(n, timed, _ratio(sum(f["repeated_seconds"] for f in facts), attempts)),
        "first_review_pass_rate": _ratio(sum(f["first_review_passed"] for f in facts), reviewed),
        "first_review_tasks_counted": reviewed,
        "unknown_outcome_findings": sum(f["unknown_outcome_findings"] for f in facts),
        "unknown_outcome_tasks_excluded": sum(f["unknown_outcome_tasks"] for f in facts),
        # S3 and S7 count only dispatches with a recorded duration ("from N of M dispatches")
        "machine_minutes_per_task": _measured(n, timed, _ratio(attempts / 60.0, tasks)),
        "dispatches": dispatches,
        "timed_dispatches": timed,
        # S8 counts only runs whose dispatches recorded a token figure
        "input_tokens_per_task": _measured(n, len(token_runs), _ratio(sum(f["tokens_in"] for f in token_runs), token_tasks)),
        "token_runs": len(token_runs),
        "acceptance_retries": sum(f["acceptance_retries"] for f in facts),
        "verdict_retries": sum(f["verdict_retries"] for f in facts),
        # Deprecated alias of acceptance_retries, kept while tests.test_audit asserts the old key.
        "validation_retries": sum(f["acceptance_retries"] for f in facts),
        "cold_resumes": sum(f["cold_resumes"] for f in facts),
        "deferrals": sum(f["deferrals"] for f in facts),
        "merged_runs": len([f for f in all_facts if f.get("merged")]),
        "gap_findings_per_run": _ratio(sum(f["gap_findings"] for f in all_facts), na),
        "runs_with_grill": sum(1 for f in all_facts if f["grills"]),
        "runs_with_explain": sum(1 for f in all_facts if f["explains"]),
        "grill_questions": sum(f["grill_questions"] for f in all_facts),
    }


def audit(paths, gh="gh", use_gh=True, repo=None, local_paths=(), notes=()):
    """`repo` is a directory or a list of directories (the repos Q1 is checked in).
    Files in `local_paths` are this checkout's own records and are trusted to belong
    to the first repo (or the current directory); bundles must be confirmed.
    `notes` are carried into the result first (for example, runs the selection skipped)."""
    local_paths = set(local_paths)
    repos = [repo] if isinstance(repo, str) else list(repo or [])
    gh_repos = repos or [os.getcwd()]
    facts, notes = [], list(notes)
    for path in paths:
        runs, warns = read_runs(path)
        notes.extend(warns)
        for lines in runs:
            f = run_facts(lines)
            merged, merged_at = f["merged"], None
            if isinstance(merged, str) and merged not in ("none", "unknown") and not SHA_RE.fullmatch(merged):
                notes.append("run %s: ignored a `merged` value that is not a commit sha; re-export the bundle" % f["run"])
                merged = "unknown"
            if merged not in ("none", "unknown") and not isinstance(merged, str):
                merged = "unknown"
            f["merged"] = merged if merged not in ("none", "unknown") else None
            if path in local_paths:
                f["repo"] = gh_repos[0]
            else:
                f["repo"] = find_repo(f, gh_repos) if (f["mb"] or f["merged"]) else None
            if f["pr_rejected"] is not None:
                notes.append("run %s: ignored a `pr` value that is not a PR number; fix or re-export the record" % f["run"])
            if merged == "none":
                pass  # export found the PR unmerged; don't ask gh again
            elif merged not in ("unknown",) and f["merged"]:
                pass
            elif f["pr"] is not None:
                if not use_gh:
                    notes.append("PR #%s: merge commit not resolved (--no-gh)" % f["pr"])
                elif f["repo"] is None:
                    notes.append("PR #%s: merge unknown for foreign run %s (no --repo or current directory contains its merge-base); pass --repo <dir>" % (f["pr"], f["run"]))
                else:
                    oid, merged_at, note = resolve_merge(f["pr"], gh=gh, cwd=f["repo"])
                    f["merged"] = oid
                    if note:
                        notes.append(note)
            f["merged_at"] = merged_at
            facts.append(f)
    q1 = q1_report(facts, repos, notes)
    summary = summarize(facts)
    summary["stage_times"] = stage_summary(facts)
    for f in facts:
        if f.get("cls") == "spike" or f.get("stage_times") is not None:
            continue
        if f.get("timeline") == "cut":
            notes.append("run %s: stage times not recorded: its timeline was cut at the %s-completion cap"
                         % (f["run"], "{:,}".format(TIMELINE_CAP)))
        else:
            notes.append("run %s: stage times not recorded: its record has no timeline (compacted before stage timing)" % f["run"])
    summary["q1"] = q1
    summary["escaped_fixes_per_merge"] = q1["pooled_per_merge"]
    q1["identity_note"] = IDENTITY_NOTE
    return {"runs": facts, "summary": summary, "notes": [clean_text(n, 300) for n in notes]}


def q1_report(facts, repos, notes):
    """Escaped fixes (success target Q1), partial: Fixes-Run trailers within 30 days of the merge."""
    rep = {"label": "partial: Fixes-Run trailers only, 30 days from merge; hand check required",
           "forge_baseline_per_merge": FORGE_Q1_BASELINE, "per_repo": {}, "not_checked": 0,
           "pooled_per_merge": None}
    merged = [f for f in facts if f.get("merged")]
    if not repos:
        rep["not_checked"] = len(merged)
        if merged:
            notes.append("Q1 not checked for %d merged run(s): pass --repo <the repo dir> (repeatable)" % len(merged))
        return rep
    total_fixes = total_merges = 0
    for f in merged:
        repo = next((r for r in repos if f.get("repo") == r), None)
        why = None
        if f.get("anon"):
            why = "run ids are hashed in this stripped bundle"
        elif repo is None:
            why = "its commits are not in any --repo"
        else:
            mt = _merge_time(repo, f["merged"], f.get("merged_at"))
            if mt is None:
                why = "merge time unreadable in %s; fetch the merge commit (git fetch)" % repo
            else:
                n = escaped_fixes(f["run"], repo, mt)
                if n is None:
                    why = "`git log` failed in %s; check the directory is a git repo" % repo
        if why:
            rep["not_checked"] += 1
            notes.append("Q1 not checked for run %s: %s" % (f["run"], why))
            continue
        d = rep["per_repo"].setdefault(repo, {"merges": 0, "fixes": 0})
        d["merges"] += 1
        d["fixes"] += n
        total_merges += 1
        total_fixes += n
    for d in rep["per_repo"].values():
        d["per_merge"] = _ratio(d["fixes"], d["merges"])
    rep["pooled_per_merge"] = _ratio(total_fixes, total_merges)
    return rep


def _fmt(v):
    return "n/a" if v is None else str(v)


def _mins(seconds):
    """Seconds as minutes, for reading."""
    if seconds is None:
        return "n/a"
    if isinstance(seconds, str):
        return seconds
    return "%.1f min" % (seconds / 60.0)


def _from(timed, total):
    return " (from %d of %d dispatches)" % (timed, total) if total and timed < total else ""


def _agent(st):
    if not st["dispatches"]:
        return "no dispatches"
    if not st["timed"]:
        return NOT_RECORDED
    return _mins(st["agent"]) + _from(st["timed"], st["dispatches"])


def render_stage_times(sts):
    out = []
    if not sts["by_gear"]:
        out.append("Stage times: not recorded (no selected run has a timeline)")
    for gear, g in sorted(sts["by_gear"].items()):
        out.append("Stage times, gear %s: %d run(s) with a timeline; medians over %d (%d abandoned or unfinished left out)"
                   % (clean_text(gear, 20), g["runs"], g["median_runs"], g["left_out_of_medians"]))
        out.append("  run wall time: total %s, median %s" % (_mins(g["wall"]), _mins(g["median_wall"])))
        out.append("  build minutes per run (wall - design - paused - waiting on you): total %s, median %s"
                   % (g["build_minutes"], _fmt(g["median_build_minutes"])))
        for s in STAGES:
            st = g["stages"][s]
            out.append("  %s: wall %s (median %s); agent %s" % (STAGE_LABELS[s], _mins(st["wall"]),
                                                               _mins(st["median_wall"]), _agent(st)))
    if sts["not_recorded_runs"]:
        out.append("  stage times not recorded for %d run(s) (see notes)" % len(sts["not_recorded_runs"]))
    if sts["spikes_left_out"]:
        out.append("  %d spike run(s) left out" % sts["spikes_left_out"])
    return out


def render(result):
    s = result["summary"]
    out = ["Audit of %d run(s); S/Q measures use the %d gear-3 run(s), %d task(s)" % (s["runs"], s["gear3_runs"], s["tasks"]),
           "  " + clean_text(s["caveat"], 400)]
    out.extend(render_stage_times(s["stage_times"]))
    out.append("Measures:")
    rows = (
        ("stops per run (S1)", "stops_per_run"),
        ("repeated-work share (S3)", "repeated_work_share"),
        ("first-review pass rate (S6)", "first_review_pass_rate"),
        ("machine minutes per task (S7)", "machine_minutes_per_task"),
        ("input tokens per task (S8)", "input_tokens_per_task"),
        ("acceptance retries (S5)", "acceptance_retries"),
        ("verdict retries (S5)", "verdict_retries"),
        ("cold resumes (S4)", "cold_resumes"),
        ("deferrals (Q3)", "deferrals"),
        ("merged runs", "merged_runs"),
        ("gap-finder findings per run", "gap_findings_per_run"),
        ("runs with grill / explain", None),
    )
    for label, key in rows:
        if key is None:
            out.append("  %s: %s / %s" % (label, s["runs_with_grill"], s["runs_with_explain"]))
            continue
        out.append("  %s: %s" % (label, _fmt(s[key])))
        if key in ("repeated_work_share", "machine_minutes_per_task") and s["dispatches"]:
            out[-1] += " (from %d of %d dispatches)" % (s["timed_dispatches"], s["dispatches"])
        if key == "first_review_pass_rate":
            out.append("    (%d task(s) counted; %d finding(s) with unknown or scrubbed outcome, %d task(s) excluded)"
                       % (s["first_review_tasks_counted"], s["unknown_outcome_findings"], s["unknown_outcome_tasks_excluded"]))
    q = s["q1"]
    out.append("  escaped fixes per merge (Q1), %s; forge baseline %s per merge:" % (q["label"], q["forge_baseline_per_merge"]))
    out.append("    pooled: %s (%d merged run(s) not checked)" % (_fmt(q["pooled_per_merge"]), q["not_checked"]))
    for repo, d in sorted(q["per_repo"].items()):
        out.append("    %s: %s per merge (%d fix(es) / %d merge(s))" % (clean_text(repo), _fmt(d["per_merge"]), d["fixes"], d["merges"]))
    out.append("    note: " + q["identity_note"])
    out.append("Runs:")
    for f in result["runs"]:
        pr = "PR #%s" % f["pr"] if f["pr"] is not None else "no PR"
        merged = (" merged=%s" % f["merged"]) if f["merged"] else ""
        st = f.get("stage_times")
        build = ("build min=%s" % st["build_minutes"]) if st else "stage times " + NOT_RECORDED
        out.append("  %s: %s, %s%s, stops=%s, tasks=%s, %s" % tuple(clean_text(x) for x in (
            f["run"], f["outcome"], pr, merged, f["stops"], f["tasks"], build)))
    for n in result["notes"]:
        out.append("note: " + clean_text(n, 300))
    return "\n".join(out) + "\n"


SINCE_RE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}|[0-9]{8}")
NOT_COMPACTED_FIX = "run `temper_record.py compact %s`, or finish or abandon the run first"


def since_key(value):
    """`--since` as YYYYMMDD; YYYY-MM-DD and YYYYMMDD are accepted."""
    if not isinstance(value, str) or not SINCE_RE.fullmatch(value):
        raise AuditError("--since %r is not a date; use YYYY-MM-DD or YYYYMMDD" % clean_text(value, 40))
    key = value.replace("-", "")
    try:
        datetime.datetime.strptime(key, "%Y%m%d")
    except ValueError:
        raise AuditError("--since %r is not a real date; use YYYY-MM-DD or YYYYMMDD" % clean_text(value, 40))
    return key


def select_local(run_ids=(), since=None, cwd=None):
    """(paths, notes): the local compact records the selection picks (RC8.1).
    A named run id that is unknown or not compacted, a bad date, or a selection
    that matches no compacted run raises AuditError naming the fix."""
    try:
        base = runs_dir(cwd)
    except RecordError as exc:
        raise AuditError("%s; or pass record or bundle files" % exc)
    if run_ids:
        paths = []
        for rid in dict.fromkeys(run_ids):
            if not RUN_ID_RE.fullmatch(rid):
                raise AuditError("run id %r is not <yyyymmdd>-<slug>-<4 hex>; check the id with `ls .temper/runs`"
                                 % clean_text(rid, 80))
            path = os.path.join(base, rid)
            if not os.path.isdir(path):
                raise AuditError("no run %s under %s; check the id with `ls .temper/runs`" % (rid, base))
            record = os.path.join(path, "run.jsonl")
            if not os.path.isfile(record):
                raise AuditError("run %s has no compact record yet; %s" % (rid, NOT_COMPACTED_FIX % rid))
            paths.append(record)
        return paths, []
    key = since_key(since) if since is not None else None
    found = sorted(d for d in (os.listdir(base) if os.path.isdir(base) else [])
                   if RUN_ID_RE.fullmatch(d) and os.path.isdir(os.path.join(base, d)))
    if key:
        found = [d for d in found if d[:8] >= key]
    chosen = [d for d in found if os.path.isfile(os.path.join(base, d, "run.jsonl"))]
    skipped = [d for d in found if d not in chosen]
    if not chosen:
        what = "no compacted runs since %s" % key if key else "no compacted runs"
        raise AuditError("%s under %s; %s, pass other run ids or an earlier --since, or pass record or bundle files"
                         % (what, base, NOT_COMPACTED_FIX % "<run id>"))
    notes = []
    if skipped:
        notes.append("skipped %d run(s) with no compact record yet (still running, or stopped and waiting to resume): %s"
                     % (len(skipped), ", ".join(skipped)))
    return [os.path.join(base, d, "run.jsonl") for d in chosen], notes


USAGE = ("usage: temper_audit.py [--run <run id> ... | --since <date> | file ...] [--json] [--gh <cmd>] "
         "[--no-gh] [--repo <dir> ...]")


def main(argv=None, stdout=None, cwd=None):
    """`cwd` is where local records are looked for (default: the current directory)."""
    argv = list(sys.argv[1:] if argv is None else argv)
    stdout = stdout or sys.stdout
    paths, gh, use_gh, as_json, repo = [], "gh", True, False, []
    run_ids, since = [], None
    i = 0
    while i < len(argv):
        a = argv[i]
        if a == "--json":
            as_json = True
        elif a == "--no-gh":
            use_gh = False
        elif a in ("--gh", "--repo", "--run", "--since"):
            if i + 1 >= len(argv):
                stdout.write("%s needs a value; %s\n" % (a, USAGE))
                return 2
            i += 1
            if a == "--gh":
                gh = argv[i]
            elif a == "--repo":
                repo.append(argv[i])
            elif a == "--run":
                run_ids.append(argv[i])
            elif since is not None:
                sys.stderr.write("error: --since given twice; pass one date\n")
                return 2
            else:
                since = argv[i]
        elif a in ("-h", "--help"):
            stdout.write(__doc__)
            return 0
        elif a.startswith("--"):
            stdout.write("unknown option %s; see `temper_audit.py --help`\n" % a)
            return 2
        else:
            paths.append(a)
        i += 1
    if run_ids and since is not None:
        sys.stderr.write("error: --run and --since can't be combined; pass run ids or a date, not both\n")
        return 2
    if paths and (run_ids or since is not None):
        sys.stderr.write("error: %s can't be combined with record or bundle files; pass files, or select local runs, not both\n"
                         % ("--run" if run_ids else "--since"))
        return 2
    try:
        local, notes = (), []
        if not paths:
            paths, notes = select_local(run_ids, since, cwd=cwd)
            local = paths
        result = audit(paths, gh=gh, use_gh=use_gh, repo=repo, local_paths=local, notes=notes)
    except AuditError as exc:
        sys.stderr.write("error: %s\n" % exc)
        return 1
    stdout.write(json.dumps(result, indent=2, sort_keys=True) + "\n" if as_json else render(result))
    return 0

if __name__ == "__main__":
    sys.exit(main())
