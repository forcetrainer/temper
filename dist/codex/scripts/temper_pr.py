#!/usr/bin/env python3
"""temper_pr: render the PR body (flow FL13). Never pushes, never merges (X3).

The body has seven sections, in this order:
  1. What changed, and how to try it
  2. Needs your attention   (blockers; alerts; security fixes outside the plan;
                             approval-class and sensitive-path flags; the
                             unverified checklist; else "Nothing needs your attention.")
  3. Decisions              (the run's rulings)
  4. Spec changes           (spec.change and plan.amend events since approval)
  5. Advisory findings      (collapsed)
  6. Deferred work          (issues filed or staged)
  7. Run summary            (gear, tiers and models, wall and machine time,
                             tokens, stops, second-family reviewer,
                             the local run-record path)

Most of it comes from the run's records (.temper/runs/<run>/: live.jsonl,
state.json, findings.jsonl). What only the orchestrator knows comes from an
input JSON file (--input), every key optional:
  what (text), how_to_try (text or list), closes (issue numbers),
  blockers, alerts, security_fixes_outside_plan, flags, tamper, unverified
  (lists of text), deferred (list of {issue, summary} or {command, summary}),
  advisory (list of {location, summary}), spec_changes (list of text).

CLI:
  temper_pr.py render <run> [--run EARLIER ...] [--input FILE] [--out FILE] [--title T | --title-file F]
                      [--base BRANCH]
                      [--remote NAME]
    --run (repeatable) names earlier runs on the same PR (flow FL11: each follow-up
    is a new run, and the PR body is updated): their attention items, rulings,
    spec changes, findings and deferrals are listed before <run>'s. Render
    dedupes the ids, drops <run> itself, and orders them oldest first (by run
    start). An earlier run may be compacted (run.jsonl): its event lines and
    findings are read back from the compact record. An earlier run with no
    local record is skipped, and the run summary says so. An earlier run's open
    blocker is left out when a later run's dispose state resolved every open
    finding behind it. The run summary and the push and PR commands are <run>'s.
    Without --out the body goes to stdout. With --out it is written to FILE and
    the exact push and `gh pr create` commands are always printed as JSON for the
    orchestrator to run (FL13: if they fail, the user gets the same commands and
    the file). The title defaults to the plan's title.

Tamper flags are read from the run log (`tamper` events, and `tamper ack`
rulings) and lead Needs your attention, each by name: those of each task's last
scan and of the last final scan, each once with the reasons it was accepted for,
and marked "task scan only" when the final scan didn't raise it. Flags still open
come first, then accepted undeclared flags, then accepted precise-check flags,
then every Test changes entry and **Subset:** task in the current plan pin but
not in the first pin (RV8.5). The Run summary gets one tamper line from the events' counts
(tests deleted and rewritten, declared and not); a record with no counts gets
none. A run branch that
edits temper.toml is flagged (the run used the base commit's version).
Blocker events with no task, or whose task has no blocked lane, are listed too.

Approval-class and sensitive-path flags (FL13.2, DM8) are computed here: the
files changed since merge-base(<remote>/<default>, HEAD) are matched against
the security file (<docs_root>/security.md) as it is at that merge-base, so
the branch under review can't relax its own rules. An approval class matches
by the globs in backticks on its line, else by its name (migrations, CI,
dependencies, permission or auth rules).

For a run started with `temper_run.py run-start` (the tamper gate on), render
refuses unless the final tamper scan and every final reviewer's disposition
cover the current HEAD, or every commit after them is a `docs` commit of this
run touching only docs_root (as of the run's approved base). Gears 2 and 3 also
need the main final reviewer's disposition.

Record text is quoted, not trusted: it is flattened to one line, HTML is
escaped and @-mentions are defused. Python 3 standard library only.
"""

import argparse
import json
import os
import re
import shlex
import subprocess
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import temper_lint  # noqa: E402
import temper_record  # noqa: E402
import temper_run  # noqa: E402

SECTIONS = (
    "What changed, and how to try it",
    "Needs your attention",
    "Decisions",
    "Spec changes",
    "Advisory findings",
    "Deferred work",
    "Run summary",
)
NOTHING = "Nothing needs your attention."
INPUT_KEYS = ("what", "how_to_try", "closes", "blockers", "alerts", "security_fixes_outside_plan", "flags",
              "tamper", "unverified", "deferred", "advisory", "spec_changes")


class PRError(Exception):
    """An error whose message names the fix (X2)."""


ZWSP = "\u200b"
# GitHub closing keywords followed by an issue reference (#N, owner/repo#N, or an issue URL).
CLOSING_RE = re.compile(r"\b(close[sd]?|fix(?:e[sd])?|resolve[sd]?)\b(\s*:?\s+|\s*:\s*)"
                        r"((?:[\w.\\-]+/[\w.\\-]+)?#|https?://\S+/issues/)", re.I)
MD_SPECIAL = re.compile(r"([\\`*_\[\]()!|~])")


def clean(text):
    """One line of record text, made inert: whitespace collapsed; HTML (and HTML
    comments) escaped; markdown link, image, emphasis and code syntax escaped;
    bare URLs unlinked; @-mentions and closing keywords (`fixes #12`) defused.
    Only the renderer's own `Closes #N` lines may close issues."""
    text = " ".join(str(text).split())
    text = text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    text = MD_SPECIAL.sub(r"\\\1", text)
    text = text.replace("@", "@" + ZWSP)
    text = re.sub(r"(?i)\b(https?|ftp|www)(:|\.)", lambda m: m.group(1) + ZWSP + m.group(2), text)
    return _defuse_closing(text)


LINE_START_RE = re.compile(r"^(#+|[-+=]+|\d+(?=[.)]))")  # ">" is already &gt;: not a quote


