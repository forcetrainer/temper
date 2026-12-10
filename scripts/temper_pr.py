#!/usr/bin/env python3
"""temper_pr: render the PR body (flow FL13). Never pushes, never merges (X3).

The body has seven sections, in this order:
  1. What changed, and how to try it
  2. Needs your attention   (blockers; alerts; security fixes outside the plan;
                             approval-class and sensitive-path flags; the
                             unverified checklist; else "Nothing needs your attention.")
  3. Decisions              (the run's rulings, and the lanes-off announcement
                             when temper_run says one is pending)
  4. Spec changes           (spec.change and plan.amend events since approval)
  5. Advisory findings      (collapsed)
  6. Deferred work          (issues filed or staged)
  7. Run summary            (gear, tiers and models, wall and machine time,
                             tokens, stops, speedup, second-family reviewer,
                             the local run-record path)

Most of it comes from the run's records (.temper/runs/<run>/: live.jsonl,
state.json, findings.jsonl). What only the orchestrator knows comes from an
input JSON file (--input), every key optional:
  what (text), how_to_try (text or list), closes (issue numbers),
  blockers, alerts, security_fixes_outside_plan, flags, tamper, unverified
  (lists of text), deferred (list of {issue, summary} or {command, summary}),
  advisory (list of {location, summary}), spec_changes (list of text).

CLI:
  temper_pr.py render <run> [--run EARLIER ...] [--input FILE] [--out FILE] [--title T] [--base BRANCH]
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
rulings) and lead Needs your attention, open or accepted. A run branch that
edits temper.toml is flagged (the run used the base commit's version).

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
    return events, findings


def load_run(run_id, cwd=None, allow_compact=False):
    """Events, state (or None), findings and the lanes setting of a run.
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
                "lanes": {}, "compact": True}
    if not os.path.exists(live):
        raise PRError("run %s has no live log (%s); render the PR body before `temper_run.py end` compacts it"
                      % (run_id, live))
    state = None
    try:
        with open(os.path.join(d, "state.json"), encoding="utf-8") as fh:
            state = json.load(fh)
    except (OSError, ValueError):
        state = None
    try:
        setting = temper_run.lane_setting(root)
    except temper_run.RunError as exc:
        raise PRError(str(exc))
    return {"root": root, "dir": d, "events": _read_jsonl(live), "state": state,
            "findings": _read_jsonl(os.path.join(d, "findings.jsonl")), "lanes": setting}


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


def tamper_status(events):
    """[(key, last tamper event, ack ruling or None)] for every scan that flagged
    something, in log order. A later clean scan of the same task clears it."""
    state, order = {}, []
    for e in events:
        if e.get("ev") == "tamper" and e.get("kind") == "allowed":  # --allow: accepted by a ruling
            key = ("allowed", e.get("task", "final"), len(order))
            order.append(key)
            state[key] = (e, "")
            continue
        if e.get("ev") == "ruling" and str(e.get("ruling", "")).startswith("tamper allow"):
            for key in reversed(order):
                if isinstance(key, tuple) and key[1] == e.get("task", "final") and key in state:
                    state[key] = (state[key][0], e["ruling"][len("tamper allow"):].lstrip(": ").strip())
                    break
            continue
        if e.get("ev") == "tamper":
            key = e.get("task", "final")
            if e.get("kind") == "clean" or not e.get("paths") and not e.get("kind"):
                state.pop(key, None)
                continue
            if key not in order:
                order.append(key)
            state[key] = (e, None)
        elif e.get("ev") == "ruling" and str(e.get("ruling", "")).startswith("tamper ack"):
            key = e.get("task", "final")
            if key in state:
                state[key] = (state[key][0], e["ruling"][len("tamper ack"):].lstrip(": ").strip())
    return [(k, state[k][0], state[k][1]) for k in order if k in state]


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


