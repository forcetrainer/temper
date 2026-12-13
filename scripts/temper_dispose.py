#!/usr/bin/env python3
"""Evidence gate and disposition for reviewer verdicts (review spec RV3, RV4).

The reviewer judges whether a finding matters; this script decides what happens to it.
For each finding in a verdict it:

1. runs the evidence gate (RV3): the file exists, the line is in range, and the
   quoted snippet matches the file on disk at or near that line (whitespace is
   normalised), or matches lines the change under review removed;
2. applies the disposition table (RV4), first match wins, in table order:
   evidence gate -> human_action (alert, then the rows below) -> security and
   breaks_relied_behaviour (fork) -> security (fix) -> doesn't matter
   (advisory) -> matters, by location (fix on the branch, fix as a ruling in
   older code inside the plan's area, defer outside it). Effect and severity
   only describe a finding;
3. tracks finding identity across review rounds (file plus a hash of the
   summary) in a round-state JSON file the caller passes. A finding is resolved
   only when a later review no longer reports it.

Usage:
    temper_dispose.py dispose --verdict V.json --repo DIR --base SHA \
        --state STATE.json --area GLOB [--area GLOB ...] [--defer ID ...]
    temper_dispose.py resolve --state STATE.json --id ID

Output (dispose) is JSON on stdout. Errors go to stderr, name their fix, and
exit non-zero. Python 3 standard library only.
"""

import argparse
import hashlib
import json
import os
import posixpath
import re
import subprocess
import sys

SCHEMA_PATH = os.path.normpath(
    os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "schemas", "verdict.json")
)

# How many lines either side of the stated line the quote may start at.
NEAR_LINES = 3

ADVISORY = "advisory"
FIX = "fix"
FIX_RULING = "fix-ruling"
DEFER = "defer"
FORK = "fork"
ALERT = "alert"

WHERE_BRANCH = "branch"
WHERE_PLAN_AREA = "plan-area"
WHERE_OUTSIDE = "outside"


class DisposeError(Exception):
    """An error whose message names its fix (index X2)."""


# --------------------------------------------------------------------------
# Schema validation (small, self-contained subset of JSON Schema)
# --------------------------------------------------------------------------

_TYPES = {
    "object": dict,
    "array": list,
    "string": str,
    "boolean": bool,
    "null": type(None),
}


def _type_ok(value, name):
    if name == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if name == "number":
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    return isinstance(value, _TYPES[name])


def _validate(value, schema, path, errors):
    expected = schema.get("type")
    if expected is not None:
        names = expected if isinstance(expected, list) else [expected]
        if not any(_type_ok(value, n) for n in names):
            errors.append("%s: expected %s, got %s" % (path, " or ".join(names), type(value).__name__))
            return
    if "enum" in schema and value not in schema["enum"]:
        errors.append("%s: %r is not one of %s" % (path, value, ", ".join(map(str, schema["enum"]))))
    if isinstance(value, str):
        if "minLength" in schema and len(value) < schema["minLength"]:
            errors.append("%s: shorter than %d characters" % (path, schema["minLength"]))
        if "maxLength" in schema and len(value) > schema["maxLength"]:
            errors.append("%s: longer than %d characters (%d)" % (path, schema["maxLength"], len(value)))
        if "pattern" in schema and not re.search(schema["pattern"], value):
            errors.append("%s: %r does not match pattern %s" % (path, value, schema["pattern"]))
    if isinstance(value, dict):
        for key in schema.get("required", []):
            if key not in value:
                errors.append("%s: missing required field %r" % (path, key))
        props = schema.get("properties", {})
        for key, sub in value.items():
            if key in props:
                _validate(sub, props[key], "%s.%s" % (path, key), errors)
            elif schema.get("additionalProperties") is False:
                errors.append("%s: unexpected field %r" % (path, key))
    if isinstance(value, list) and "items" in schema:
        for i, item in enumerate(value):
            _validate(item, schema["items"], "%s[%d]" % (path, i), errors)


