#!/usr/bin/env python3
"""temper_memory: the project constraints file (docs/temper/constraints.md).

Constraints are durable rules that, if broken, produce a defect. The file is
edited only through this script's add / edit / remove commands, which apply
the authoring tests and write an approval marker for every change. The check
command validates the file's format and detects a direct edit that has no
marker.

Authoring tests (DM7). Two are mechanical and checked here:
  has-reason   the 'because' field states a reason (at least 4 words);
  not-in-spec  the rule's text does not already appear verbatim in a spec.
Four are judgment calls and need the user's approval, passed explicitly with
--user-approved (a comma list of the names): specific, checkable, durable,
not-obvious. Every refusal names the test that failed.

Other refusals: the cap of 12 constraints, per-field word budgets, a duplicate
id or a duplicate rule, and a malformed field. Word budgets apply when a rule
is written: add checks every field, edit only the fields it changes. On read
(check, and the check before every brief) a field over its budget is a
warning that never fails the check.

Markers: each approved change writes one JSON file into the marker directory
(default: constraints.approved/ beside the constraints file, committed with the
repo so a fresh clone still checks clean). The file name is a hash of the change
(action, id, content hash before and after). check accepts the current file
only if its content hash equals the 'after' hash of some marker. Setup's
adoption of a forge repo writes one 'adopt' marker that records the file as it
stands and each adopted rule's id (docs-model DM7.3).

With no --file, the file is <docs_root>/constraints.md, docs_root read from
temper.toml at the repo's top level (docs/temper when there is none).

Python 3 standard library only. Every error names its fix.
"""
import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
from dataclasses import dataclass, replace

CAP = 12
FIELDS = ("id", "rule", "scope", "because", "source")
LABELS = {"rule": "Rule", "scope": "Scope", "because": "Because", "source": "Source"}
WORD_BUDGETS = {"rule": 30, "scope": 12, "because": 60, "source": 25}
ID_MAX = 40
ID_RE = re.compile(r"^[a-z0-9]+(-[a-z0-9]+)*$")
MIN_REASON_WORDS = 4
JUDGMENT_TESTS = ("specific", "checkable", "durable", "not-obvious")
MECHANICAL_TESTS = ("has-reason", "not-in-spec")
DEFAULT_DOCS_ROOT = "docs/temper"  # when temper.toml is absent (DM7.1)
CONFIG_FILE = "temper.toml"
DEFAULT_FILE = DEFAULT_DOCS_ROOT + "/constraints.md"
MARKER_DIR_NAME = "constraints.approved"  # sits beside the constraints file, committed with the repo
DEFAULT_SPECS_DIR = DEFAULT_DOCS_ROOT + "/specs"

_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")
_HEADING_RE = re.compile(r"^## (.+)$")
_TITLE_RE = re.compile(r"^# \S.*$")  # an optional '# Title' line before the first record (setup writes one)
_FIELD_RE = re.compile(r"^\*\*(Rule|Scope|Because|Source):\*\* ?(.*)$")


class ConstraintError(Exception):
    """A refusal or a format failure. The message names the cause and the fix.
    ``tests`` lists the authoring test names (or other check names) that failed."""

    def __init__(self, message, tests=()):
        super().__init__(message)
        self.tests = tuple(tests)


@dataclass(frozen=True)
class Constraint:
    id: str
    rule: str
    scope: str
    because: str
    source: str


def _norm(text):
    return " ".join(text.lower().split()).rstrip(".")