def _line(text):
    """One line of orchestrator text: inert like record text, and no line-start markdown
    (headings, rules, setext underlines, block quotes, list markers, tables)."""
    text = clean(text)
    m = LINE_START_RE.match(text)
    if m:
        tok = m.group(1)
        text = ("\\" + text) if not tok[0].isdigit() else tok + "\\" + text[len(tok):]
    return text


def _block(text):
    """Multi-line text from the orchestrator: each line made inert."""
    return "\n".join(_line(line) if line.strip() else "" for line in str(text).strip().splitlines())


def _defuse_closing(text):
    return CLOSING_RE.sub(lambda m: m.group(1) + ZWSP + m.group(2) + m.group(3).replace("#", "#" + ZWSP), text)


def _code(text):
    """Record text shown as code (a path or location): a code span that can't be broken out of,
    with @-mentions and closing keywords defused inside it too."""
    text = " ".join(str(text).split()).replace("`", "'").replace("@", "@" + ZWSP)
    text = _defuse_closing(text)
    return "`%s`" % text if text else "``"


def _issue(value, where):
    if not isinstance(value, int) or isinstance(value, bool) or value < 1:
        raise PRError("%s has issue %r, not an issue number; record issue numbers as integers (e.g. 41)"
                      % (where, value))
    return value


def _dur(secs):
    if secs is None:
        return "unknown"
    secs = int(round(secs))
    h, rem = divmod(secs, 3600)
    m, s = divmod(rem, 60)
    if h:
        return "%dh %02dm" % (h, m)
    if m:
        return "%dm %02ds" % (m, s)
    return "%ds" % s


# --- reading the run ---------------------------------------------------------

def _read_jsonl(path):
    out = []
    try:
        with open(path, encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except ValueError:
                    continue
                if isinstance(obj, dict):
                    out.append(obj)
    except FileNotFoundError:
        return []
    return out


def _from_compact(lines):
    """(events, findings) read back from a compact record's event and finding lines."""
    back = {dst: src for src, dst in temper_record.EVENT_FIELDS.items()}
    events, findings = [], []
    for line in lines:
        if line.get("k") == "e" and line.get("ev"):
            ev = {"ev": line["ev"]}
            if "task" in line:
                ev["task"] = line["task"]
            for key, value in line.items():
                if key in back:
                    ev[back[key]] = value
            events.append(ev)
        elif line.get("k") == "f":
            findings.append({"task": line.get("task"), "round": line.get("round"), "id": line.get("id"),
                             "location": line.get("loc", ""), "summary": line.get(temper_record.SUMMARY_KEY, ""),
                             "effect": line.get("effect"), "severity": line.get("sev"),
                             "outcome": line.get("out"), "unverified": line.get("ok") is False})
    return events + _compact_scans(lines), findings


def _compact_scans(lines):
    """Each task's last tamper scan, and the final one, as `tamper` events in the order they
    ran: "accepted" says why its flags were accepted, "more" counts flags the record had no
    room for. A scan from an older temper ("older") has only its kind, paths and their count."""
    out = []
    for line in lines:
        scans = line.get("tamper") if line.get("k") == "t" else None
        if not isinstance(scans, list) or not scans or not isinstance(scans[-1], dict):
            continue
        scan, task = scans[-1], line.get("task") or None
        ev = {"ev": "tamper", "kind": scan.get("kind", ""), "paths": scan.get("paths", [])}
        if task:
            ev["task"] = task
        ev.update({c: line[c] for c in COUNTS if c in line})
        if isinstance(scan.get("flags"), list):
            ev.update(t=scan.get("t", 0), flags=scan["flags"], more=scan.get("more", 0))
            if scan.get("ok"):
                acks = [str(l.get("ruling", "")) for l in lines if l.get("k") == "e" and l.get("task") == task
                        and str(l.get("ruling", "")).startswith("tamper ack")]
                ev["accepted"] = acks[-1][len("tamper ack"):].lstrip(": ").strip() if acks else ""
        elif ev["kind"] != "clean":
            ev["older"] = scan.get("n", len(ev["paths"]))
        out.append(ev)
    return sorted(out, key=lambda e: (e.get("t", 0), "task" not in e))


def load_run(run_id, cwd=None, allow_compact=False):
    """Events, state (or None) and findings of a run.
    allow_compact: an ended run with only run.jsonl is read from its compact record."""
    try:
        root = temper_record.main_root(cwd)
        d = temper_record.run_dir(run_id, root)
    except temper_record.RecordError as exc:
        raise PRError(str(exc))
    if not os.path.isdir(d):
        raise PRError("no run %s under %s; pass a run id from `ls .temper/runs`" % (run_id, os.path.dirname(d)))
    live = os.path.join(d, "live.jsonl")
    compact = os.path.join(d, "run.jsonl")
    if not os.path.exists(live) and allow_compact and os.path.exists(compact):
        events, findings = _from_compact(_read_jsonl(compact))
        state = None
        try:
            with open(os.path.join(d, "state.json"), encoding="utf-8") as fh:
                state = json.load(fh)
        except (OSError, ValueError):
            state = None
        return {"root": root, "dir": d, "events": events, "state": state, "findings": findings,
                "compact": True}
    if not os.path.exists(live):
        raise PRError("run %s has no live log (%s); render the PR body before `temper_run.py end` compacts it"
                      % (run_id, live))
    state = None
    try:
        with open(os.path.join(d, "state.json"), encoding="utf-8") as fh:
            state = json.load(fh)
    except (OSError, ValueError):
        state = None
    return {"root": root, "dir": d, "events": _read_jsonl(live), "state": state,
            "findings": _read_jsonl(os.path.join(d, "findings.jsonl"))}


def _latest_findings(findings):
    """The last disposition of each finding (by task, final reviewer and id): one
    final reviewer's later round never hides another reviewer's finding."""
    latest = {}
    for f in findings:
        latest[(str(f.get("task")), f.get("reviewer"), f.get("id"))] = f
    return list(latest.values())


def _list(inp, key):
    value = inp.get(key) or []
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, list):
        raise PRError("input key %r must be a list; fix the --input file" % key)
    return value