def load_schema(path=SCHEMA_PATH):
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError) as exc:
        raise DisposeError(
            "cannot read the verdict schema %s (%s); restore schemas/verdict.json from the temper plugin" % (path, exc)
        )


def validate_verdict(verdict, schema=None):
    """Return a list of validation errors (empty when the verdict is valid)."""
    errors = []
    _validate(verdict, schema if schema is not None else load_schema(), "verdict", errors)
    return errors


# --------------------------------------------------------------------------
# Identity
# --------------------------------------------------------------------------



def _normalise_ws(text):
    return " ".join(text.split())


def _summary_hash(summary):
    return hashlib.sha256(_normalise_ws(summary).lower().encode("utf-8")).hexdigest()[:12]


def _normalise_path(path):
    """Posix-normalise a repo-relative path; strip ./ . Raises ValueError if it escapes."""
    norm = posixpath.normpath(path.replace("\\", "/"))
    if norm.startswith("/") or norm == ".." or norm.startswith("../") or norm == ".":
        raise ValueError("path %r is outside the repo" % path)
    return norm


def parse_location(location):
    """Split 'path:line' into (normalised posix path, line). Raises ValueError."""
    path, sep, line = location.rpartition(":")
    if not sep or not path or not line.isdigit() or int(line) < 1:
        raise ValueError("location %r is not file:line" % location)
    return _normalise_path(path), int(line)


def finding_id(location, summary):
    """The base identity of a finding: its file plus a hash of its summary.

    The line is not part of the id, so a finding keeps its id when lines shift.
    When one file has several findings with the same summary, later ones get a
    `-2`, `-3`... suffix (see _assign_ids).
    """
    try:
        path, _ = parse_location(location)
    except ValueError:
        path = location
    return "%s#%s" % (path, _summary_hash(summary))


# --------------------------------------------------------------------------
# Git and plan area
# --------------------------------------------------------------------------


# User git config must not change what git reports here (color, prefixes, relative paths).
GIT_SAFE_CONFIG = ("-c", "color.ui=never", "-c", "diff.noprefix=false", "-c", "diff.relative=false",
                   "-c", "core.quotepath=off")


def _git(repo, *args):
    try:
        proc = subprocess.run(
            ["git", *GIT_SAFE_CONFIG, *args], cwd=repo, stdout=subprocess.PIPE, stderr=subprocess.PIPE
        )
    except OSError as exc:
        raise DisposeError("cannot run git (%s); install git and make sure it is on PATH" % exc)
    if proc.returncode != 0:
        raise DisposeError(
            "git %s failed in %s: %s; check --repo and --base (try: git -C %s rev-parse --verify BASE)"
            % (" ".join(args), repo, proc.stderr.decode("utf-8", "replace").strip(), repo)
        )
    return proc.stdout.decode("utf-8", "replace")


def _names(out):
    return {posixpath.normpath(n) for n in out.split("\0") if n}