def _sha(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


# ---------------------------------------------------------------- format


def render_constraints(records):
    """The canonical file text: one '## id' block per constraint, blocks
    separated by a blank line. parse_constraints is its exact inverse."""
    blocks = []
    for r in records:
        lines = ["## {}".format(r.id)]
        for f in FIELDS[1:]:
            lines.append("**{}:** {}".format(LABELS[f], getattr(r, f)))
        blocks.append("\n".join(lines) + "\n")
    return "\n".join(blocks)


def parse_constraints(text):
    """Strict parse. Fails loud on the first line it cannot read, naming the
    line number and the fix. Field values are not budget-checked here; that is
    validate_records' job, so every defect is reported in one pass.

    One '# Title' line may come first (setup scaffolds a file holding only
    that title); a file with a title and no records parses as empty."""
    records = []
    titled = False
    current = None
    start = 0
    seen_ids = {}

    def flush():
        if current is None:
            return
        missing = [f for f in FIELDS if f not in current]
        if missing:
            raise ConstraintError(
                "line {}: constraint '{}' is missing {}. Add the missing "
                "'**Label:** value' line(s) under its heading, or remove the "
                "whole record with: temper_memory.py remove {}".format(
                    start, current["id"], ", ".join(missing), current["id"]),
                tests=("format",),
            )
        records.append(Constraint(**{f: current[f] for f in FIELDS}))

    for lineno, line in enumerate(text.splitlines(), start=1):
        if line.strip() == "":
            continue
        if not titled and current is None and not records and _TITLE_RE.match(line):
            titled = True
            continue
        m = _HEADING_RE.match(line)
        if m:
            flush()
            cid = m.group(1)
            if cid in seen_ids:
                raise ConstraintError(
                    "line {}: duplicate constraint id '{}' (first at line {}). "
                    "Rename one heading, or remove one with: temper_memory.py "
                    "remove {}".format(lineno, cid, seen_ids[cid], cid),
                    tests=("format",),
                )
            seen_ids[cid] = lineno
            current = {"id": cid}
            start = lineno
            continue
        m = _FIELD_RE.match(line)
        if m and current is not None:
            name = m.group(1).lower()
            if name in current:
                raise ConstraintError(
                    "line {}: duplicate '{}' field in constraint '{}'. Keep one "
                    "'**{}:**' line and delete the other.".format(
                        lineno, name, current["id"], LABELS[name]),
                    tests=("format",),
                )
            current[name] = m.group(2)
            continue
        raise ConstraintError(
            "line {}: unreadable line {!r}. Expected one '# Title' line first, then '## <id>' or "
            "'**Rule|Scope|Because|Source:** <value>' under a heading. Restore "
            "the line to that form, or make the change with temper_memory.py "
            "instead of editing the file by hand.".format(lineno, line),
            tests=("format",),
        )
    flush()
    return records


def budget_defects(record, fields=None):
    """Fields of ``record`` over their word budget, as '[word-budget] ...'
    messages naming the rule and its edit command. ``fields``: check only
    these (an edit checks the fields it changes); None checks every field."""
    out = []
    for f, budget in WORD_BUDGETS.items():
        if fields is not None and f not in fields:
            continue
        words = len(getattr(record, f).split())
        if words > budget:
            out.append(
                "[word-budget] constraint '{}': field '{}' has {} words, over its "
                "{}-word budget. Shorten it with: temper_memory.py edit {} --{} "
                "<value>.".format(record.id, f, words, budget, record.id, f)
            )
    return out


def budget_warnings(records):
    """On read, a field over its budget is a warning, never a failure (DM7.2)."""
    return [d for r in records for d in budget_defects(r)]


def validate_records(records):
    """Every failing defect in the set, in one pass: the cap, id form and
    length, required fields, control characters, duplicate ids and duplicate
    rules. Word budgets are not here: they are checked when a rule is written
    (authoring_failures) and only warned about on read (budget_warnings).
    Returns a list of messages (empty when clean)."""
    defects = []
    if len(records) > CAP:
        defects.append(
            "[cap] constraints.md holds {} constraints, over the cap of {}. "
            "Retire one with: temper_memory.py remove <id>, then add this "
            "rule again.".format(len(records), CAP)
        )
    seen_ids = set()
    seen_rules = {}
    for r in records:
        where = "constraint '{}'".format(r.id)
        if not ID_RE.match(r.id) or len(r.id) > ID_MAX:
            defects.append(
                "[format] {}: id must be kebab-case, lowercase letters, digits "
                "and single hyphens, at most {} characters. Rename it with "
                "temper_memory.py remove and add.".format(where, ID_MAX)
            )
        if r.id in seen_ids:
            defects.append("[format] {}: duplicate id.".format(where))
        seen_ids.add(r.id)
        for f in FIELDS:
            value = getattr(r, f)
            if not value.strip():
                defects.append(
                    "[format] {}: field '{}' is empty. Fill it in with: "
                    "temper_memory.py edit {} --{} <value>".format(where, f, r.id, f)
                )
            elif _CONTROL_RE.search(value):
                defects.append(
                    "[format] {}: field '{}' contains a control character; "
                    "each field must be one line. Remove it with "
                    "temper_memory.py edit {} --{} <value>.".format(where, f, r.id, f)
                )
        key = _norm(r.rule)
        if key in seen_rules:
            defects.append(
                "[not-duplicate] {}: its rule repeats constraint '{}'. Remove "
                "one with temper_memory.py remove.".format(where, seen_rules[key])
            )
        else:
            seen_rules[key] = r.id
    return defects


# ---------------------------------------------------------------- authoring


def _spec_text(specs_dir):
    if not specs_dir or not os.path.isdir(specs_dir):
        return ""
    chunks = []
    for root, _dirs, files in os.walk(specs_dir):
        for name in sorted(files):
            if name.endswith(".md"):
                with open(os.path.join(root, name), encoding="utf-8") as fh:
                    chunks.append(fh.read())
    return _norm("\n".join(chunks))


def authoring_failures(candidate, existing, approved, specs_dir, editing=False, changed=None):
    """Run the six authoring tests and the format rules on a candidate that
    would sit beside ``existing``. Returns a list of (test, message); empty
    means the candidate passes. ``approved`` is a set of judgment-test names
    the user has approved. ``editing`` means the candidate replaces the
    existing record with the same id, so that id is not a collision.
    ``changed``: the fields an edit changes; only those are held to their word
    budget (None, as for an add: every field)."""
    failures = []
    others = [r for r in existing if r.id != candidate.id]

    for defect in validate_records([candidate]) + budget_defects(candidate, changed):
        tag, msg = defect[1:].split("] ", 1)
        failures.append((tag, msg))
    if not editing and any(r.id == candidate.id for r in existing):
        failures.append(("format", "constraint '{}' already exists. Use "
                         "temper_memory.py edit {} to change it.".format(
                             candidate.id, candidate.id)))
    for other in others:
        if _norm(other.rule) == _norm(candidate.rule):
            failures.append(("not-duplicate", "its rule repeats constraint "
                             "'{}'. Edit that one instead, or drop this "
                             "rule.".format(other.id)))
            break

    # has-reason (mechanical)
    if len(candidate.because.split()) < MIN_REASON_WORDS:
        failures.append(("has-reason", "test 'has-reason' failed: 'because' "
                         "must state a reason of at least {} words. Say why "
                         "breaking this rule is a defect.".format(MIN_REASON_WORDS)))

    # not-in-spec (mechanical): the rule's text is not already written in a spec
    rule_key = _norm(candidate.rule)
    if rule_key and rule_key in _spec_text(specs_dir):
        failures.append(("not-in-spec", "test 'not-in-spec' failed: this rule "
                         "already appears in the specs under {}. The spec is "
                         "the source; drop this constraint.".format(specs_dir)))

    # judgment tests: the user must approve each one explicitly
    for test in JUDGMENT_TESTS:
        if test not in approved:
            failures.append((test, "test '{}' is a judgment test and needs the "
                             "user's approval. Ask the user at the approval gate "
                             "whether the rule passes it, then re-run with "
                             "--user-approved {}.".format(test, test)))
    return failures


def _refuse(candidate_id, failures):
    tests = []
    lines = []
    for test, msg in failures:
        if test not in tests:
            tests.append(test)
        lines.append("  - [{}] {}".format(test, msg))
    raise ConstraintError(
        "refused constraint '{}': failed authoring test(s): {}.\n{}".format(
            candidate_id, ", ".join(tests), "\n".join(lines)),
        tests=tests,
    )


def parse_approval(value):
    """Parse --user-approved. Only judgment tests can be approved."""
    if not value:
        return frozenset()
    names = [n.strip() for n in value.split(",") if n.strip()]
    for n in names:
        if n in MECHANICAL_TESTS:
            raise ConstraintError(
                "--user-approved names '{}', which the script checks itself and "
                "needs no approval. Approve only: {}.".format(n, ", ".join(JUDGMENT_TESTS)),
                tests=(n,),
            )
        if n not in JUDGMENT_TESTS:
            raise ConstraintError(
                "--user-approved names unknown test '{}'. Valid judgment tests: "
                "{}.".format(n, ", ".join(JUDGMENT_TESTS)),
                tests=(n,),
            )
    return frozenset(names)


# ---------------------------------------------------------------- files and markers


def marker_dir_for(path):
    """The default marker directory: beside the constraints file."""
    return os.path.join(os.path.dirname(os.path.abspath(path)), MARKER_DIR_NAME)


def _read(path):
    if not os.path.exists(path):
        return ""
    with open(path, encoding="utf-8", newline="") as fh:
        return fh.read()


def _write_atomic(path, text):
    directory = os.path.dirname(os.path.abspath(path))
    os.makedirs(directory, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=directory, prefix=".constraints-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as fh:
            fh.write(text)
        os.replace(tmp, path)
    except BaseException:
        if os.path.exists(tmp):
            os.remove(tmp)
        raise


def load_constraints(path):
    return parse_constraints(_read(path))


def _save(path, records):
    text = render_constraints(records)
    if not records:
        if os.path.exists(path):
            os.remove(path)
        return ""
    _write_atomic(path, text)
    return text


def marker_content(body, approved=()):
    """(file name, file text) for a marker body. The name is the hash of the
    change (the body before approved_tests and key are added)."""
    key = _sha(json.dumps(body, sort_keys=True))
    body = dict(body, approved_tests=sorted(approved), key=key)
    return key + ".json", json.dumps(body, indent=2, sort_keys=True) + "\n"


def write_marker(marker_dir, action, cid, before_text, after_text, approved):
    """Record one approved change. The file name is the hash of the change."""
    name, text = marker_content({
        "action": action,
        "id": cid,
        "before": _sha(before_text),
        "after": _sha(after_text),
    }, approved)
    os.makedirs(marker_dir, exist_ok=True)
    path = os.path.join(marker_dir, name)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(text)
    return path


def adoption_marker(text):
    """The adoption marker (DM7.3) for a constraints file adopted as it stands:
    (file name, file text). It records the file's hash as approved and each
    adopted rule's id, so a later emptying or deletion is caught as a direct
    edit. Raises ConstraintError when the file can't be parsed."""
    records = parse_constraints(text)
    return marker_content({
        "action": "adopt",
        "ids": [r.id for r in records],
        "before": _sha(text),
        "after": _sha(text),
    })


def has_markers(marker_dir):
    """Does the marker directory hold any marker at all?"""
    return os.path.isdir(marker_dir) and any(n.endswith(".json") for n in os.listdir(marker_dir))


def _marker_afters(marker_dir):
    afters = set()
    if not os.path.isdir(marker_dir):
        return afters
    for name in os.listdir(marker_dir):
        if not name.endswith(".json"):
            continue
        try:
            with open(os.path.join(marker_dir, name), encoding="utf-8") as fh:
                afters.add(json.load(fh)["after"])
        except (OSError, ValueError, KeyError):
            continue
    return afters


def _marker_live_ids(marker_dir):
    """Ids the markers record as added (or adopted) more often than removed:
    entries the file should still hold."""
    net = {}
    if not os.path.isdir(marker_dir):
        return []
    for name in os.listdir(marker_dir):
        if not name.endswith(".json"):
            continue
        try:
            with open(os.path.join(marker_dir, name), encoding="utf-8") as fh:
                body = json.load(fh)
            action = body["action"]
            if action == "adopt":
                if not isinstance(body["ids"], list):
                    continue
                ids = [cid for cid in body["ids"] if isinstance(cid, str)]
            else:
                ids = [body["id"]]
        except (OSError, ValueError, KeyError, TypeError):
            continue
        step = {"add": 1, "adopt": 1, "remove": -1}.get(action, 0)
        for cid in ids:
            net[cid] = net.get(cid, 0) + step
    return sorted(cid for cid, n in net.items() if n > 0)


# ---------------------------------------------------------------- operations


def add_constraint(path, candidate, approved, marker_dir=None, specs_dir=DEFAULT_SPECS_DIR):
    marker_dir = marker_dir or marker_dir_for(path)
    before = _read(path)
    existing = parse_constraints(before)
    if len(existing) >= CAP:
        raise ConstraintError(
            "refused constraint '{}': constraints.md already holds {} constraints, "
            "the cap. Retire one first with: temper_memory.py remove <id> "
            "(current ids: {}).".format(candidate.id, CAP,
                                        ", ".join(r.id for r in existing)),
            tests=("cap",),
        )
    failures = authoring_failures(candidate, existing, approved, specs_dir)
    if failures:
        _refuse(candidate.id, failures)
    updated = existing + [candidate]
    after_text = render_constraints(updated)
    write_marker(marker_dir, "add", candidate.id, before, after_text, approved)
    _save(path, updated)
    return candidate


def edit_constraint(path, cid, changes, approved, marker_dir=None, specs_dir=DEFAULT_SPECS_DIR):
    marker_dir = marker_dir or marker_dir_for(path)
    before = _read(path)
    existing = parse_constraints(before)
    current = _find(existing, cid, path)
    changes = {k: v for k, v in changes.items() if v is not None}
    if not changes:
        raise ConstraintError(
            "nothing to edit for constraint '{}': pass at least one of --rule, "
            "--scope, --because, --source.".format(cid),
            tests=("format",),
        )
    candidate = replace(current, **changes)
    failures = authoring_failures(candidate, existing, approved, specs_dir, editing=True,
                                  changed=set(changes))
    if failures:
        _refuse(cid, failures)
    updated = [candidate if r.id == cid else r for r in existing]
    after_text = render_constraints(updated)
    write_marker(marker_dir, "edit", cid, before, after_text, approved)
    _save(path, updated)
    return candidate


def remove_constraint(path, cid, marker_dir=None):
    marker_dir = marker_dir or marker_dir_for(path)
    before = _read(path)
    existing = parse_constraints(before)
    _find(existing, cid, path)
    updated = [r for r in existing if r.id != cid]
    after_text = render_constraints(updated)
    write_marker(marker_dir, "remove", cid, before, after_text, frozenset())
    _save(path, updated)


def _find(records, cid, path):
    for r in records:
        if r.id == cid:
            return r
    raise ConstraintError(
        "no constraint with id '{}' in {}. List the ids with: grep '^## ' {}".format(
            cid, path, path),
        tests=("format",),
    )


ADOPTION_HINT = ("if this repo was adopted from forge, run setup again; it shows the rules and "
                 "records them as approved")


def check_constraints(path, marker_dir=None):
    """Format check plus direct-edit detection. Returns a list of problems;
    empty means the file is valid and every change has a marker. A field over
    its word budget is not a problem here: see check_report."""
    return check_report(path, marker_dir)[0]


def check_report(path, marker_dir=None):
    """(problems, warnings). Problems fail the check: format, the cap,
    duplicate ids or rules, a direct edit. Warnings never do: a field over its
    word budget (DM7.2)."""
    marker_dir = marker_dir or marker_dir_for(path)
    text = _read(path)
    records = []
    if text.strip():
        try:
            records = parse_constraints(text)
        except ConstraintError as exc:
            return ["[format] " + str(exc)], []
    return _check_records(path, marker_dir, text, records), budget_warnings(records)


def _check_records(path, marker_dir, text, records):
    if not records:  # missing, empty, or a title and no entries: fine, unless the markers say entries should be there
        live = _marker_live_ids(marker_dir)
        if live:
            state = "is missing" if not os.path.exists(path) else "has no constraints"
            how = "deleted the file" if not os.path.exists(path) else "emptied the file"
            return [
                "[direct-edit] {} {}, but the approval markers in {} record {} "
                "as added and never removed. Someone {} by hand. Restore the "
                "entries (git checkout -- {}), or retire each with temper_memory.py remove "
                "<id>, which writes the marker.".format(path, state, marker_dir, ", ".join(live), how, path)
            ]
        return []
    problems = list(validate_records(records))
    if _sha(text) not in _marker_afters(marker_dir):
        hint = ""
        if not has_markers(marker_dir):
            hint = " There are no markers at all: {}.".format(ADOPTION_HINT)
        problems.append(
            "[direct-edit] {} changed with no approval marker in {}. Someone "
            "edited the file by hand. Revert that edit, or make the change with "
            "temper_memory.py add, edit or remove, which writes the marker. If "
            "the markers were never written on this machine (the directory is "
            "git-ignored), re-run the change through the script.{}".format(path, marker_dir, hint)
        )
    return problems


def adoption_report(path, marker_dir=None):
    """What setup's adoption does with the constraints file (DM7.3), for both
    the preview and the apply step. Changes nothing. Returns a dict:
      file      the constraints file;
      records   the rules adopted as approved (empty when no marker is written);
      marker    (file name, file text) of the adoption marker, or None;
      reason    why no marker: 'no-rules', 'has-markers', 'unparseable', or None;
      problems  what the check would still fail on once the marker is written
                (or, with no marker to write, what it fails on now);
      warnings  fields over their word budget (never fail the check)."""
    marker_dir = marker_dir or marker_dir_for(path)
    text = _read(path)
    report = {"file": path, "marker_dir": marker_dir, "records": [], "marker": None,
              "reason": None, "problems": [], "warnings": []}
    try:
        records = parse_constraints(text) if text.strip() else []
    except ConstraintError as exc:
        report.update(reason="unparseable", problems=["[format] " + str(exc)])
        return report
    report["warnings"] = budget_warnings(records)
    if has_markers(marker_dir):
        report.update(reason="has-markers", problems=check_report(path, marker_dir)[0])
        return report
    if not records:
        report["reason"] = "no-rules"
        return report
    report.update(records=records, marker=adoption_marker(text),
                  problems=list(validate_records(records)))
    return report


# ---------------------------------------------------------------- CLI


def _common_parser(suppress_defaults):
    # Subparsers suppress their defaults so that an option given before the
    # subcommand (temper_memory.py --file X add ...) is not overwritten by the
    # subparser's own default.
    d = (lambda value: argparse.SUPPRESS) if suppress_defaults else (lambda value: value)
    p = argparse.ArgumentParser(add_help=False)
    p.add_argument("--file", default=d(None),
                   help="constraints file (default: <docs_root>/constraints.md, docs_root from "
                        "temper.toml at the repo's top level, else docs/temper)")
    p.add_argument("--marker-dir", default=d(None),
                   help="approval marker directory (default: constraints.approved/ beside --file)")
    p.add_argument("--specs-dir", default=d(None),
                   help="spec directory for the not-in-spec test (default: <docs_root>/specs)")
    return p


def build_parser():
    parser = argparse.ArgumentParser(prog="temper_memory.py",
                                     parents=[_common_parser(False)],
                                     description=__doc__.split("\n")[1])
    sub = parser.add_subparsers(dest="command", required=True)
    common = _common_parser(True)

    add = sub.add_parser("add", parents=[common], help="add a constraint (needs approval)")
    add.add_argument("--id", required=True)
    add.add_argument("--rule", required=True)
    add.add_argument("--because", required=True)
    add.add_argument("--source", required=True)
    add.add_argument("--scope", default="repo")
    add.add_argument("--user-approved", default="",
                     help="comma list of judgment tests the user approved: "
                          + ",".join(JUDGMENT_TESTS))

    edit = sub.add_parser("edit", parents=[common], help="change fields of a constraint (needs approval)")
    edit.add_argument("id")
    edit.add_argument("--rule")
    edit.add_argument("--scope")
    edit.add_argument("--because")
    edit.add_argument("--source")
    edit.add_argument("--user-approved", default="",
                      help="comma list of judgment tests the user approved: "
                           + ",".join(JUDGMENT_TESTS))

    remove = sub.add_parser("remove", parents=[common], help="remove a constraint")
    remove.add_argument("id")

    sub.add_parser("check", parents=[common], help="format check and direct-edit detection")
    return parser


def _toplevel(cwd=None):
    """The repo's top level; outside a git repo the folder itself stands in."""
    cwd = os.path.abspath(cwd or os.getcwd())
    try:
        proc = subprocess.run(["git", "rev-parse", "--show-toplevel"], cwd=cwd,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              universal_newlines=True)
    except OSError:
        return cwd
    top = proc.stdout.strip()
    return top if proc.returncode == 0 and top else cwd


def docs_root(top):
    """docs_root from <top>/temper.toml (DEFAULT_DOCS_ROOT when there is none).
    A temper.toml that can't be read is an error that names the fix."""
    path = os.path.join(top, CONFIG_FILE)
    if not os.path.exists(path):
        return DEFAULT_DOCS_ROOT
    fix = ("fix {} (valid TOML; docs_root = \"<folder>\"), or pass --file and "
           "--specs-dir".format(path))
    try:
        import tomllib
    except ImportError:
        raise ConstraintError("reading {} needs Python 3.11 or newer (tomllib); run "
                              "temper_memory.py with python3.11+, or pass --file and "
                              "--specs-dir".format(path), tests=("config",))
    try:
        with open(path, "rb") as fh:
            data = tomllib.loads(fh.read().decode("utf-8"))
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        raise ConstraintError("cannot read {} ({}); {}".format(path, exc, fix), tests=("config",))
    value = data.get("docs_root", DEFAULT_DOCS_ROOT)
    if not isinstance(value, str):
        raise ConstraintError("{}: docs_root must be a string; {}".format(path, fix), tests=("config",))
    root = value.strip("/") or DEFAULT_DOCS_ROOT
    real_top = os.path.realpath(top)
    if (os.path.isabs(value) or ".." in re.split(r"[/\\]", value)
            or not os.path.realpath(os.path.join(top, root)).startswith(real_top.rstrip(os.sep) + os.sep)):
        raise ConstraintError("{}: docs_root {!r} is outside the repo; set docs_root in {} to a "
                              "folder inside the repo".format(path, value, path), tests=("config",))
    return root


def default_paths(cwd=None):
    """(constraints file, specs dir) from the docs root in temper.toml (DM7.1)."""
    top = _toplevel(cwd)
    root = os.path.join(top, docs_root(top))
    return os.path.join(root, "constraints.md"), os.path.join(root, "specs")


def _shown(path):
    """A path as the user can read it: relative to here when it is below here."""
    rel = os.path.relpath(path)
    return path if rel == ".." or rel.startswith(".." + os.sep) else rel


def main(argv=None):
    args = build_parser().parse_args(argv)
    try:
        if args.file is None:
            args.file = _shown(default_paths()[0])
        if args.specs_dir is None and args.command in ("add", "edit"):
            args.specs_dir = default_paths()[1]
        if args.command == "add":
            approved = parse_approval(args.user_approved)
            rec = Constraint(id=args.id, rule=args.rule, scope=args.scope,
                             because=args.because, source=args.source)
            add_constraint(args.file, rec, approved, args.marker_dir, args.specs_dir)
            print("added constraint '{}' to {}".format(args.id, args.file))
            return 0
        if args.command == "edit":
            approved = parse_approval(args.user_approved)
            changes = {"rule": args.rule, "scope": args.scope,
                       "because": args.because, "source": args.source}
            edit_constraint(args.file, args.id, changes, approved,
                            args.marker_dir, args.specs_dir)
            print("edited constraint '{}' in {}".format(args.id, args.file))
            return 0
        if args.command == "remove":
            remove_constraint(args.file, args.id, args.marker_dir)
            print("removed constraint '{}' from {}".format(args.id, args.file))
            return 0
        problems, warnings = check_report(args.file, args.marker_dir)
        for w in warnings:
            print("warning: " + w, file=sys.stderr)
        if problems:
            print("{} fails its check:".format(args.file), file=sys.stderr)
            for p in problems:
                print(p, file=sys.stderr)
            return 1
        count = len(load_constraints(args.file))
        print("{} ok: {} constraint(s){}".format(
            args.file, count, ", {} warning(s)".format(len(warnings)) if warnings else ""))
        return 0
    except ConstraintError as exc:
        print("temper_memory: " + str(exc), file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