# --- sections ----------------------------------------------------------------

def _what(inp):
    out = []
    what = inp.get("what")
    out.append(_block(what) if what else "_The orchestrator did not describe the change._")
    how = inp.get("how_to_try")
    if how:
        out.append("")
        out.append("**How to try it:**")
        if isinstance(how, list):
            out.extend("- %s" % clean(h) for h in how)
        else:
            out.append(_block(how))
    closes = _list(inp, "closes")
    for n in closes:
        if not isinstance(n, int) or isinstance(n, bool) or n < 1:
            raise PRError("closes entry %r is not an issue number; list issue numbers as integers, e.g. "
                          "\"closes\": [12], in the --input file" % (n,))
    if closes:
        out.append("")
        out.extend("Closes #%d" % n for n in closes)
    return out


# Flags the declared-change checks raise (RV8.2): "undeclared" when the test isn't in the Test
# changes that apply. Every other kind is a precise check (RV8.1).
DECLARED_CHECK_KINDS = ("deleted-test", "edited-assertion")


def _flag_name(f):
    """`path::test`, as Test changes writes it, then the test's groups in brackets."""
    name = _code("%s::%s" % (f.get("path", ""), f["test"]) if f.get("test") else f.get("path", ""))
    return "%s (%s)" % (name, clean(" > ".join(map(str, f["groups"])))) if f.get("groups") else name


COUNTS = ("deleted", "rewritten", "declared", "undeclared")


def _scan_label(key):
    return "final review" if key == "final" else "task %s" % key


def _merged_flags(scans):
    """Each flag of the given last scans once (RV8.5): {"flag", "open", "scans" (labels),
    "reasons" [(label, reason)]}. A flag is open when the latest of them was never accepted."""
    merged = {}
    for key, scan in scans:
        seen = set()
        for f in scan["flags"]:
            name = (f.get("kind"), f.get("path"), f.get("test"), tuple(f.get("groups") or ()))
            if name in seen:
                continue
            seen.add(name)
            item = merged.setdefault(name, {"flag": f, "open": True, "scans": [], "reasons": []})
            item["open"] = scan["reason"] is None
            item["scans"].append(_scan_label(key))
            if scan["reason"] is not None:
                item["reasons"].append((_scan_label(key), scan["reason"] or "no reason recorded"))
    if any(key == "final" for key, _ in scans):
        for item in merged.values():
            if _scan_label("final") not in item["scans"]:
                item["scans"].append("task scan only")
    return list(merged.values())


def tamper_status(events):
    """What the log says about tamper flags (RV8.5): {"flags", "more", "legacy", "counts"}.

    flags: _merged_flags of each task's last scan and the last final scan. legacy: (task
    key, flag, ruling or None) from a record whose flags have no names, open ones first;
    a flag there is {"kind", "paths"}, a `tamper ack` accepts it and a clean scan clears
    it. counts: the final scan's latest counts, else each task's latest summed; None when
    no event carries counts (an older record)."""
    scans, counts, open_by, acked = {}, {}, {}, []
    for e in events:
        ev, key, ruling = e.get("ev"), e.get("task", "final"), str(e.get("ruling", ""))
        if ev == "ruling" and ruling.startswith("tamper allow"):
            for i in range(len(acked) - 1, -1, -1):
                if acked[i][0] == key and acked[i][1].get("allowed"):
                    acked[i] = (key, acked[i][1], ruling[len("tamper allow"):].lstrip(": ").strip())
                    break
        elif ev == "ruling" and ruling.startswith("tamper ack"):
            reason = ruling[len("tamper ack"):].lstrip(": ").strip()
            if key in scans:
                scans[key]["reason"] = reason
            acked.extend((key, f, reason) for f in open_by.pop(key, []))
        elif ev != "tamper":
            continue
        elif e.get("kind") == "allowed":  # an older record's --allow: accepted by a ruling
            acked.append((key, {"allowed": True, "kind": "allowed", "paths": list(e.get("paths", []))}, ""))
        else:
            if all(isinstance(e.get(c), int) and not isinstance(e.get(c), bool) for c in COUNTS):
                counts[key] = {c: e[c] for c in COUNTS}
            scans.pop(key, None)  # so the scans stay in the order they last ran
            open_by.pop(key, None)
            if isinstance(e.get("flags"), list):
                scans[key] = {"flags": [f for f in e["flags"] if isinstance(f, dict)], "reason": e.get("accepted"),
                              "more": e.get("more", 0)}
            elif e.get("kind") == "clean" or not e.get("paths") and not e.get("kind"):
                acked = [a for a in acked if a[0] != key or a[1].get("allowed")]
            else:
                open_by[key] = [{"kind": e.get("kind", ""), "paths": list(e.get("paths", []))}]
                if "older" in e:
                    open_by[key][0]["older"] = e["older"]
    if "final" in counts:
        total = counts["final"]
    else:
        total = {c: sum(v[c] for v in counts.values()) for c in COUNTS} if counts else None
    return {"flags": _merged_flags(list(scans.items())), "counts": total,
            "more": [(key, scan["more"]) for key, scan in scans.items() if scan["more"]],
            "legacy": [(k, f, None) for k, fs in open_by.items() for f in fs] + acked}


def _tamper_summary(counts):
    """The Run summary's tamper line (RV8.5); None for a record with no counts."""
    if counts is None:
        return None
    head = "%d deleted and %d rewritten" % (counts["deleted"], counts["rewritten"])
    if counts["undeclared"] == 0:
        return "- Tests: %s, all declared in the plan." % head
    return "- Tests: %s; %d declared in the plan, %d not declared." % (head, counts["declared"],
                                                                       counts["undeclared"])