class RepoView:
    """What git says about the repo: its top level, what changed since base, what existed at base."""

    def __init__(self, repo, base, since=None):
        self.since = since or base  # where the change under review starts (RV3)
        if not os.path.isdir(repo):
            raise DisposeError("repo %s does not exist; pass the repo path with --repo" % repo)
        self.top = _git(repo, "rev-parse", "--show-toplevel").strip()
        self.real_top = os.path.realpath(self.top)
        self.prefix = _git(repo, "rev-parse", "--show-prefix").strip()
        _git(self.top, "rev-parse", "--verify", "--quiet", "%s^{commit}" % base)
        try:
            rc = subprocess.run(
                ["git", "merge-base", "--is-ancestor", base, "HEAD"],
                cwd=self.top, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            ).returncode
        except OSError as exc:
            raise DisposeError("cannot run git (%s); install git and make sure it is on PATH" % exc)
        if rc != 0:
            raise DisposeError(
                "--base %s is not an ancestor of HEAD in %s; pass the branch's merge base "
                "(git -C %s merge-base <default-branch> HEAD)" % (base, self.top, self.top)
            )
        self.diff = set()  # changed since base, or since the start of the change under review
        for start in {base, self.since}:
            self.diff |= _names(_git(self.top, "diff", "--no-color", "--no-ext-diff", "--no-relative", "--name-only",
                                     "--no-renames", "-z", start, "--"))
        self.untracked = _names(_git(self.top, "ls-files", "--others", "--exclude-standard", "-z"))
        self.at_base = _names(_git(self.top, "ls-tree", "-r", "--name-only", "-z", base))
        self.tracked = _names(_git(self.top, "ls-files", "-z"))
        self.known = self.diff | self.untracked | self.at_base | self.tracked
        self._lower = {}
        for name in self.known:
            self._lower.setdefault(name.lower(), set()).add(name)

    def _by_case(self, path):
        hits = self._lower.get(path.lower(), set())
        return next(iter(hits)) if len(hits) == 1 else None

    def canonical(self, raw_path):
        """Root-relative path git knows the file by. Raises ValueError if outside the repo.

        Tries the path relative to the top level, then relative to --repo; on a
        case-only or symlink mismatch, returns the path git tracks.
        """
        norm = _normalise_path(raw_path)
        candidates = [norm]
        if self.prefix:
            candidates.append(_normalise_path(self.prefix + norm))
        for cand in candidates:
            full = os.path.join(self.top, *cand.split("/"))
            if os.path.lexists(full):
                real = os.path.realpath(full)
                if real != self.real_top and not real.startswith(self.real_top + os.sep):
                    raise ValueError("%s resolves outside the repo" % raw_path)
                rel = os.path.relpath(real, self.real_top).replace(os.sep, "/")
                if rel in self.known:
                    return rel
                return self._by_case(rel) or self._by_case(cand) or rel
        for cand in candidates:
            if cand in self.known:
                return cand
        for cand in candidates:
            hit = self._by_case(cand)
            if hit:
                return hit
        return norm

    def where(self, path, area):
        """branch, plan-area or outside. Older code is code present at base and unchanged since."""
        if path in self.diff or path in self.untracked or path not in self.at_base:
            return WHERE_BRANCH
        if in_area(path, area):
            return WHERE_PLAN_AREA
        return WHERE_OUTSIDE


def branch_changed_files(repo, base):
    """Files created or changed since `base` (committed, staged, unstaged, untracked), root-relative."""
    view = RepoView(repo, base)
    return view.diff | view.untracked


def _glob_regex(glob):
    out = []
    i = 0
    while i < len(glob):
        c = glob[i]
        if glob.startswith("**/", i):
            out.append("(?:.*/)?")
            i += 3
        elif glob.startswith("**", i):
            out.append(".*")
            i += 2
        elif c == "*":
            out.append("[^/]*")
            i += 1
        elif c == "?":
            out.append("[^/]")
            i += 1
        else:
            out.append(re.escape(c))
            i += 1
    return re.compile("^" + "".join(out) + "$")


def in_area(path, area):
    """True when `path` matches the plan's area: any include glob, no `!` exclusion.

    A glob that names a directory (no wildcard, matches a prefix) covers the
    files below it.
    """
    included = False
    for glob in area:
        negate = glob.startswith("!")
        pattern = glob[1:] if negate else glob
        pattern = pattern.strip()
        if pattern.startswith("./"):
            pattern = pattern[2:]
        if not pattern:
            continue
        pattern = pattern.rstrip("/")
        hit = bool(_glob_regex(pattern).match(path)) or path.startswith(pattern + "/")
        if hit:
            if negate:
                return False
            included = True
    return included