def _attention(run, inp, resolved_later=None):
    evs, st = run["events"], run["state"]
    items = []
    for key, e, ack in tamper_status(evs):  # RV8: tamper flags lead the PR
        if isinstance(key, tuple):  # edits to existing tests accepted with --allow
            where = "task %s" % key[1] if key[1] != "final" else "final review"
            items.append("**Test edits accepted (%s: %s):** %s"
                         % (where, clean(ack or "no reason recorded"),
                            ", ".join(_code(p) for p in e.get("paths", [])) or "no paths"))
            continue
        where = "task %s" % key if key != "final" else "final review"
        paths = ", ".join(_code(p) for p in e.get("paths", [])) or "no paths"
        if ack is None:
            items.append("**Tamper flag (%s, open):** %s in %s" % (where, clean(e.get("kind", "")), paths))
        else:
            items.append("**Tamper flag (%s, accepted: %s):** %s in %s"
                         % (where, clean(ack), clean(e.get("kind", "")), paths))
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
    else:
        for e in evs:
            if e.get("ev") == "blocker":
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


def _decisions(run):
    out = []
    lanes = run["lanes"]
    if lanes.get("announce"):
        out.append("- **Parallel lanes are now off for this repo.** %s (set by run %s). Turn them back on with "
                   "`temper_run.py lanes-on`."
                   % (clean((lanes.get("reason") or "the median speedup was too low").rstrip(".").capitalize()),
                      clean(lanes.get("set_by", "?"))))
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
    if st:
        sp = temper_run.speedup(st)
        lanes = temper_run.actual_lanes(st)
        serial = st.get("serial")
        out.append("- Lanes: %d%s; parallel speedup %s." % (lanes, " (serial: %s)" % clean(serial) if serial else "",
                                                          "%.2fx" % sp if sp is not None else "not measured"))
    sf = [e for e in dispatches if e.get("role") == "second-family"]
    if sf:
        out.append("- Second-family reviewer: %s." % clean(sf[-1].get("outcome", "not run")))
    else:
        out.append("- Second-family reviewer: not run.")
    out.append("- Run record (local): `.temper/runs/%s/`." % run_id)
    return out


def _merge(sections_per_run, empty):
    """Concatenate one section's lines across runs, dropping each run's 'empty' placeholder."""
    out = []
    for lines in sections_per_run:
        if lines != [empty]:
            out.extend(lines)
    return out or [empty]


def render(run_id, inp=None, cwd=None, earlier=()):
    """The PR body, as markdown. `earlier`: earlier run ids on the same PR (oldest first)."""
    inp = inp or {}
    if not isinstance(inp, dict):
        raise PRError("the --input file must hold a JSON object; see `temper_pr.py --help` for its keys")
    unknown = sorted(set(inp) - set(INPUT_KEYS))
    if unknown:
        raise PRError("unknown input key(s) %s; use only %s" % (", ".join(unknown), ", ".join(INPUT_KEYS)))
    run = load_run(run_id, cwd)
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
        for old in olds:
            old["lanes"] = {}
        runs = olds + [run]
        inps = [{}] * len(olds) + [inp]
        later_resolved = []
        for k in range(len(runs)):
            ids = set()
            for r in runs[k + 1:]:
                for state in _dispose_states(r).values():
                    ids |= _identities(state, "resolved")
            later_resolved.append(ids)
        attention = _merge([_attention(r, i, rs) for r, i, rs in zip(runs, inps, later_resolved)], NOTHING)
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
        bodies = (_what(inp), _attention(run, inp), _decisions(run), _spec_changes(run, inp),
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
        body = render(a.run, inp, a.repo, earlier=a.earlier)
        if not a.out:
            sys.stdout.write(body)
            return 0
        with open(a.out, "w", encoding="utf-8") as fh:
            fh.write(body)
        run = load_run(a.run, a.repo)
        title = a.title or plan_title(run)
        res = {"body_file": a.out, "title": title,
               "commands": pr_commands(run, os.path.abspath(a.out), title, a.base, a.remote)}
        if run["lanes"].get("announce"):
            res["after"] = ["temper_run.py lanes-announced"]
        print(json.dumps(res, indent=1, sort_keys=True))
    except PRError as exc:
        print("error: %s" % exc, file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