def _tamper_item(item):
    reasons = item["reasons"]
    if len({r for _, r in reasons}) > 1:
        why = "; ".join("%s (%s)" % (clean(r), label) for label, r in reasons)
    else:
        why = clean(reasons[0][1]) if reasons else ""
    if item["open"]:
        why = "open" + ("; accepted before: %s" % why if why else "")
    else:
        why = "accepted: %s" % why
    return ("**Tamper flag (%s, %s):** %s in %s"
            % (", ".join(item["scans"]), why, clean(item["flag"].get("kind", "")), _flag_name(item["flag"])))


def _legacy_tamper_item(key, f, ack):
    paths = ", ".join(_code(p) for p in f.get("paths", [])) or "no paths"
    if f.get("allowed"):
        return "**Test edits accepted (%s: %s):** %s" % (_scan_label(key), clean(ack or "no reason recorded"), paths)
    if "older" in f:  # a compact record from an older temper
        return ("**Tamper flag (%s; an older record, which keeps no test names and not whether it was accepted):** "
                "%s in %s (%s changed in all)" % (_scan_label(key), clean(f["kind"]), paths,
                                                 "%s file%s" % (f["older"], "" if f["older"] == 1 else "s")))
    state = "open" if ack is None else "accepted: %s" % clean(ack or "no reason recorded")
    return "**Tamper flag (%s, %s):** %s in %s" % (_scan_label(key), state, clean(f.get("kind", "")), paths)


def _added_after_first_pin(run):
    """Test changes entries and Subset tasks the current pin has and the first pin didn't (BU1.6)."""
    run_id = os.path.basename(run["dir"])
    try:
        added = temper_run.declared_since_first_pin(run["root"], run_id)
    except (temper_run.RunError, OSError) as exc:
        return ["**Alert:** the Test changes and Subset lines added since the plan was first pinned could not "
                "be listed (%s). Fix the pinned plan copies under `.temper/runs/%s/` (restore plan-first.md "
                "and the current pin, or re-run `temper_run.py amend-plan`), then render the PR body again."
                % (clean(exc), run_id)]
    items = []
    for entry in added["tests"]:
        m = re.match(r"^(task \d+) (delete|rewrite): (.*)$", entry)
        if m:
            items.append("**Test change added after the plan was first pinned (%s, %s):** %s"
                         % (m.group(1), m.group(2), _code(m.group(3))))
        else:
            items.append("**Test change added after the plan was first pinned:** %s" % _code(entry))
    for n in added["subset"]:
        items.append("**Subset added or changed after the plan was first pinned:** task %s" % clean(n))
    return items