def _check_area(area):
    area = [a for a in (area or []) if a and a.strip() and a.strip() != "!"]
    if not any(not a.strip().startswith("!") for a in area):
        raise DisposeError(
            "no plan area given; pass the plan's area as one or more --area GLOB (the task's Files, "
            "e.g. --area 'src/**'), so older code can be told inside or outside it"
        )
    return area


# --------------------------------------------------------------------------
# Evidence gate (RV3)
# --------------------------------------------------------------------------

MIN_QUOTE_CHARS = 12
MIN_QUOTE_TOKENS = 2
# Even a quote equal to whole lines needs this many non-space characters
# (a lone "}" proves nothing).
MIN_WHOLE_LINE_CHARS = 3


def _tokens(text):
    return re.findall(r"\w+|[^\w\s]", text)


def quote_matches(lines, line, quote, near=NEAR_LINES):
    """Return (ok, reason) for a quote against file `lines` within `near` lines of 1-based `line`.

    Whitespace is normalised and blank lines are dropped from both sides. A
    one-line quote must lie within one line; a multi-line quote must match
    consecutive lines (its first and last lines contained in the first and
    last file lines, its middle lines equal). A quote shorter than
    MIN_QUOTE_CHARS non-space characters or MIN_QUOTE_TOKENS tokens must equal
    whole lines, and any quote needs MIN_WHOLE_LINE_CHARS non-space characters.
    """
    q = [_normalise_ws(x) for x in quote.splitlines()]
    q = [x for x in q if x]
    if not q:
        return False, "the quote is empty"
    joined = " ".join(q)
    nonspace = len("".join(joined.split()))
    if nonspace < MIN_WHOLE_LINE_CHARS:
        return False, "the quote is too short to verify (fewer than %d non-space characters)" % MIN_WHOLE_LINE_CHARS
    short = nonspace < MIN_QUOTE_CHARS or len(_tokens(joined)) < MIN_QUOTE_TOKENS
    nonblank = [(i + 1, _normalise_ws(text)) for i, text in enumerate(lines) if text.strip()]
    n = len(q)
    for k in range(len(nonblank) - n + 1):
        span = nonblank[k:k + n]
        if span[0][0] > line + near or span[-1][0] < line - near:
            continue
        texts = [t for _, t in span]
        if short:
            ok = texts == q
        elif n == 1:
            ok = q[0] in texts[0]
        else:
            ok = q[0] in texts[0] and q[-1] in texts[-1] and texts[1:-1] == q[1:-1]
        if ok:
            return True, "quote found near line %d" % line
    if short:
        return False, (
            "the quote is too short to verify (needs %d non-space characters and %d tokens, or whole lines) "
            "and matches no whole line near line %d" % (MIN_QUOTE_CHARS, MIN_QUOTE_TOKENS, line)
        )
    return False, "the quote does not match the file at or near line %d" % line


def removed_lines(view, path):
    """The lines of `path` the change under review removed, with a line no quote matches between hunks."""
    out, in_hunk = [], False
    for text in _git(view.top, "--literal-pathspecs", "diff", "--no-color", "--no-ext-diff", "--no-textconv",
                     "--no-relative", "--no-renames", "--text", "-U0", view.since, "--", path).split("\n"):
        if text.startswith("@@"):
            in_hunk = True
            out.append("\0")
        elif in_hunk and text.startswith("-"):
            out.append(text[1:])
    return out


def check_evidence(view, path, line, finding):
    """Return (ok, reason). ok is False when the finding fails the evidence gate: its quote is
    neither on disk near its line nor in lines the change under review removed."""
    ok, reason = _on_disk(view, path, line, finding)
    if not ok:
        removed = removed_lines(view, path)
        if quote_matches(removed, 1, finding["evidence"]["quote"], near=len(removed))[0]:
            return True, "%s: the quote matches lines this change removed" % path
    return ok, reason


