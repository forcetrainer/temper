#!/usr/bin/env python3
"""temper audit: read compact run records and bundles, report the success-target measures.

Usage:
  temper_audit.py [file ...] [--json] [--gh <command>] [--no-gh] [--repo <dir> ...]

Each file is a compact record (run.jsonl) or an export bundle (several records
joined into one file); both are read the same way, one run per `run` header
line. With no files, every `.temper/runs/*/run.jsonl` at the main checkout
root is read. For each run that has a PR number, the merge commit is resolved
with `gh pr view` when `gh` is available and added as `merged`; when it is not,
the PR number is reported and the audit continues. A run belongs to a repo when
its merge-base (or `merged`) commit exists there; `gh` is only asked, and Q1 only
counted, for runs a given repo (`--repo <dir>`, repeatable; default for `gh`: the
current directory) confirms. Q1 is partial: commits carrying `Fixes-Run: <run id>`
within 30 days of the merge, per repo; fixes made by other means need the hand
check the target describes. Runs that cannot be confirmed are "not checked", never 0.

Nothing is uploaded, written, or changed. Python 3 standard library only
(records RC6, RC7; docs/design/success-targets.md).
"""

import datetime
import glob
import json
import os
import re
import statistics
import subprocess
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))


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


def _num(v):
    return v if isinstance(v, (int, float)) and not isinstance(v, bool) else None


def run_facts(lines):
    """Per-run measures from one run's compact lines."""
    head = lines[0]
    tasks = [l for l in lines if l.get("k") == "t"]
    findings = [l for l in lines if l.get("k") == "f"]
    events = [l for l in lines if l.get("k") == "e"]
    attempt_total = repeated = 0.0
    reviewed = passed = unknown_findings = unknown_tasks = 0
    retries = verdict_retries = 0
    for t in tasks:
        retries += _num(t.get("retry")) or 0  # acceptance re-runs
        verdict_retries += _num(t.get("vretry")) or 0  # reviewer dispatches with outcome invalid-verdict
        seen = {}
        has_review = False
        for a in t.get("a", []):
            role = a.get("r", "?")
            seen[role] = seen.get(role, 0) + 1
            n = _num(a.get("n")) or seen[role]
            d = _num(a.get("d")) or 0
            attempt_total += d
            if n > 1:
                repeated += d
            if role == "reviewer":
                has_review = True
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
        "speedup": _num(head.get("speedup")),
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


def summarize(all_facts):
    facts = [f for f in all_facts if str(f.get("gear")) == "3"]
    n = len(facts)
    machine = sum(f["machine"] for f in facts)
    tasks = sum(f["tasks"] for f in facts)
    attempts = sum(f["attempt_seconds"] for f in facts)
    reviewed = sum(f["reviewed_tasks"] for f in facts)
    speedups = [f["speedup"] for f in facts if f["speedup"] is not None]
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
        "repeated_work_share": _ratio(sum(f["repeated_seconds"] for f in facts), attempts),
        "first_review_pass_rate": _ratio(sum(f["first_review_passed"] for f in facts), reviewed),
        "first_review_tasks_counted": reviewed,
        "unknown_outcome_findings": sum(f["unknown_outcome_findings"] for f in facts),
        "unknown_outcome_tasks_excluded": sum(f["unknown_outcome_tasks"] for f in facts),
        "machine_minutes_per_task": _ratio(machine / 60.0, tasks),
        "input_tokens_per_task": _ratio(sum(f["tokens_in"] for f in facts), tasks),
        "acceptance_retries": sum(f["acceptance_retries"] for f in facts),
        "verdict_retries": sum(f["verdict_retries"] for f in facts),
        # Deprecated alias of acceptance_retries, kept while tests.test_audit asserts the old key.
        "validation_retries": sum(f["acceptance_retries"] for f in facts),
        "cold_resumes": sum(f["cold_resumes"] for f in facts),
        "deferrals": sum(f["deferrals"] for f in facts),
        "median_speedup": round(statistics.median(speedups), 4) if speedups else None,
        "merged_runs": len([f for f in all_facts if f.get("merged")]),
        "gap_findings_per_run": _ratio(sum(f["gap_findings"] for f in all_facts), na),
        "runs_with_grill": sum(1 for f in all_facts if f["grills"]),
        "runs_with_explain": sum(1 for f in all_facts if f["explains"]),
        "grill_questions": sum(f["grill_questions"] for f in all_facts),
    }


def audit(paths, gh="gh", use_gh=True, repo=None, local_paths=()):
    """`repo` is a directory or a list of directories (the repos Q1 is checked in).
    Files in `local_paths` are this checkout's own records and are trusted to belong
    to the first repo (or the current directory); bundles must be confirmed."""
    local_paths = set(local_paths)
    repos = [repo] if isinstance(repo, str) else list(repo or [])
    gh_repos = repos or [os.getcwd()]
    facts, notes = [], []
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


def render(result):
    s = result["summary"]
    out = ["Audit of %d run(s); S/Q measures use the %d gear-3 run(s), %d task(s)" % (s["runs"], s["gear3_runs"], s["tasks"]),
           "  " + clean_text(s["caveat"], 400)]
    rows = (
        ("stops per run (S1)", "stops_per_run"),
        ("repeated-work share (S3)", "repeated_work_share"),
        ("first-review pass rate (S6)", "first_review_pass_rate"),
        ("machine minutes per task (S7)", "machine_minutes_per_task"),
        ("input tokens per task (S8)", "input_tokens_per_task"),
        ("median parallel speedup (S9)", "median_speedup"),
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
        out.append("  %s: %s, %s%s, stops=%s, tasks=%s" % tuple(clean_text(x) for x in (f["run"], f["outcome"], pr, merged, f["stops"], f["tasks"])))
    for n in result["notes"]:
        out.append("note: " + clean_text(n, 300))
    return "\n".join(out) + "\n"


def _local_records():
    from temper_record import main_root
    root = main_root()
    return sorted(glob.glob(os.path.join(root, ".temper", "runs", "*", "run.jsonl")))


def main(argv=None, stdout=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    stdout = stdout or sys.stdout
    paths, gh, use_gh, as_json, repo = [], "gh", True, False, []
    i = 0
    while i < len(argv):
        a = argv[i]
        if a == "--json":
            as_json = True
        elif a == "--no-gh":
            use_gh = False
        elif a in ("--gh", "--repo"):
            if i + 1 >= len(argv):
                stdout.write("%s needs a value; usage: temper_audit.py [file ...] [--json] [--gh <cmd>] [--no-gh] [--repo <dir> ...]\n" % a)
                return 2
            i += 1
            if a == "--gh":
                gh = argv[i]
            else:
                repo.append(argv[i])
        elif a in ("-h", "--help"):
            stdout.write(__doc__)
            return 0
        elif a.startswith("--"):
            stdout.write("unknown option %s; see `temper_audit.py --help`\n" % a)
            return 2
        else:
            paths.append(a)
        i += 1
    try:
        local = ()
        if not paths:
            paths = _local_records()
            local = paths
            if not paths:
                raise AuditError("no records found; pass record or bundle files, or run `temper_record.py compact <run id>` first")
        result = audit(paths, gh=gh, use_gh=use_gh, repo=repo, local_paths=local)
    except AuditError as exc:
        sys.stderr.write("error: %s\n" % exc)
        return 1
    stdout.write(json.dumps(result, indent=2, sort_keys=True) + "\n" if as_json else render(result))
    return 0


if __name__ == "__main__":
    sys.exit(main())