def config_changed(run):
    """True when the run branch changed temper.toml since the run's base."""
    st = run["state"]
    if not st or not st.get("base") or not os.path.isdir(st.get("checkout", "")):
        return False
    proc = subprocess.run(["git", "diff", "--quiet", st["base"], "HEAD", "--", "temper.toml"],
                          cwd=st["checkout"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return proc.returncode == 1


def _dispose_states(run):
    """{state file name: state} for a run's disposition round states."""
    out = {}
    try:
        names = sorted(os.listdir(run["dir"]))
    except OSError:
        return out
    for name in names:
        if name.startswith("dispose-") and name.endswith(".json"):
            try:
                with open(os.path.join(run["dir"], name), encoding="utf-8") as fh:
                    data = json.load(fh)
            except (OSError, ValueError):
                continue
            if isinstance(data, dict) and isinstance(data.get("findings"), dict):
                out[name] = data
    return out


def _identities(state, status):
    """Finding identities (file plus summary hash) with this status in one round state."""
    return {e.get("base_id") for e in state.get("findings", {}).values()
            if isinstance(e, dict) and e.get("status") == status and e.get("base_id")}


def _open_behind_blocker(run, task):
    """Identities of the real defects still open behind a task's blocker."""
    st = _dispose_states(run).get("dispose-%s.json" % task, {})
    return {e.get("base_id") for e in st.get("findings", {}).values()
            if isinstance(e, dict) and e.get("status") == "open" and e.get("base_id")
            and e.get("outcome") in ("fix", "fix-ruling")}


def _attention(run, inp, resolved_later=None, security=()):
    evs, st = run["events"], run["state"]
    items = []
    tam = tamper_status(evs)
    legacy = [(ack is None, _legacy_tamper_item(key, f, ack)) for key, f, ack in tam["legacy"]]
    items += [text for is_open, text in legacy if is_open]
    # open flags first, then accepted ones: undeclared, then precise-check (RV8.5)
    for item in sorted(tam["flags"], key=lambda i: (not i["open"], not i["open"] and i["flag"].get("kind")
                                                    not in DECLARED_CHECK_KINDS)):
        items.append(_tamper_item(item))
    items += ["**Tamper flags (%s):** %s more are not named here: the run's short record had no room for them."
              % (_scan_label(key), n) for key, n in tam["more"]]
    items += [text for is_open, text in legacy if not is_open]
    items.extend(_added_after_first_pin(run))
    for t in _list(inp, "tamper"):
        items.append("**Tamper flag:** %s" % clean(t))
    if config_changed(run):
        items.append("**Alert:** this change edits `temper.toml`; this run used the version from its base "
                     "commit, so the new settings (reviewer command, timeouts, brief) were not used. Review "
                     "the edit before merging.")
    if st:
        for k in sorted(st.get("tasks", {}), key=int):
            lane = st["tasks"][k]
            if lane.get("status") == "blocked":
                behind = _open_behind_blocker(run, k) if resolved_later else set()
                if behind and behind <= resolved_later:
                    continue  # a later run on this PR fixed what blocked it
                items.append("**Blocker (task %s):** %s" % (k, clean(lane.get("blocker") or "open blocker")))
    # Blocker events no blocked lane backs (final-review blockers have no task) are never dropped.
    lanes = (st or {}).get("tasks") or {}
    blocked = {str(k) for k, v in lanes.items() if v.get("status") == "blocked"}
    cleared = {}  # (task, summary) -> blockers a restart cleared
    for k, v in lanes.items():
        for b in v.get("cleared_blockers") or []:
            cleared[(str(k), b)] = cleared.get((str(k), b), 0) + 1
    seen_blockers = set()
    for e in evs:
        if e.get("ev") != "blocker" or ("task" in e and str(e["task"]) in blocked):
            continue
        ck = (str(e.get("task")), e.get("summary"))
        if "task" in e and cleared.get(ck):
            cleared[ck] -= 1
            continue
        key = (str(e.get("task")), e.get("summary"))
        if key in seen_blockers:
            continue
        seen_blockers.add(key)
        items.append("**Blocker%s:** %s" % (" (task %s)" % e["task"] if "task" in e else "",
                                            clean(e.get("summary", ""))))
    for b in _list(inp, "blockers"):
        items.append("**Blocker:** %s" % clean(b))
    for e in evs:
        if e.get("ev") == "alert":
            items.append("**Alert:** %s" % clean(e.get("summary") or e.get("kind") or "alert"))
    for a in _list(inp, "alerts"):
        items.append("**Alert:** %s" % clean(a))
    seen = set()
    for f in _latest_findings(run["findings"]):
        if f.get("security_outside_plan"):
            seen.add(f.get("summary"))
            items.append("**Security fix outside the plan:** %s (%s)"
                         % (clean(f.get("summary", "")), _code(f.get("location", ""))))
    for s in _list(inp, "security_fixes_outside_plan"):
        if s not in seen:
            items.append("**Security fix outside the plan:** %s" % clean(s))
    items.extend(security)
    for fl in _list(inp, "flags"):
        items.append("**Flag:** %s" % clean(fl))
    out = ["- %s" % i for i in items]
    unverified = _list(inp, "unverified")
    if unverified:
        if out:
            out.append("")
        out.append("**Not verified; please check:**")
        out.extend("- [ ] %s" % clean(u) for u in unverified)
    return out or [NOTHING]


# --- approval classes and sensitive paths (FL13.2, DM8) -----------------------

# An approval class with no globs on its line is matched by its name.
CLASS_GLOBS = (
    (re.compile(r"migrat", re.I), ["**/migrations/**", "**/migrate/**", "**/*migration*"]),
    (re.compile(r"\bci\b|pipeline|workflow", re.I),
     [".github/workflows/**", ".github/actions/**", ".gitlab-ci.yml", ".gitlab/**", ".circleci/**",
      "Jenkinsfile", "azure-pipelines.yml", ".travis.yml", "bitbucket-pipelines.yml", ".buildkite/**"]),
    (re.compile(r"dependenc", re.I),
     ["package.json", "package-lock.json", "yarn.lock", "pnpm-lock.yaml", "pyproject.toml", "requirements*.txt",
      "Pipfile", "Pipfile.lock", "poetry.lock", "setup.py", "setup.cfg", "Cargo.toml", "Cargo.lock", "go.mod",
      "go.sum", "Gemfile", "Gemfile.lock", "composer.json", "pom.xml", "build.gradle*"]),
    (re.compile(r"permission|auth", re.I),
     ["**/auth/**", "**/*auth*", "**/*permission*", "**/policies/**", "**/policy/**", "**/rbac/**",
      "CODEOWNERS", "**/CODEOWNERS", "**/*.rules"]),
)
MAX_FLAG_FILES = 10


def parse_security(text):
    """(sensitive globs, [(class name, globs)]) from a security file (DM8)."""
    sensitive, classes, where = [], [], None
    for line in text.splitlines():
        h = re.match(r"^#{2,}\s+(.*?)\s*$", line)
        if h:
            title = h.group(1).lower()
            where = "sensitive" if "sensitive" in title else "classes" if "approval" in title else None
            continue
        b = re.match(r"^\s*[-*]\s+(.*)$", line)
        if not b or where is None:
            continue
        globs = [g.strip() for g in re.findall(r"`([^`]+)`", b.group(1)) if g.strip()]
        if where == "sensitive":
            sensitive.extend(globs)
        else:
            name = re.sub(r"`[^`]*`", "", b.group(1)).strip(" :,-–—") or ", ".join(globs)
            if not globs:
                for pat, defaults in CLASS_GLOBS:
                    if pat.search(name):
                        globs = list(defaults)
                        break
            classes.append((name, globs))
    return sensitive, classes


def _glob_hits(glob, path):
    """A path matches a security glob; a glob with no `/` matches the file name anywhere."""
    if temper_lint.glob_to_regex(glob).match(path):
        return True
    return "/" not in glob.strip("/") and bool(temper_lint.glob_to_regex(glob).match(path.rsplit("/", 1)[-1]))


# User config can't colour, re-prefix, restrict or sign-annotate what render reads.
GIT_SAFE = ("-c", "log.showSignature=false", "-c", "color.ui=never", "-c", "color.diff=never",
            "-c", "core.quotepath=off", "-c", "diff.noprefix=false", "-c", "diff.mnemonicPrefix=false",
            "-c", "diff.relative=false", "-c", "diff.srcPrefix=a/", "-c", "diff.dstPrefix=b/")
DIFF_SAFE = ("--no-color", "--no-ext-diff", "--no-textconv", "--no-relative")


def _git_out(cwd, *args):
    proc = subprocess.run(["git", *GIT_SAFE, *args], cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                          env=temper_run._env())
    return proc.returncode, proc.stdout


def security_flags(run, remote="origin"):
    """Attention lines for sensitive paths touched and approval classes matched, from
    the security file at merge-base(<remote>/<default>, HEAD)."""
    st = run["state"]
    if not st or not os.path.isdir(st.get("checkout", "")):
        return []
    co = st["checkout"]
    try:
        mb = temper_run._merge_base(st, remote)
        cfg = temper_run.load_config(co, base=temper_run._config_base(st))
    except temper_run.RunError as exc:
        raise PRError(str(exc))
    if not mb:
        return ["**Flag:** sensitive paths and approval classes were not checked: no default branch to "
                "compare with (fetch `%s`, then render again)" % clean(remote)]
    code, raw = _git_out(co, "show", "%s:%s/security.md" % (mb, cfg["docs_root"]))
    if code != 0:
        return []
    sensitive, classes = parse_security(raw.decode("utf-8", "replace"))
    code, names = _git_out(co, "diff", *DIFF_SAFE, "--name-only", "-z", "--no-renames", mb, "HEAD")
    changed = sorted(n for n in names.decode("utf-8", "replace").split("\0") if n)
    out = []

    def files(paths):
        shown = ", ".join(_code(p) for p in paths[:MAX_FLAG_FILES])
        return shown + (" and %d more" % (len(paths) - MAX_FLAG_FILES) if len(paths) > MAX_FLAG_FILES else "")

    hit = [p for p in changed if any(_glob_hits(g, p) for g in sensitive)]
    if hit:
        out.append("**Sensitive paths touched** (security file at the merge-base): %s" % files(hit))
    for name, globs in classes:
        hit = [p for p in changed if any(_glob_hits(g, p) for g in globs)]
        if hit:
            out.append("**Approval class (%s):** %s" % (clean(name), files(hit)))
    return out


# --- the final review must cover what is pushed (FL13) -------------------------

def _commit_info(co, rng):
    """[(sha, run trailer, task trailer, is merge)] for the commits in rng, oldest first."""
    code, raw = _git_out(co, "log", "--reverse", "--format=%H%x1f%P%x1f%(trailers:key=Temper-Run,valueonly,"
                         "separator=%x2C)%x1f%(trailers:key=Temper-Task,valueonly,separator=%x2C)%x1e", rng)
    if code != 0:
        raise PRError("`git log %s` failed in %s; check the run checkout" % (rng, co))
    out = []
    for rec in raw.decode("utf-8", "replace").split("\x1e"):
        parts = rec.strip("\n").split("\x1f")
        if len(parts) == 4:
            out.append((parts[0], parts[2].strip(), parts[3].strip(), len(parts[1].split()) > 1))
    return out


def check_final_coverage(run, run_id):
    """Refuse (naming the fix) unless the final tamper scan and every final reviewer's
    disposition cover HEAD, or only docs-only `docs` commits of this run follow them."""
    st = run["state"]
    if not st or not st.get("tamper_gate") or not os.path.isdir(st.get("checkout", "")):
        return None
    co = st["checkout"]
    code, head = _git_out(co, "rev-parse", "HEAD")
    head = head.decode().strip()
    scan = ((st.get("tamper_final") or {}).get("tamper") or {}).get("head")
    rescan = ("run `temper_run.py tamper %s final --approval <approval>` and re-run and dispose the final "
              "reviewers (`dispose %s final --reviewer ...`) on the current HEAD, then render again" % (run_id, run_id))
    if not scan:
        raise PRError("the run has no final tamper scan; %s" % rescan)
    covered = [("the final tamper scan", scan)]
    reviews = st.get("final_reviews") or {}
    states = _dispose_states(run)
    if st.get("gear") in (2, 3) and "dispose-final-main.json" not in states:  # RV7: gears 2 and 3
        raise PRError("a gear %s run needs the main final reviewer, and none was disposed; run it and dispose its "
                      "verdict (`temper_run.py dispose %s final --reviewer main --verdict <file>`), then render "
                      "again" % (st.get("gear"), run_id))
    for name in sorted(states):
        m = re.fullmatch(r"dispose-final-(.+)\.json", name)
        if m:
            h = (reviews.get(m.group(1)) or {}).get("head")
            if not h:
                raise PRError("the %s final reviewer's disposition records no HEAD; dispose its verdict again "
                              "(`temper_run.py dispose %s final --reviewer %s --verdict <file>`), then render again"
                              % (m.group(1), run_id, m.group(1)))
            covered.append(("the %s final reviewer" % m.group(1), h))
    try:
        docs_root = temper_run.load_config(co, base=temper_run._config_base(st))["docs_root"]
    except temper_run.RunError as exc:
        raise PRError(str(exc))
    for what, h in covered:
        if h == head:
            continue
        if _git_out(co, "merge-base", "--is-ancestor", h, "HEAD")[0] != 0:
            raise PRError("%s covered %s, which is not in the run branch's history any more; %s"
                          % (what, h[:12], rescan))
        for sha, rid, task, merge in _commit_info(co, "%s..HEAD" % h):
            bad = None
            if merge or rid != run_id or task != "docs":
                bad = "it is not a docs commit of this run"
            else:
                _c, names = _git_out(co, "diff-tree", *DIFF_SAFE, "--no-commit-id", "--name-only", "-r", "-z",
                                     "--no-renames", sha)
                outside = [n for n in names.decode("utf-8", "replace").split("\0")
                           if n and not n.startswith(docs_root + "/")]
                if outside:
                    bad = "it touches %s, outside %s/" % (", ".join(outside[:3]), docs_root)
            if bad:
                raise PRError("commit %s came after %s and %s, so no final review covers it; %s"
                              % (sha[:12], what, bad, rescan))
    return head


def _decisions(run):
    out = []
    for e in run["events"]:
        if e.get("ev") == "ruling":
            what, why = e.get("ruling"), e.get("summary")
            text = " — ".join(clean(x) for x in (what, why) if x)
            out.append("- %s%s" % ("Task %s: " % e["task"] if "task" in e else "", text or "ruling"))
    return out or ["No rulings."]


def _spec_changes(run, inp):
    out = []
    for e in run["events"]:
        if e.get("ev") in ("spec.change", "plan.amend"):
            kind = "Spec" if e["ev"] == "spec.change" else "Plan"
            path = " %s" % _code(e["path"]) if e.get("path") else ""
            out.append("- %s%s: %s" % (kind, path, clean(e.get("summary", "changed"))))
    out.extend("- %s" % clean(s) for s in _list(inp, "spec_changes"))
    return out or ["None since approval."]


def _advisory(run, inp):
    rows = []
    for f in _latest_findings(run["findings"]):
        if f.get("outcome") == "advisory":
            note = " (unverified evidence)" if f.get("unverified") else ""
            rows.append("- %s: %s%s" % (_code(f.get("location", "")), clean(f.get("summary", "")), note))
    for a in _list(inp, "advisory"):
        if isinstance(a, dict):
            rows.append("- %s: %s" % (_code(a.get("location", "")), clean(a.get("summary", ""))))
        else:
            rows.append("- %s" % clean(a))
    if not rows:
        return ["None."]
    return ["<details><summary>%d advisory finding%s</summary>" % (len(rows), "" if len(rows) == 1 else "s"),
            ""] + rows + ["", "</details>"]


def _deferred(run, inp):
    out = []
    defers = [e for e in run["events"] if e.get("ev") == "defer"]
    for e in defers:
        if e.get("kind") == "issue" or "issue" in e:
            _issue(e.get("issue"), "a defer event in the run log")
    filed = {e.get("summary") for e in defers if e.get("kind") == "issue"}
    for e in defers:
        if e.get("kind") == "issue":
            out.append("- #%d %s" % (e["issue"], clean(e.get("summary", ""))))
        elif e.get("summary") not in filed:
            out.append("- Staged (not filed): %s" % clean(e.get("summary", "")))
    for dfr in _list(inp, "deferred"):
        if not isinstance(dfr, dict):
            out.append("- %s" % clean(dfr))
        elif "issue" in dfr:
            out.append("- #%d %s" % (_issue(dfr["issue"], "the --input deferred list"),
                                     clean(dfr.get("summary", ""))))
        else:
            out.append("- Staged (not filed): %s%s" % (clean(dfr.get("summary", "")),
                                                       "; file it with %s" % _code(dfr["command"])
                                                       if dfr.get("command") else ""))
    return out or ["None."]


def _summary(run, run_id):
    evs, st = run["events"], run["state"]
    start = next((e for e in evs if e.get("ev") == "run.start"), {})
    out = []
    if start:
        out.append("- Gear %s %s, on %s%s." % (start.get("gear", "?"), clean(start.get("class", "")),
                                             clean(start.get("harness", "?")),
                                             " " + clean(start["harness_version"]) if start.get("harness_version")
                                             else ""))
        models = start.get("models") or {}
        if models:
            out.append("- Tiers and models: %s." % "; ".join("%s: %s" % (clean(t), clean(m))
                                                            for t, m in models.items()))
        if start.get("preflight"):
            out.append("- Preflight: %s." % clean(start["preflight"]))
    else:
        out.append("- No run.start recorded.")
    wall = max([e.get("t", 0) for e in evs] or [0])
    dispatches = [e for e in evs if e.get("ev") == "dispatch"]
    machine = sum(e.get("duration", 0) for e in dispatches)
    tokens = sum(e.get("tokens_in", 0) + e.get("tokens_out", 0) for e in dispatches)
    reported = any("tokens_in" in e or "tokens_out" in e for e in dispatches)
    out.append("- Wall time %s; machine time %s; tokens %s." % (_dur(wall), _dur(machine),
                                                              "{:,}".format(tokens) if reported else "not reported"))
    stops = [e for e in evs if e.get("ev") == "stop"]
    out.append("- Stops: %d%s." % (len(stops), (" (%s)" % "; ".join(clean(s.get("condition", "")) for s in stops))
                                   if stops else ""))
    sf = [e for e in dispatches if e.get("role") == "second-family"]
    if sf:
        out.append("- Second-family reviewer: %s." % clean(sf[-1].get("outcome", "not run")))
    else:
        out.append("- Second-family reviewer: not run.")
    line = _tamper_summary(tamper_status(evs)["counts"])
    if line:
        out.append(line)
    out.append("- Run record (local): `.temper/runs/%s/`." % run_id)
    return out


def _merge(sections_per_run, empty):
    """Concatenate one section's lines across runs, dropping each run's 'empty' placeholder."""
    out = []
    for lines in sections_per_run:
        if lines != [empty]:
            out.extend(lines)
    return out or [empty]


def render(run_id, inp=None, cwd=None, earlier=(), remote="origin"):
    """The PR body, as markdown. `earlier`: earlier run ids on the same PR (oldest first)."""
    inp = inp or {}
    if not isinstance(inp, dict):
        raise PRError("the --input file must hold a JSON object; see `temper_pr.py --help` for its keys")
    unknown = sorted(set(inp) - set(INPUT_KEYS))
    if unknown:
        raise PRError("unknown input key(s) %s; use only %s" % (", ".join(unknown), ", ".join(INPUT_KEYS)))
    run = load_run(run_id, cwd)
    check_final_coverage(run, run_id)
    security = security_flags(run, remote)
    olds, missing = [], []
    for rid in dict.fromkeys(r for r in earlier if r != run_id):
        try:
            olds.append((rid, load_run(rid, cwd, allow_compact=True)))
        except PRError:
            missing.append(rid)
    olds.sort(key=lambda x: (temper_run._start_time(x[1]["dir"]), x[0]))
    earlier = [rid for rid, _ in olds]
    olds = [o for _, o in olds]
    if earlier or missing:
        runs = olds + [run]
        inps = [{}] * len(olds) + [inp]
        later_resolved = []
        for k in range(len(runs)):
            ids = set()
            for r in runs[k + 1:]:
                for state in _dispose_states(r).values():
                    ids |= _identities(state, "resolved")
            later_resolved.append(ids)
        attention = _merge([_attention(r, i, rs, security if r is run else ())
                            for r, i, rs in zip(runs, inps, later_resolved)], NOTHING)
        unverified_at = [k for k, line in enumerate(attention) if line == "**Not verified; please check:**"]
        if len(unverified_at) > 1:  # keep one heading
            for k in reversed(unverified_at[:-1]):
                del attention[k]
        summary = _summary(run, run_id)
        if earlier:
            summary.insert(0, "- Earlier runs on this PR: %s." % ", ".join(_code(r) for r in earlier))
        for rid in missing:
            summary.insert(1 if earlier else 0, "- Run %s: its record isn't on this machine, so it is not "
                                                "included here." % _code(rid))
        adv_rows = []
        for r, i in zip(runs, inps):
            lines = _advisory(r, i)
            adv_rows.extend(x for x in lines if x.startswith("- "))
        advisory = (["<details><summary>%d advisory finding%s</summary>" % (len(adv_rows), "" if len(adv_rows) == 1
                                                                           else "s"), ""] + adv_rows
                    + ["", "</details>"]) if adv_rows else ["None."]
        bodies = (_what(inp), attention,
                  _merge([_decisions(r) for r in runs], "No rulings."),
                  _merge([_spec_changes(r, i) for r, i in zip(runs, inps)], "None since approval."),
                  advisory,
                  _merge([_deferred(r, i) for r, i in zip(runs, inps)], "None."),
                  summary)
    else:
        bodies = (_what(inp), _attention(run, inp, security=security), _decisions(run), _spec_changes(run, inp),
                  _advisory(run, inp), _deferred(run, inp), _summary(run, run_id))
    out = []
    for i, (title, body) in enumerate(zip(SECTIONS, bodies), 1):
        out.append("## %d. %s" % (i, title))
        out.append("")
        out.extend(body)
        out.append("")
    return "\n".join(out).rstrip("\n") + "\n"


def plan_title(run):
    """The PR title from the run's plan: its `# Plan: <title>` heading, else the plan's file name."""
    st = run["state"] or {}
    plan = st.get("plan")
    if not plan:
        raise PRError("the run has no plan to take a title from; pass --title")
    path = os.path.join(st.get("checkout", ""), plan)
    pinned = os.path.join(run["dir"], temper_run.PLAN_PIN)
    if st.get("plan_sha256") and os.path.isfile(pinned):
        path = pinned  # the plan the run built, not whatever the file says now
    try:
        with open(path, encoding="utf-8") as fh:
            for line in fh:
                m = re.match(r"^#\s+(?:Plan:\s*)?(.+?)\s*$", line)
                if m:
                    return m.group(1)
    except OSError:
        pass
    return os.path.splitext(os.path.basename(plan))[0]


def pr_commands(run, body_file, title, base=None, remote="origin"):
    """The push and `gh pr create` commands for the orchestrator (or the user, FL13)."""
    st = run["state"] or {}
    branch = st.get("branch")
    if not branch:
        raise PRError("the run has no state with a branch; pass the run that `temper_run.py init` created")
    push = "git push -u %s %s" % (shlex.quote(remote), shlex.quote(branch))
    create = "gh pr create --head %s --title %s --body-file %s" % (shlex.quote(branch), shlex.quote(title),
                                                                   shlex.quote(body_file))
    if base:
        create += " --base %s" % shlex.quote(base)
    return [push, create]


def main(argv=None):
    ap = argparse.ArgumentParser(prog="temper_pr.py", description="render the PR body (flow FL13)")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("render")
    p.add_argument("run")
    p.add_argument("--run", dest="earlier", action="append", default=[],
                   help="an earlier run on the same PR (repeatable, oldest first)")
    p.add_argument("--input", default=None)
    p.add_argument("--out", default=None)
    p.add_argument("--title", default=None)
    p.add_argument("--title-file", default=None, help="read the title from this file (a title from an issue)")
    p.add_argument("--base", default=None)
    p.add_argument("--remote", default="origin")
    p.add_argument("--repo", default=None)
    a = ap.parse_args(argv)
    try:
        inp = {}
        if a.input:
            try:
                with open(a.input, encoding="utf-8") as fh:
                    inp = json.load(fh)
            except (OSError, ValueError) as exc:
                raise PRError("cannot read --input %s (%s); pass a JSON object file" % (a.input, exc))
        body = render(a.run, inp, a.repo, earlier=a.earlier, remote=a.remote)
        if not a.out:
            sys.stdout.write(body)
            return 0
        with open(a.out, "w", encoding="utf-8") as fh:
            fh.write(body)
        run = load_run(a.run, a.repo)
        title = a.title
        if a.title_file:
            if a.title is not None:
                raise PRError("pass --title or --title-file, not both")
            try:
                with open(a.title_file, encoding="utf-8") as fh:
                    title = " ".join(fh.read().split())
            except (OSError, UnicodeDecodeError) as exc:
                raise PRError("cannot read --title-file %s (%s); write the title to that file first"
                              % (a.title_file, exc))
        title = title or plan_title(run)
        res = {"body_file": a.out, "title": title,
               "commands": pr_commands(run, os.path.abspath(a.out), title, a.base, a.remote)}
        print(json.dumps(res, indent=1, sort_keys=True))
    except PRError as exc:
        print("error: %s" % exc, file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