def _on_disk(view, path, line, finding):
    full = os.path.join(view.top, *path.split("/"))
    real = os.path.realpath(full)
    if not real.startswith(view.real_top + os.sep):
        return False, "%s is outside the repo" % path
    if not os.path.isfile(full):
        return False, "%s does not exist" % path
    try:
        with open(full, encoding="utf-8", errors="replace") as fh:
            lines = fh.read().splitlines()
    except OSError as exc:
        return False, "cannot read %s (%s)" % (path, exc)
    if line > len(lines):
        return False, "line %d is past the end of %s (%d lines)" % (line, path, len(lines))
    ok, reason = quote_matches(lines, line, finding["evidence"]["quote"])
    return ok, "%s: %s" % (path, reason)


# --------------------------------------------------------------------------
# Disposition (RV4)
# --------------------------------------------------------------------------


def _rows_after_alert(finding, where):
    """The table rows below `human_action`. Returns (outcome, reason)."""
    if finding["security"] and finding["breaks_relied_behaviour"]:
        return FORK, "security problem whose fix changes behaviour users rely on: real fork, stop"
    if finding["security"]:
        if where == WHERE_OUTSIDE:
            return FIX, "security problem: fix; outside the plan, listed under security fixes outside the plan"
        return FIX, "security problem: fix"
    if finding["matters"] == "no":
        return ADVISORY, "doesn't matter: advisory"
    if where == WHERE_BRANCH:
        return FIX, "matters, in a file created or changed on this branch: fix (never deferred)"
    if where == WHERE_PLAN_AREA:
        return FIX_RULING, "matters, in older code inside the plan's area: fix, as a ruling"
    return DEFER, "matters, in older code outside the plan's area: defer, file an issue (FL12)"


def dispose_finding(view, finding, area):
    """Disposition for one (schema-valid) finding. Its id is assigned later."""
    reported = finding["location"]
    try:
        raw_path, line = parse_location(reported)
        path = view.canonical(raw_path)
        location = "%s:%d" % (path, line)
        where = view.where(path, area)
        ok, evidence_reason = check_evidence(view, path, line, finding)
    except ValueError as exc:
        path, line, location, where = reported, 0, reported, WHERE_OUTSIDE
        ok, evidence_reason = False, str(exc)
    record = {
        "id": None,
        "location": location,
        "reported_location": reported,
        "summary": finding["summary"],
        "effect": finding["effect"],
        "severity": finding["severity"],
        "matters": finding["matters"],
        "reason": finding["reason"],
        "security": finding["security"],
        "human_action": finding["human_action"],
        "breaks_relied_behaviour": finding["breaks_relied_behaviour"],
        "evidence_ok": ok,
        "where": where,
        "disposition": None,
        "follow_on": None,
        "outcome": None,
        "stop": False,
        "unverified": False,
        "security_outside_plan": False,
        "reasons": [],
        "_path": path,
        "_line": line,
        "_quote": finding["evidence"]["quote"],
    }
    if not ok:
        record["disposition"] = record["outcome"] = ADVISORY
        record["unverified"] = True
        record["reasons"] = ["unverified evidence: %s" % evidence_reason]
        return record
    reasons = []
    outcome, reason = _rows_after_alert(finding, where)
    if finding["human_action"]:
        record["disposition"] = ALERT
        record["follow_on"] = outcome
        reasons.append("needs an action only a human can take: alert (FL8), then the rows below")
    else:
        record["disposition"] = outcome
    reasons.append(reason)
    record["outcome"] = outcome
    record["stop"] = outcome == FORK
    record["security_outside_plan"] = bool(finding["security"]) and outcome == FIX and where == WHERE_OUTSIDE
    if outcome == DEFER and where == WHERE_BRANCH:  # guard: never reachable by the table
        raise DisposeError("internal error: deferral of %s, which is on the branch; report this temper bug" % location)
    record["reasons"] = reasons
    return record


# --------------------------------------------------------------------------
# Round state
# --------------------------------------------------------------------------

_ENTRY_FIELDS = {
    "base_id": str,
    "path": str,
    "line": int,
    "location": str,
    "summary": str,
    "first_round": int,
    "last_reported_round": int,
    "status": str,
}


def _empty_state():
    return {"version": 2, "round": 0, "findings": {}, "deferrals": []}


def _state_error(path, what):
    return DisposeError(
        "round state %s is malformed (%s); restore it from the run, or delete it to start a fresh round "
        "count (findings will get new first rounds)" % (path, what)
    )


def _check_state(state, path):
    if not isinstance(state, dict):
        raise _state_error(path, "not a JSON object")
    if not isinstance(state.get("round"), int) or isinstance(state.get("round"), bool) or state["round"] < 0:
        raise _state_error(path, "'round' is not a non-negative integer")
    if not isinstance(state.get("findings"), dict):
        raise _state_error(path, "'findings' is not an object")
    state.setdefault("deferrals", [])
    if not isinstance(state["deferrals"], list) or not all(
        isinstance(d, dict) and isinstance(d.get("id"), str) for d in state["deferrals"]
    ):
        raise _state_error(path, "'deferrals' is not a list of objects with an 'id'")
    for fid, entry in state["findings"].items():
        if not isinstance(entry, dict):
            raise _state_error(path, "finding %r is not an object" % fid)
        for field, kind in _ENTRY_FIELDS.items():
            value = entry.get(field)
            if not isinstance(value, kind) or isinstance(value, bool):
                raise _state_error(path, "finding %r has no valid %r" % (fid, field))
        if not isinstance(entry.get("quote", ""), str):
            raise _state_error(path, "finding %r has no valid 'quote'" % fid)
        if entry["status"] not in ("open", "resolved"):
            raise _state_error(path, "finding %r has status %r" % (fid, entry["status"]))
        if entry["last_reported_round"] > state["round"]:
            raise _state_error(path, "finding %r was reported after the current round" % fid)
    return state


def load_state(path):
    if path is None or not os.path.exists(path):
        return _empty_state()
    try:
        with open(path, encoding="utf-8") as fh:
            state = json.load(fh)
    except (OSError, ValueError) as exc:
        raise DisposeError(
            "cannot read round state %s (%s); fix or delete the file to start a fresh round count" % (path, exc)
        )
    return _check_state(state, path)


def save_state(path, state):
    if path is None:
        return
    tmp = path + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(state, fh, indent=2, sort_keys=True)
            fh.write("\n")
        os.replace(tmp, path)
    except OSError as exc:
        raise DisposeError("cannot write round state %s (%s); check the path and its permissions" % (path, exc))


def _quote_lines(quote):
    return [x for x in (_normalise_ws(l) for l in (quote or "").splitlines()) if x]


def _quotes_overlap(a, b):
    """True when some line of one quote appears in the other quote."""
    la, lb = _quote_lines(a), _quote_lines(b)
    ja, jb = " ".join(la), " ".join(lb)
    return any(x in jb for x in la) or any(x in ja for x in lb)


def _quote_similarity(a, b):
    if _quote_lines(a) == _quote_lines(b):
        return 2
    return 1 if _quotes_overlap(a, b) else 0


def _match_group(now, prior):
    """Pair this round's findings with earlier ones in one file+summary group.

    `now` is a list of (index, line, quote); `prior` of (id, line, quote).
    Equal counts pair by line order, but a pair whose quotes share no line is
    two different defects (new + resolved). Unequal counts pair by quote
    similarity, then nearest line; the extras are new (or resolved).
    Returns {index: id}.
    """
    if not now or not prior:
        return {}
    if len(now) == len(prior):
        pairs = zip(sorted(now, key=lambda x: (x[1], x[0])), sorted(prior, key=lambda x: (x[1], x[0])))
        return {n[0]: p[0] for n, p in pairs if _quotes_overlap(n[2], p[2])}
    scored = sorted(
        (-_quote_similarity(n[2], p[2]), abs(n[1] - p[1]), n[0], p[0])
        for n in now
        for p in prior
    )
    out, used = {}, set()
    for _, _, i, fid in scored:
        if i not in out and fid not in used:
            out[i] = fid
            used.add(fid)
    return out


def _assign_ids(state, records):
    """Give each record its id, matching findings from earlier rounds.

    Identity is file plus summary hash; the line and quote only tell apart
    several same-summary findings in one file (see _match_group). Findings are
    matched first against the group's open findings, then leftovers against
    its resolved ones (which reopen).
    """
    groups = {}
    for i, rec in enumerate(records):
        base = "%s#%s" % (rec["_path"], _summary_hash(rec["summary"]))
        rec["_base_id"] = base
        groups.setdefault(base, []).append(i)
    used = set()
    for base, idxs in groups.items():
        entries = [(fid, e) for fid, e in state["findings"].items() if e["base_id"] == base]
        remaining = [(i, records[i]["_line"], records[i]["_quote"]) for i in idxs]
        for status in ("open", "resolved"):
            prior = [(fid, e["line"], e.get("quote", "")) for fid, e in entries if e["status"] == status]
            for i, fid in _match_group(remaining, prior).items():
                records[i]["id"] = fid
                used.add(fid)
            remaining = [r for r in remaining if records[r[0]]["id"] is None]
    for rec in records:
        if rec["id"] is None:
            base, n = rec["_base_id"], 1
            fid = base
            while fid in state["findings"] or fid in used:
                n += 1
                fid = "%s-%d" % (base, n)
            rec["id"] = fid
            used.add(fid)


def _update_state(state, records):
    state["version"] = 2
    state["round"] += 1
    rnd = state["round"]
    reported = set()
    for rec in records:
        reported.add(rec["id"])
        entry = state["findings"].get(rec["id"])
        if entry is None:
            entry = {"first_round": rnd, "resolved_round": None}
            state["findings"][rec["id"]] = entry
        entry.update(
            {
                "base_id": rec["_base_id"],
                "path": rec["_path"],
                "line": rec["_line"],
                "quote": rec["_quote"],
                "location": rec["location"],
                "summary": rec["summary"],
                "last_reported_round": rnd,
                "status": "open",
                "resolved_round": None,
                "disposition": rec["disposition"],
                "outcome": rec["outcome"],
            }
        )
        rec["first_round"] = entry["first_round"]
        if rec["outcome"] == DEFER and rec["id"] not in [d["id"] for d in state["deferrals"]]:
            state["deferrals"].append({"id": rec["id"], "round": rnd, "location": rec["location"], "summary": rec["summary"]})
    resolved = []
    for fid, entry in state["findings"].items():
        if fid not in reported and entry["status"] == "open":
            entry["status"] = "resolved"
            entry["resolved_round"] = rnd
            resolved.append(fid)
    return sorted(resolved)


def mark_resolved(state, fid):
    """Mark a finding resolved; refused unless a later review no longer reports it."""
    entry = state["findings"].get(fid)
    if entry is None:
        raise DisposeError("no finding %r in the round state; check the id against the dispose output" % fid)
    if entry["last_reported_round"] >= state["round"]:
        raise DisposeError(
            "finding %s is still reported by the latest review (round %d); it can be resolved only after "
            "a new review no longer reports it: run the review again, then temper_dispose.py dispose"
            % (fid, state["round"])
        )
    entry["status"] = "resolved"
    if entry.get("resolved_round") is None:
        entry["resolved_round"] = entry["last_reported_round"] + 1
    return entry


# --------------------------------------------------------------------------
# Top level
# --------------------------------------------------------------------------


def dispose(verdict, repo, base, area=(), state_path=None, defer=(), since=None):
    """Dispose every finding in `verdict`. Returns the output document.

    `since` is the commit the change under review starts at (default `base`): a quote may match
    lines removed since it (RV3).

    `defer` lists finding ids the caller asks to defer. A deferral is allowed
    only where the table itself defers (older code outside the plan's area);
    deferring a finding located on the branch is an error.
    """
    errors = validate_verdict(verdict)
    if errors:
        raise DisposeError(
            "invalid verdict (schemas/verdict.json): %s; resume the reviewer once with this error (RV2.5)"
            % "; ".join(errors)
        )
    area = _check_area(area)
    state = load_state(state_path)
    view = RepoView(repo, base, since)
    records = [dispose_finding(view, f, area) for f in verdict["findings"]]
    _assign_ids(state, records)
    by_id = {r["id"]: r for r in records}
    for fid in defer:
        rec = by_id.get(fid)
        if rec is None:
            raise DisposeError("cannot defer %r: no such finding in this verdict; use an id from the dispose output" % fid)
        if rec["where"] == WHERE_BRANCH:
            raise DisposeError(
                "cannot defer %s: it is located in %s, a file created or changed on this branch, and must be "
                "fixed (RV4); remove --defer %s" % (fid, rec["_path"], fid)
            )
        if rec["outcome"] != DEFER:
            raise DisposeError(
                "cannot defer %s: deferral is allowed only for defects that matter in older code outside the "
                "plan's area, and this finding's outcome is %s (RV4); remove --defer %s" % (fid, rec["outcome"], fid)
            )
    resolved = _update_state(state, records)
    save_state(state_path, state)
    for rec in records:
        for key in ("_path", "_line", "_base_id", "_quote"):
            rec.pop(key, None)
    return {
        "round": state["round"],
        "dispositions": records,
        "security_fixes_outside_plan": [r for r in records if r["security_outside_plan"]],
        "alerts": [r["id"] for r in records if r["disposition"] == ALERT],
        "deferrals": [r["id"] for r in records if r["outcome"] == DEFER],
        "stop": any(r["stop"] for r in records),
        "resolved": resolved,
    }


def _read_json(path, what, fix):
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError) as exc:
        raise DisposeError("cannot read %s %s (%s); %s" % (what, path, exc, fix))


def main(argv=None):
    parser = argparse.ArgumentParser(description="Evidence gate and disposition for reviewer verdicts.")
    sub = parser.add_subparsers(dest="command", required=True)
    d = sub.add_parser("dispose", help="dispose a verdict's findings")
    d.add_argument("--verdict", required=True, help="verdict JSON file (schemas/verdict.json)")
    d.add_argument("--repo", required=True, help="path to the repo under review")
    d.add_argument("--base", required=True, help="the branch's base commit")
    d.add_argument("--state", required=True, help="round-state JSON file (created if missing)")
    d.add_argument("--area", action="append", default=[], help="a path glob of the plan's area (repeatable; at least one required)")
    d.add_argument("--defer", action="append", default=[], help="a finding id to defer (repeatable)")
    r = sub.add_parser("resolve", help="mark a finding resolved")
    r.add_argument("--state", required=True)
    r.add_argument("--id", required=True)
    args = parser.parse_args(argv)
    try:
        if args.command == "dispose":
            verdict = _read_json(args.verdict, "verdict", "check the --verdict path and that the reviewer wrote JSON")
            out = dispose(verdict, args.repo, args.base, args.area, args.state, args.defer)
        else:
            if not os.path.exists(args.state):
                raise DisposeError("round state %s does not exist; pass the --state file used by dispose" % args.state)
            state = load_state(args.state)
            entry = mark_resolved(state, args.id)
            save_state(args.state, state)
            out = {"id": args.id, "status": entry["status"], "resolved_round": entry["resolved_round"]}
    except DisposeError as exc:
        print("temper_dispose: error: %s" % exc, file=sys.stderr)
        return 1
    json.dump(out, sys.stdout, indent=2)
    sys.stdout.write("\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
