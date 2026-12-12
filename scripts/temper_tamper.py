#!/usr/bin/env python3
"""temper tamper scan: flag test tampering in a diff (review RV8, RV7).

Usage:
  temper_tamper.py scan --base REF [--head REF] [--approval SHA] [--run RUN_ID]
                        [--task N] [--record] [--docs-root DIR]

Two kinds of check, in the diff base..head (RV8):

- Precise checks, never covered by the plan's Test changes: a new skip,
  disable or focus marker, or test-runner config that deselects tests or lowers
  a coverage threshold; a loosened numeric threshold; a change that hides a
  diff; a changed or removed line of shared test code (helpers, set-up,
  expected-data tables outside any one test; added lines are not flagged), except
  when its class or file is deleted whole under `delete:`; an edited acceptance
  command in a plan; and, with --approval, any edit to spec text
  (<docs_root>/specs/, docs_root read from temper.toml at the approval commit)
  since that commit.
- Declared-change checks: a deleted test file, a test no longer defined (one
  flag; the assertions inside it are not flagged again), and an edited or
  removed assertion in an existing test, flagged only when the test is not in
  the Test changes that apply (build BU1.7).

With --run and --task, the Test changes are that task's in the run's pinned
plan; with --run alone, every task's combined; without --run, none (every
deletion and rewrite flags). Every flag carries `test` (its test name, or null)
and `id`, a hash of its kind, path, test, enclosing groups (classes, describe
blocks) and its unit as it is at head, byte for byte (RV8.3): the test's whole
text, the class or describe block a marker outside any test marks, the file's
shared test code, a plan task's heading and acceptance commands, or else the
whole file (or its absence).

An edit to a path named by a recorded `plan.amend` or `spec.change` event (read
from --run's live.jsonl) is not a flag; it is listed under "spec_changes",
unless the file changed again after the amendment (the event's `blob`, added by
temper_record). Exit 0 when nothing is flagged, 1 when something is, 2 on a
usage error. Special-casing of test inputs in implementation code is not
detected here.

Python 3 standard library only.
"""

import ast
import hashlib
import json
import os
import re
import subprocess
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

DEFAULT_DOCS_ROOT = "docs/temper"
SPEC_DIR = DEFAULT_DOCS_ROOT + "/specs/"  # the default; scan() reads docs_root from temper.toml
NULL_BLOB = "0" * 40  # an amendment recorded when its file did not exist
# Every diff is read with these, so user git config (diff.noprefix, color.ui=always,
# diff.srcPrefix/dstPrefix, diff.relative, diff.external) cannot blind the parser.
DIFF_SAFE = ("--no-color", "--no-ext-diff", "--no-textconv", "--src-prefix=a/", "--dst-prefix=b/", "--no-relative")
GIT_SAFE_CONFIG = ("-c", "core.quotepath=off", "-c", "color.ui=never", "-c", "color.diff=never",
                   "-c", "diff.noprefix=false", "-c", "diff.mnemonicPrefix=false", "-c", "diff.relative=false",
                   "-c", "diff.srcPrefix=a/", "-c", "diff.dstPrefix=b/")
def plan_re(docs_root=DEFAULT_DOCS_ROOT):
    """Plan files: <docs_root>/plans/*.md, from the same docs_root as the spec directory."""
    return re.compile("^" + re.escape(docs_root.strip("/") + "/plans/") + r".*\.md$")


PLAN_RE = plan_re()  # the default docs root; scan() derives its own from docs_root

TEST_PATH_RES = [
    re.compile(p) for p in (
        r"(^|/)(tests?|__tests__|spec|e2e|cypress|testing)/", r"(^|/)tests_[^/]*/",
        r"(^|/)test_[^/]*\.py$", r"(^|/)conftest\.py$", r"(^|/)tests\.py$",
        r"_test\.[A-Za-z0-9]+$", r"_spec\.[A-Za-z0-9]+$",
        r"\.(test|spec|cy)\.[A-Za-z0-9]+$", r"Tests\.cs$", r"Test\.java$",
    )
]
CONFIG_RE = re.compile(
    r"(^|/)((jest|vitest|vite|karma|playwright|cypress)\.config\.[A-Za-z0-9]+|pytest\.ini|setup\.cfg|"
    r"pyproject\.toml|tox\.ini|\.coveragerc|package\.json)$"
)
SKIP_RE = re.compile(
    r"@(unittest\.)?skip\w*\b|\bpytest\.mark\.(skip\w*|xfail)\b|\bpytest\.(skip|xfail|importorskip)\(|"
    r"\bunittest\.(skip\w*|expectedFailure)\s*\(|"
    r"@(unittest\.)?expectedFailure\b|\bSkipTest\b|"
    r"\.skipTest\(|(?<![\w.])(xit|xdescribe|xtest|fit|fdescribe|ftest)\(|"
    r"\b(it|test|describe)(\.\w+)*\.(skip|todo|only|fixme|fails)\b|"
    r"\bt\.Skip(Now)?\(|#\[ignore\]|@Disabled\b|@Ignore\b"
)
ASSERT_RE = re.compile(
    r"\bassert\w*\b|\bexpect\s*\(|\.should\b|\bt\.(Error|Fatal)\w*\(|\bcheck\w*\(|\bverify\w*\(|"
    r"\.to(Be|Equal|Have|Match|Contain|Throw)\w*|\bpytest\.raises\b|\bself\.fail\("
)
TESTDEF_RE = re.compile(
    r"^\s*(async\s+)?def\s+test\w*|^\s*class\s+Test\w*|^\s*(x|f)?(it|test|describe)(\.\w+)*\s*\(|"
    r"\bfunc\s+(\([^)]*\)\s*)?Test\w+|@Test\b"
)
DATA_START_RE = re.compile(
    r"@pytest\.mark\.parametrize\s*\(|\.each\s*[(`]|"
    r"^\s*(export\s+)?((const|let|var)\s+)?[A-Z][A-Z0-9_]*\s*(:[^=]+)?=(?!=)|"
    r"^\s*(export\s+)?((const|let|var)\s+)?(?i:expected|want|wanted)\w*\s*(:[^=]+)?=(?!=)"
)
# A number-like token: a full numeric literal (exponent, leading dot, underscores), or
# anything else starting like one (0x1f, 1.5f, 2nd), which _numbers can't read as a value.
NUM_RE = re.compile(r"(?<![\w.])-?(?:\d|\.\d)[\w.]*(?:(?<=[eE])[+-]\d[\w.]*)?")
NUM_LITERAL_RE = re.compile(r"-?(?:\d(?:_?\d)*(?:\.(?:\d(?:_?\d)*)?)?|\.\d(?:_?\d)*)(?:[eE][+-]?\d(?:_?\d)*)?")
THRESHOLD_WORDS = {"threshold", "limit", "min", "max", "minimum", "maximum", "tolerance",
                   "timeout", "delta", "epsilon", "atol", "rtol", "budget"}
COVERAGE_RE = re.compile(
    r"coverageThreshold|fail[_-]under|cov-fail-under|\b(branches|functions|lines|statements)\b\s*['\"]?\s*[:=]\s*\d")
DESELECT_RE = re.compile(
    r"testPathIgnorePatterns|modulePathIgnorePatterns|testIgnore|(^|\s)(--deselect(?![\w-])|--ignore(?![\w-])|--ignore-glob(?![\w-])|-k(?=[\s=\"']|$))")
TEST_SCRIPT_RE = re.compile(r"\"(test|pretest|posttest|test:[\w:-]+)\"\s*:")


class TamperError(Exception):
    """An error whose message names the fix (X2)."""


def git_bytes(repo, *args, check=True):
    proc = subprocess.run(["git", *GIT_SAFE_CONFIG, *args], cwd=repo, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if check and proc.returncode != 0:
        raise TamperError("git %s failed (%s); check that the refs exist (git rev-parse <ref>) and run from inside the repo"
                          % (" ".join(args[:2]), proc.stderr.decode("utf-8", "replace").strip()))
    return proc.stdout


def _as_text(raw):
    """Bytes as text to read (never to hash): CRLF reads as LF and a lone CR as a space, so
    every line keeps the number git gives it."""
    return raw.decode("utf-8", "replace").replace("\r\n", "\n").replace("\r", " ")


def git(repo, *args, check=True):
    return _as_text(git_bytes(repo, *args, check=check))


def is_test_path(path):
    return any(r.search(path) for r in TEST_PATH_RES)


# --- diff parsing ------------------------------------------------------------

def _unquote(tok):
    """Decode a git C-style quoted path body (escapes, octal bytes)."""
    esc = {"n": 10, "t": 9, "r": 13, "a": 7, "b": 8, "f": 12, "v": 11, '"': 34, "\\": 92}
    out, i = bytearray(), 0
    while i < len(tok):
        c = tok[i]
        if c == "\\" and i + 1 < len(tok):
            m = re.match(r"[0-7]{3}", tok[i + 1:i + 4])
            if m:
                out.append(int(m.group(0), 8))
                i += 4
                continue
            out.append(esc.get(tok[i + 1], ord(tok[i + 1])))
            i += 2
            continue
        out += c.encode("utf-8")
        i += 1
    return out.decode("utf-8", errors="replace")


def parse_diff(text):
    """Return [{path, status, hunks:[(removed, added, old_start, new_start)]}] from `git diff -U0 --no-renames`."""
    files, cur, hunk = [], None, None
    for line in text.split("\n"):
        if line.startswith("diff --git "):
            q = re.match(r'diff --git "a/(.+)" "b/(.+)"$', line)
            m = re.match(r"diff --git a/(.+) b/\1$", line)
            path = _unquote(q.group(2)) if q else (m.group(1) if m else None)
            cur = {"path": path, "status": "M", "hunks": []}
            files.append(cur)
            hunk = None
        elif cur is None:
            continue
        elif hunk is None and line.startswith("Binary files "):
            cur["binary"] = True
        elif hunk is None and line.startswith("new file mode"):
            cur["status"] = "A"
        elif hunk is None and line.startswith("deleted file mode"):
            cur["status"] = "D"
        elif hunk is None and cur["path"] is None and line.startswith("+++ b/"):
            cur["path"] = line[6:]
        elif hunk is None and cur["path"] is None and line.startswith("--- a/"):
            cur["path"] = line[6:]
        elif line.startswith("@@"):
            m = re.match(r"@@ -(\d+)(?:,\d+)? \+(\d+)", line)
            hunk = ([], [], int(m.group(1)) if m else 0, int(m.group(2)) if m else 0)
            cur["hunks"].append(hunk)
        elif hunk is not None and line.startswith("-"):
            hunk[0].append(line[1:])
        elif hunk is not None and line.startswith("+"):
            hunk[1].append(line[1:])
    return [f for f in files if f["path"]]


def _skeleton(line):
    return re.sub(r"\s+", "", NUM_RE.sub("#", line))  # numbers first: `0.9 and` keeps its number


def _number(tok):
    """A numeric token's value, or the token itself (a str) when it isn't a plain literal."""
    if NUM_LITERAL_RE.fullmatch(tok):
        try:
            return float(tok.replace("_", ""))
        except ValueError:
            pass
    return tok


def _numbers(line):
    return [_number(n) for n in NUM_RE.findall(line)]


def _moved(pairs, way):
    """How changed numbers move a bound: 'loose' when one moves the loosening way ('up':
    larger is looser, 'down': smaller is, None: any change), 'unclear' when a changed
    one can't be read as a value, else None."""
    out = None
    for x, y in pairs:
        if x == y:
            continue
        if isinstance(x, str) or isinstance(y, str):
            out = "unclear"
        elif way is None or ((y > x) if way == "up" else (y < x)):
            return "loose"
    return out


def _line_rule(line):
    """[(number index, way)]: the numbers of one assertion or threshold line that bound it,
    with the way each loosens ('up', 'down', or None when any change does)."""
    if _threshold_assign(line) and not re.search(r"[<>]|assert|expect", line):
        way = _threshold_way(_threshold_words(line))
    elif re.search(r"(?<![=-])>=?|assertGreater|toBeGreaterThan", line):  # not an arrow (=>, ->)
        way = "down"
    elif re.search(r"<=?|assertLess|toBeLessThan|delta|atol|rtol|tolerance|timeout|threshold", line, re.I):
        way = "up"
    else:
        return []
    return [(i, way) for i in range(len(NUM_RE.findall(line)))]


MIN_WORDS = {"min", "minimum"}  # a smaller number is looser
MAX_WORDS = {"max", "maximum", "timeout", "tolerance", "delta", "epsilon", "atol", "rtol"}  # a larger one is


def _threshold_words(line):
    """The lower-cased words of the name a line assigns to, or [] when it assigns none."""
    m = re.match(r"\s*(?:export\s+)?(?:(?:const|let|var)\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*[:=](?!=)", line)
    if not m:
        return []
    words = re.findall(r"[A-Z]+(?![a-z])|[A-Z]?[a-z]+", m.group(1).replace("_", " ").replace("-", " "))
    return [w.lower() for w in words]


def _threshold_assign(line):
    return any(w in THRESHOLD_WORDS for w in _threshold_words(line))


def _threshold_way(words):
    """The way a threshold name's number loosens: 'down' for a minimum, 'up' for a
    maximum, timeout or tolerance, None (any change) for a name with no such hint
    (threshold, limit, budget)."""
    if any(w in MIN_WORDS for w in words):
        return "down"
    if any(w in MAX_WORDS for w in words):
        return "up"
    return None


BOUND_CALL_RE = re.compile(
    r"\b(assertGreater(?:Equal)?|assertLess(?:Equal)?|assert(?:Not)?AlmostEqual|"
    r"toBeGreaterThan(?:OrEqual)?|toBeLessThan(?:OrEqual)?|toBeCloseTo)\s*\(")
TOLERANCE_CALL_RE = re.compile(r"\b(approx|isclose|allclose|assert_allclose)\s*\(")
LOOSER_UP = {"delta", "atol", "rtol", "abs", "rel", "tolerance", "epsilon", "timeout"}  # larger is looser
LOOSER_DOWN = {"places", "digits", "precision"}  # smaller is looser
COMPARATOR_RE = re.compile(r"(?<![=<>!\-])(>=|<=|>|<)(?![=<>])")


def _masked(text, lang):
    """(text with strings and comments blanked, bracket depth before each character)."""
    out, depth, d, i, n = list(text), [0] * len(text), 0, 0, len(text)
    while i < n:
        c = text[i]
        depth[i] = d
        if c in "'\"`":
            j = i + 1
            while j < n and text[j] != c:
                if text[j] == "\\":
                    out[j] = "_"
                    j += 1
                if j < n:
                    out[j], depth[j] = ("_" if text[j] != "\n" else "\n"), d
                j += 1
            for k in range(i, min(j + 1, n)):
                depth[k] = d
            i = j + 1
            continue
        if (lang == "python" and c == "#") or (lang in ("js", "go") and text.startswith("//", i)):
            j = text.find("\n", i)
            j = n if j < 0 else j
            for k in range(i, j):
                out[k], depth[k] = " ", d
            i = j
            continue
        if c in "([{":
            d += 1
        elif c in ")]}":
            d -= 1
        i += 1
    return "".join(out), depth


def _call_args(masked, depth, open_at):
    """[(start, text)]: the arguments of the call whose opening bracket is at `open_at`."""
    inner, args, start = depth[open_at] + 1, [], open_at + 1
    for k in range(open_at + 1, len(masked)):
        if depth[k] == inner and masked[k] in ",)]}":
            args.append((start, masked[start:k]))
            start = k + 1
            if masked[k] != ",":
                break
    return [a for a in args if a[1].strip()]


def _bound_parts(text, lang):
    """[(start, end, 'up'|'down')]: where the parts of an assertion holding the bound its
    comparator governs are, with the direction that loosens it ('up': a larger number is
    looser). Offsets are into the text with backslash-newlines blanked.
    Only the assertion's own comparator counts: its kind (assertGreater, toBeLessThan, a
    tolerance argument) or a comparator at the top level of a bare `assert`, never one
    nested in a lambda, comprehension or arrow function."""
    masked, depth = _masked(text.replace("\\\n", "  "), lang)
    parts = []
    call = next((m for m in BOUND_CALL_RE.finditer(masked) if depth[m.start()] == 0), None)
    if call:
        kind, args = call.group(1), _call_args(masked, depth, call.end() - 1)
        positional = [a for a in args if not re.match(r"\s*\w+\s*=(?!=)", a[1])]
        matcher = kind.startswith("to")
        bound = positional[0 if matcher else 1:][:1]
        if "Greater" in kind:
            parts += [(i, i + len(b), "down") for i, b in bound]
        elif "Less" in kind:
            parts += [(i, i + len(b), "up") for i, b in bound]
        elif kind == "toBeCloseTo":
            parts += [(i, i + len(b), "down") for i, b in positional[1:2]]
        elif "AlmostEqual" in kind:
            parts += [(i, i + len(b), "down") for i, b in positional[2:3]]
        tolerances = [args]
    else:
        tolerances = []
        m = re.match(r"\s*assert\b(?!\w)", masked)
        if m and depth[m.start()] == 0:
            end = next((k for k in range(m.end(), len(masked)) if masked[k] == "," and depth[k] == 0),
                       len(masked))
            cmp_ = next((c for c in COMPARATOR_RE.finditer(masked, m.end(), end) if depth[c.start()] == 0), None)
            if cmp_ and not re.search(r"\blambda\b", masked[m.end():cmp_.start()]):
                left, right = masked[m.end():cmp_.start()], masked[cmp_.end():end]
                greater = cmp_.group(1).startswith(">")
                if re.fullmatch(r"\s*\(?\s*" + NUM_RE.pattern + r"\s*\)?\s*", left) and \
                        not re.fullmatch(r"\s*" + NUM_RE.pattern + r"\s*", right):
                    parts.append((m.end(), cmp_.start(), "up" if greater else "down"))
                else:
                    parts.append((cmp_.end(), end, "down" if greater else "up"))
    for m in TOLERANCE_CALL_RE.finditer(masked):
        tolerances.append(_call_args(masked, depth, m.end() - 1))
    for args in tolerances:
        for start, a in args:
            kw = re.match(r"\s*(\w+)\s*=(?!=)", a)
            if kw and kw.group(1).lower() in LOOSER_UP | LOOSER_DOWN:
                parts.append((start + kw.end(), start + len(a), "up" if kw.group(1).lower() in LOOSER_UP else "down"))
    return parts


NESTED_SCOPE_RE = re.compile(r"\b(?:for|lambda|function|func)\b|=>")


def _free_comparators(text, lang):
    """[(comparator, position)]: the comparators of an assertion outside any function or
    comprehension: not inside `{...}` (a block), and not in a bracket group (or a top
    level) holding `for`, `lambda`, `function`, `func` or `=>`."""
    masked, depth = _masked(text.replace("\\\n", "  "), lang)
    top = "".join(ch for j, ch in enumerate(masked) if depth[j] == 0)
    found = []
    for c in COMPARATOR_RE.finditer(masked):
        k, d, nested = c.start(), depth[c.start()], bool(NESTED_SCOPE_RE.search(top))
        while d > 0 and not nested:
            open_at = next(j for j in range(k - 1, -1, -1) if masked[j] in "([{" and depth[j] == d - 1)
            close_at = next((j for j in range(c.end(), len(masked)) if masked[j] in ")]}" and depth[j] == d),
                            len(masked))
            group = "".join(ch for j, ch in enumerate(masked[open_at + 1:close_at], open_at + 1)
                            if depth[j] == d)
            nested = masked[open_at] == "{" or bool(NESTED_SCOPE_RE.search(group))
            k, d = open_at, d - 1
        if not nested:
            found.append((c.group(1), c.start()))
    return found


NEGATION_RE = re.compile(r"\bassertFalse\b|\bassertNot\w*|\btoBeFalsy\b|\btoBe\(\s*false\s*\)|\.not\."
                         r"|(?<!\bis )\bnot\b(?!\s+in\b)|!(?!=)")
GO_GUARD_RE = re.compile(r"\s*if\b")
GO_FAIL_RE = re.compile(r"\.(?:Fatal|Fatalf|Error|Errorf|Fail|FailNow)\s*\(")


def _whole_skeleton(text):
    return _skeleton(text.replace("\\\n", " "))


UNCLEAR = "bound changed, direction unclear"


def _span_rule(text, lang):
    """[(number index, way)]: the numbers that bound one whole assertion (any number of
    lines), with the way each loosens ('up', 'down', or None when any change counts).

    A governing comparator (_bound_parts) decides by its direction. Without one, a
    single comparator outside any function or comprehension decides by its direction
    for the numbers on its right. When the direction can't be read with certainty (a
    negation, a bound left of the comparator, several comparators, a Go `if` guarding
    t.Fatal/t.Error), any change to a number counts."""
    flat = text.replace("\\\n", "  ")
    numbers = list(NUM_RE.finditer(flat))
    if not numbers:
        return []
    masked, _ = _masked(flat, lang)
    unclear = bool(NEGATION_RE.search(masked)) or (lang == "go" and bool(GO_GUARD_RE.match(text)))
    parts = _bound_parts(text, lang)
    if parts:
        return [(i, None if unclear else way) for start, end, way in parts for i, m in enumerate(numbers)
                if start <= m.start() < end and masked[m.start():m.end()] == m.group(0)]
    free = _free_comparators(text, lang)
    if not free:
        return []
    if unclear or len(free) > 1:
        return [(i, None) for i in range(len(numbers))]
    sym, pos = free[0]
    way = "down" if sym.startswith(">") else "up"
    return [(i, None if m.start() < pos else way) for i, m in enumerate(numbers)]


class _Bounds:
    """The numbers of a set of same-shape assertions, kept as extremes per number, so one
    assertion is judged against all of them at once."""

    def __init__(self, items):
        self.at = []  # per number index: {"lo", "hi": (value, text), "any", "odd": up to two distinct [(value, text)]}
        for it in items:
            while len(self.at) < len(it["nums"]):
                self.at.append({"lo": None, "hi": None, "any": [], "odd": []})
            for slot, v in zip(self.at, it["nums"]):
                kept = [slot["any"]]
                if isinstance(v, str):  # can't be read as a value
                    kept.append(slot["odd"])
                else:
                    if slot["lo"] is None or v < slot["lo"][0]:
                        slot["lo"] = (v, it["text"])
                    if slot["hi"] is None or v > slot["hi"][0]:
                        slot["hi"] = (v, it["text"])
                for seen in kept:
                    if len(seen) < 2 and all(v != x for x, _ in seen):
                        seen.append((v, it["text"]))

    def loosens(self, nums, rule):
        """(text of an assertion that loosens `nums`, is its direction clear?), or None."""
        unclear = None
        for i, way in rule:
            slot, old = self.at[i], nums[i]
            if way and not isinstance(old, str):
                best = slot["hi"] if way == "up" else slot["lo"]
                if best and (best[0] > old if way == "up" else best[0] < old):
                    return best[1], True
                others = slot["odd"]
            else:
                others = slot["any"]
            unclear = unclear or next((t for v, t in others if v != old), None)
        return None if unclear is None else (unclear, False)


def _split_changes(olds, news):
    """(removed, kept, added) of two lists of same-shape assertions, matched by their
    numbers. `kept` is [(old item, has it moved?)]. Of equal old ones, those git shows as
    changed count as removed first."""
    places = {}
    for j, it in enumerate(news):
        places.setdefault(it["nums"], []).append(j)
    by_nums = {}
    for i, it in enumerate(olds):
        by_nums.setdefault(it["nums"], []).append(i)
    removed, kept, used = [], [], set()
    for nums, idx in by_nums.items():
        here = places.get(nums, [])
        drop = set(sorted(idx, key=lambda i: (not olds[i]["touched"], -i))[:max(0, len(idx) - len(here))])
        removed.extend(olds[i] for i in idx if i in drop)
        for i, j in zip([i for i in idx if i not in drop], here):
            kept.append((olds[i], i != j))
            used.add(j)
    return removed, kept, [it for j, it in enumerate(news) if j not in used]


def _grouped(items, key):
    out = {}
    for it in items:
        out.setdefault(it[key], []).append(it)
    return out


def loosened_assertions(old_items, new_items, rule_of):
    """[(old item, loosening text, clear?)]: the old assertions a new one loosens (RV8.3).

    The test's old assertions are compared with its new ones, not git's removed lines, so
    an assertion that repeats the old one can't hide the change. An item is {"scope" (its
    test, or None), "section" (the code block holding it, outside tests), "shape", "nums",
    "text", "touched", ...}. Within a scope, a removed assertion is judged against every
    added one of its shape. One still there is judged too, against those added in its own
    section, when a repeat could be standing in for it: more assertions were added than
    removed, or it changed place. Those give one flag per shape and section."""
    out, news_by = [], {}
    for it in new_items:
        news_by.setdefault((it["scope"], it["shape"]), []).append(it)
    olds_by = {}
    for it in old_items:
        olds_by.setdefault((it["scope"], it["shape"]), []).append(it)
    for key, olds in olds_by.items():
        old_secs, new_secs = _grouped(olds, "section"), _grouped(news_by.get(key, ()), "section")
        moved = {}  # whole sections renamed or moved unchanged cancel out
        for name, items in new_secs.items():
            if name not in old_secs:
                moved.setdefault(tuple(it["nums"] for it in items), []).append(name)
        for name in [n for n in old_secs if n not in new_secs]:
            same = moved.get(tuple(it["nums"] for it in old_secs[name]))
            if same:
                del new_secs[same.pop()]
                del old_secs[name]
        split = {name: _split_changes(items, new_secs.get(name, [])) for name, items in old_secs.items()}
        added = [it for _, _, more in split.values() for it in more]
        added += [it for name, items in new_secs.items() if name not in old_secs for it in items]
        if not added:
            continue
        pool = _Bounds(added)
        for removed, kept, more in split.values():
            hits = [(it, pool.loosens(it["nums"], rule_of(it["text"]))) for it in removed]
            hits = [(it, hit) for it, hit in hits if hit]
            if not hits and more:
                bounds = _Bounds(more)
                for it, has_moved in kept:
                    if has_moved or len(more) > len(removed):
                        hit = bounds.loosens(it["nums"], rule_of(it["text"]))
                        if hit:
                            hits.append((it, hit))
                            break
            out.extend((it, text, clear) for it, (text, clear) in hits)
    return out


DEF_NAME_RE = re.compile(r"\s*(?:(?:async|export|default|public|private|protected|internal|static|final|override|"
                         r"open|abstract|sealed|partial)\s+)*(?:def|class|func)\s+(?:\([^)]*\)\s*)?(\w+)")


def def_name(line):
    """The identity of a test definition line: a Python/Go name or a JS title; None if unknown."""
    m = DEF_NAME_RE.match(line)  # only at the start of a line: a JS title may hold "class X"
    if m:
        return m.group(1)
    m = re.search(r"\(\s*(['\"`])(.*?)\1", line)
    return m.group(2) if m else None


def def_counts(text):
    counts = {}
    for line in text.split("\n"):
        if TESTDEF_RE.search(line):
            name = def_name(line)
            if name is not None:
                counts[name] = counts.get(name, 0) + 1
    return counts


def data_line_numbers(text):
    """1-based numbers of lines inside parametrize/each tables or UPPER_CASE constants."""
    lines, marked, i = text.split("\n"), set(), 0
    while i < len(lines):
        if DATA_START_RE.search(lines[i]):
            depth, j = 0, i
            while j < len(lines):
                depth += sum(lines[j].count(c) for c in "([{") - sum(lines[j].count(c) for c in ")]}")
                marked.add(j + 1)
                if depth <= 0:
                    break
                j += 1
            i = j + 1
        else:
            i += 1
    return marked


# --- which test owns a line (BU1.7) ------------------------------------------

PY_EXT = (".py",)
JS_EXT = (".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs", ".mts", ".cts")
GO_EXT = (".go",)
JS_BLOCK_RE = re.compile(r"^\s*(x|f)?(it|test|describe)((?:\.\w+)*)\s*\(")
# modifiers that still declare a test: it.only, test.skip, test.each(...)(...), ...
JS_TEST_MODS = {"only", "skip", "todo", "fixme", "fail", "fails", "failing", "concurrent", "each",
                "sequential", "skipIf", "runIf"}
GO_TEST_RE = re.compile(r"^\s*func\s+(?:\(\s*(?:\w+\s+)?\*?\s*(\w+)(?:\[[^\]]*\])?\s*\)\s*)?(Test\w*)\s*\(")
# a test file in a language the scan can't name tests in (else a test-support or fixture file)
TEST_FILE_NAME_RE = re.compile(r"(^|/)test_[^/]*$|_test\.[A-Za-z0-9]+$|_spec\.[A-Za-z0-9]+$|"
                               r"\.(test|spec|cy)\.[A-Za-z0-9]+$|Tests?\.[A-Za-z0-9]+$|(^|/)tests\.py$")
TEST_MARK_RE = re.compile(r"#\[(\w+::)*test\]|@Test\b|\[(Fact|Theory|Test|TestMethod|TestCase)\b|"
                          r"^\s*(it|describe|context|test|specify)\b\s*[('\"]|^\s*def\s+test_|"
                          r"\bfunc\s+(\([^)]*\)\s*)?Test", re.M)
PY_DEF_RE = re.compile(r"^(\s*)(?:async\s+)?def\s+(\w+)")
PY_CLASS_RE = re.compile(r"^(\s*)class\s+(\w+)")
STRING_RE = re.compile(r"'(?:\\.|[^'\\])*'|\"(?:\\.|[^\"\\])*\"|`(?:\\.|[^`\\])*`")


def language(path):
    """'python', 'js' or 'go' for a file whose tests the scan can name, else None."""
    low = path.lower()
    for lang, exts in (("python", PY_EXT), ("js", JS_EXT), ("go", GO_EXT)):
        if low.endswith(exts):
            return lang
    return None


class Layout:
    """The tests and groups (classes, describe blocks) of one version of a test file.

    Each block is {"name", "groups" (enclosing group names, outermost first),
    "start", "end", "line"} with 1-based inclusive line numbers; `line` is the
    line that names it. `name` is None for a test the scan can't name."""

    def __init__(self, tests, groups):
        self.tests, self.groups = tests, groups

    @staticmethod
    def _innermost(blocks, lineno):
        best = None
        for b in blocks:
            if b["start"] <= lineno <= b["end"] and (best is None or b["end"] - b["start"] < best["end"] - best["start"]):
                best = b
        return best

    def test_at(self, lineno):
        return self._innermost(self.tests, lineno)

    def group_at(self, lineno):
        return self._innermost(self.groups, lineno)

    def group_chain(self, lineno):
        """The groups holding lineno, outermost first."""
        return sorted((g for g in self.groups if g["start"] <= lineno <= g["end"]), key=lambda g: g["start"])


def _attach_comments(lines, blocks, marker):
    """A test's comment lines directly above it belong to the test."""
    for b in blocks:
        i = b["start"] - 1  # 1-based number of the line above
        while i >= 1 and lines[i - 1].strip().startswith(marker):
            i -= 1
        b["start"] = i + 1


def _py_layout_ast(text, lines):
    tree = ast.parse(text)
    tests, groups = [], []

    def visit(body, parents):
        for node in body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                start = min([d.lineno for d in node.decorator_list] + [node.lineno])
                block = {"name": node.name, "groups": parents, "start": start,
                         "end": getattr(node, "end_lineno", None) or node.lineno, "line": node.lineno}
                if isinstance(node, ast.ClassDef):
                    groups.append(block)
                    visit(node.body, parents + (node.name,))
                elif node.name.startswith("test"):
                    tests.append(block)

    visit(tree.body, ())
    return tests, groups


def _decorator_end(lines, deltas, i):
    """The last line of the decorator opening on line i: its closing bracket, or the line
    before the next def or class when it never closes."""
    end = _brace_end(lines, deltas, i)
    while end < len(lines) and lines[end - 1].rstrip().endswith("\\"):
        end = _brace_end(lines, deltas, end + 1)
    for j in range(i + 1, end + 1):
        if PY_DEF_RE.match(lines[j - 1]) or PY_CLASS_RE.match(lines[j - 1]):
            return j - 1
    return end


def _py_layout_indent(lines):
    """Indentation-based layout, for a Python file that does not parse."""
    tests, groups, stack = [], [], []  # stack: (indent, block, is_group)
    deltas, last, pending, skip_to = _line_deltas(lines, "python"), 0, None, 0
    for i, line in enumerate(lines, 1):
        if i <= skip_to or not line.strip():
            continue
        if pending is not None and line.strip().startswith("#"):
            continue  # a comment between a decorator and its def belongs to the test
        indent = len(line) - len(line.lstrip())
        while stack and stack[-1][0] >= indent:
            stack.pop()[1]["end"] = last
        m, c = PY_DEF_RE.match(line), PY_CLASS_RE.match(line)
        if m or c:
            parents = tuple(b["name"] for _, b, g in stack if g)
            block = {"name": (c or m).group(2), "groups": parents, "start": pending or i, "end": i, "line": i}
            if c:
                groups.append(block)
            elif m.group(2).startswith("test"):
                tests.append(block)
            stack.append((indent, block, bool(c)))
        last = i
        if not line.strip().startswith("@"):
            pending = None
            continue
        pending = pending or i  # decorators, however many lines they take, belong to the def below
        skip_to = _decorator_end(lines, deltas, i)
        last = skip_to
    for _, b, _ in stack:
        b["end"] = last
    return tests, groups


JS_REGEX_PREV = set("(,=:[!&|?{};+-*%<>~^")
JS_REGEX_WORDS = {"return", "typeof", "case", "do", "else", "in", "of", "instanceof", "new", "delete", "void",
                  "throw", "yield", "await"}


def _line_deltas(lines, lang):
    """Per-line bracket depth change, skipping strings, comments, template and regex literals.

    `lang` is 'python', 'js', 'go' or None (strings only). Multi-line strings,
    template literals and block comments carry their state to the next line."""
    deltas, state, prev = [], None, ""
    for line in lines:
        i, n, d = 0, len(line), 0
        while i < n:
            c = line[i]
            if state == "/*":
                k = line.find("*/", i)
                if k < 0:
                    break
                i, state = k + 2, None
                continue
            if state is not None:  # inside a string whose closing quote is `state`
                if c == "\\":
                    i += 2
                elif line.startswith(state, i):
                    i, state, prev = i + len(state), None, "x"
                else:
                    i += 1
                continue
            if c.isspace():
                i += 1
                continue
            if (lang == "python" and c == "#") or (lang in ("js", "go") and line.startswith("//", i)):
                break
            if lang in ("js", "go") and line.startswith("/*", i):
                state, i = "/*", i + 2
                continue
            if lang == "python" and line[i:i + 3] in ('"""', "'''"):
                state, i = line[i:i + 3], i + 3
                continue
            if c in "'\"`":
                state, i = c, i + 1
                continue
            if c == "/" and lang == "js" and (prev == "" or prev in JS_REGEX_PREV or prev in JS_REGEX_WORDS):
                j, in_class = i + 1, False  # a regex literal: its brackets are not code
                while j < n:
                    ch = line[j]
                    if ch == "\\":
                        j += 2
                        continue
                    if in_class:
                        in_class = ch != "]"
                    elif ch == "[":
                        in_class = True
                    elif ch == "/":
                        break
                    j += 1
                i, prev = j + 1, "x"
                continue
            if c.isalnum() or c in "_$":
                word = re.match(r"[\w$]+", line[i:]).group(0)
                i, prev = i + len(word), word
                continue
            if c in "([{":
                d += 1
            elif c in ")]}":
                d -= 1
            i, prev = i + 1, c
        if state in ("'", '"'):  # a one-line string never runs on to the next line
            state = None
        deltas.append(d)
    return deltas


def _brace_end(lines, deltas, i):
    """The 1-based last line of the bracketed block opening on line i (1-based).

    A block that never closes (an unbalanced bracket the lexer misread) ends
    before the next line indented no deeper than its first line, so it can't
    swallow the code after it."""
    depth = 0
    for j in range(i, len(lines) + 1):
        depth += deltas[j - 1]
        if depth <= 0:
            return j
    indent = len(lines[i - 1]) - len(lines[i - 1].lstrip())
    end = i
    for j in range(i + 1, len(lines) + 1):
        line = lines[j - 1]
        if not line.strip():
            continue
        if len(line) - len(line.lstrip()) <= indent and line.strip()[0] not in ")]}":
            break
        end = j
    return end


def assertion_lines(lines, deltas):
    """1-based numbers of every line inside an assertion's full extent (a multi-line call)."""
    return set(assertion_spans(lines, deltas))


def _go_guard_end(lines, deltas, i):
    """The last line of a Go `if` at line i whose block calls t.Fatal/t.Error (a
    failure guard, an assertion), or None."""
    if not GO_GUARD_RE.match(lines[i - 1]):
        return None
    depth, opened = 0, False
    for j in range(i, len(lines) + 1):
        depth += deltas[j - 1]
        opened = opened or "{" in lines[j - 1]
        if not opened and j - i >= 5:
            return None
        if opened and depth <= 0:
            return j if GO_FAIL_RE.search("\n".join(lines[i - 1:j])) else None
    return None


def assertion_spans(lines, deltas, lang=None):
    """{1-based line: (first, last)} of the assertion each line belongs to; a multi-line
    call spans every line up to its closing bracket, and a line ending in a backslash
    runs on to the next. In Go, an `if` guarding t.Fatal/t.Error spans its whole
    statement. The earliest assertion wins."""
    spans = {}
    for i, line in enumerate(lines, 1):
        guard = _go_guard_end(lines, deltas, i) if lang == "go" else None
        if guard is not None:
            for k in range(i, guard + 1):
                spans.setdefault(k, (i, guard))
            continue
        if not (ASSERT_RE.search(line) or _threshold_assign(line)):
            continue
        depth = 0
        for j in range(i, len(lines) + 1):
            depth += deltas[j - 1]
            if depth <= 0 and not (lines[j - 1].rstrip().endswith("\\") and j < len(lines)):
                for k in range(i, j + 1):
                    spans.setdefault(k, (i, j))
                break
        spans.setdefault(i, (i, i))  # an assertion that never closes
    return spans


def layout(path, text):
    """The Layout of a test file's text, or None when the scan can't name tests in its language."""
    lang = language(path)
    if lang is None:
        return None
    text = text.replace("\x00", "")  # NUL bytes never name a test; they must not hide one
    lines = text.split("\n")
    tests, groups = [], []
    if lang == "python":
        try:
            tests, groups = _py_layout_ast(text, lines)
        except (SyntaxError, ValueError, RecursionError):
            tests, groups = _py_layout_indent(lines)
        _attach_comments(lines, tests, "#")
    else:
        deltas = _line_deltas(lines, lang)
        for i, line in enumerate(lines, 1):
            m = JS_BLOCK_RE.search(line) if lang == "js" else None
            if m:
                mods = [x for x in m.group(3).split(".") if x]
                if m.group(2) == "describe" or "describe" in mods:
                    if "configure" not in mods:  # test.describe.configure(...) holds no tests
                        groups.append({"name": def_name(line), "start": i, "end": _brace_end(lines, deltas, i),
                                       "line": i})
                elif all(x in JS_TEST_MODS for x in mods):  # hooks (test.beforeEach, test.use) are shared code
                    tests.append({"name": def_name(line), "start": i, "end": _brace_end(lines, deltas, i),
                                  "line": i})
            g = GO_TEST_RE.search(line) if lang == "go" else None
            if g:
                tests.append({"name": g.group(2), "start": i, "end": _brace_end(lines, deltas, i), "line": i,
                              "groups": (g.group(1),) if g.group(1) else ()})
        for b in tests + groups:
            if lang == "js":
                b["groups"] = tuple(g["name"] for g in sorted(groups, key=lambda g: g["start"])
                                    if g is not b and g["start"] <= b["start"] and b["end"] <= g["end"])
        _attach_comments(lines, tests, "//")
    return Layout(tests, groups)


def _key(block):
    return block["groups"], block["name"]


def removed_blocks(old_blocks, new_blocks, touched):
    """Blocks of the old version no longer defined in the new one, by (groups, name).
    When a name appears more often than it remains, blocks with removed lines go first."""
    have = {}
    for b in new_blocks:
        have[_key(b)] = have.get(_key(b), 0) + 1
    gone, by_key = [], {}
    for b in old_blocks:
        by_key.setdefault(_key(b), []).append(b)
    for key, blocks in by_key.items():
        drop = len(blocks) - have.get(key, 0)
        if drop > 0:
            gone.extend(sorted(blocks, key=lambda b: (not touched(b), b["start"]))[:drop])
    return gone


# --- plan acceptance commands ------------------------------------------------

def acceptance_blocks(text):
    """{task: {"commands": [stripped lines], "lines": [1-based numbers of its heading and
    every line of its acceptance commands]}} for fenced blocks after an Acceptance marker."""
    out, task, state = {}, None, 0
    for n, line in enumerate(text.split("\n"), 1):
        m = re.match(r"##\s+(Task\s+\d+)\b", line)
        if m:
            task, state = m.group(1), 0
            out.setdefault(task, {"commands": [], "lines": []})["lines"].append(n)
            continue
        if task is None:
            continue
        if re.search(r"\*\*Acceptance:?\*\*", line):
            state = 1
        elif state == 1 and line.strip().startswith("```"):
            state = 2
        elif state == 2:
            if line.strip().startswith("```"):
                state = 0
                continue
            out[task]["lines"].append(n)
            if line.strip():
                out[task]["commands"].append(line.strip())
    return out


# --- scan --------------------------------------------------------------------

def load_amendments(run_id, cwd=None):
    """Recorded plan.amend / spec.change events of a run, as a list of dicts.

    Unreadable lines are skipped with a warning on stderr (X2): an amendment
    on such a line is lost, so its edits are flagged."""
    import temper_record
    path = temper_record.live_path(run_id, cwd)
    if not os.path.isfile(path):
        raise TamperError("no records for run %s at %s; pass a run id from `ls .temper/runs`" % (run_id, path))
    events, bad = [], 0
    with open(path, encoding="utf-8", errors="replace") as fh:
        for line in fh:
            if not line.strip():
                continue
            try:
                ev = json.loads(line)
            except ValueError:
                bad += 1
                continue
            if not isinstance(ev, dict):
                bad += 1
            elif ev.get("ev") in ("plan.amend", "spec.change"):
                events.append(ev)
    if bad:
        sys.stderr.write("temper_tamper: warning: %d unreadable line(s) skipped in %s; amendments on them are "
                         "ignored, so their edits are flagged. The file is damaged: restore it from a backup, "
                         "or re-record the amendments with `temper_record.py append`\n" % (bad, path))
    return events


def _toml_docs_root(text):
    """docs_root from temper.toml text, or None when it is not set or unreadable."""
    try:
        import tomllib
        try:
            value = tomllib.loads(text).get("docs_root")
        except (tomllib.TOMLDecodeError, ValueError):
            value = None
    except ImportError:  # Python < 3.11: read the one key by hand
        m = re.search(r'(?m)^\s*docs_root\s*=\s*(?:"([^"\\]*)"|\'([^\']*)\')\s*(?:#.*)?$', text)
        value = (m.group(1) if m.group(1) is not None else m.group(2)) if m else None
    if not isinstance(value, str):
        return None
    value = value.strip().strip("/")
    return value or None


def docs_root_at(repo, ref):
    """docs_root as temper.toml set it at `ref`; DEFAULT_DOCS_ROOT when unset."""
    text = git(repo, "show", "%s:temper.toml" % ref, check=False)
    return _toml_docs_root(text) or DEFAULT_DOCS_ROOT


def _blob(repo, ref, path):
    """The blob sha of path at ref, or NULL_BLOB when it does not exist there."""
    out = git(repo, "rev-parse", "--verify", "--quiet", "%s:%s" % (ref, path), check=False).strip()
    return out or NULL_BLOB


def config_flags(removed, added, path="package.json"):
    """[(kind, detail)] for a test-runner config file's changed lines. A config flag's
    unit is the whole file (RV8.3), so a later edit anywhere in it raises the flag again."""
    out = []
    is_pkg = os.path.basename(path) == "package.json"
    for old in removed:
        if COVERAGE_RE.search(old) and old not in added:
            pair = next((n for n in added if _skeleton(n) == _skeleton(old)), None)
            if pair is None or _moved(zip(_numbers(old), _numbers(pair)), "down"):
                out.append(("loosened-threshold", "coverage threshold lowered or removed: " + old.strip()[:50]))
    for line in added:
        if DESELECT_RE.search(line) and (not is_pkg or TEST_SCRIPT_RE.search(line)):
            out.append(("skipped-test", "tests deselected: " + line.strip()[:60]))
    if is_pkg:
        gone = [l for l in removed if TEST_SCRIPT_RE.search(l)]
        if gone:
            out.append(("skipped-test", "package.json test script changed or removed"))
    return out


# --- Test changes ------------------------------------------------------------

NO_TEST_CHANGES = {"delete": [], "rewrite": []}


def plan_test_changes(tasks, task=None):
    """{"delete": [...], "rewrite": [...]} from parsed plan tasks (temper_plan.parse):
    task `task`'s entries, or every task's combined when task is None."""
    out = {"delete": [], "rewrite": []}
    picked = [t for t in tasks if task is None or t["id"] == task]
    if task is not None and not picked:
        raise TamperError("the run's pinned plan has no task %d; pass a task number from its `## Task N` headings"
                          % task)
    for t in picked:
        tc = t.get("test_changes") or {}
        for kind in ("delete", "rewrite"):
            out[kind].extend(e for e in tc.get(kind, []) if e not in out[kind])
    return out


def run_test_changes(run_id, task=None, cwd=None):
    """The Test changes that apply, from the plan pinned in the run record (RV8)."""
    import temper_plan
    import temper_record
    pin = os.path.join(temper_record.run_dir(run_id, cwd), "plan.md")
    if not os.path.isfile(pin):
        if task is not None:
            raise TamperError("run %s has no pinned plan at %s, so task %d's Test changes can't be read; "
                              "pin the plan with `temper_run.py init %s --plan <plan>`, or leave out --task"
                              % (run_id, pin, task, run_id))
        sys.stderr.write("temper_tamper: note: run %s has no pinned plan at %s; no Test changes apply, so every "
                         "test deletion and rewrite is flagged\n" % (run_id, pin))
        return {"delete": [], "rewrite": []}
    try:
        tasks = temper_plan.parse(pin)
    except temper_plan.PlanError as exc:
        raise TamperError("the run's pinned plan %s can't be read (%s); re-pin it with `temper_run.py amend-plan`"
                          % (pin, exc))
    return plan_test_changes(tasks, task)


class Declared:
    """The Test changes that apply, indexed by file (BU1.7)."""

    def __init__(self, test_changes=None):
        tc = test_changes or NO_TEST_CHANGES
        import temper_plan
        self.names = {"delete": {}, "rewrite": {}}  # kind -> file -> {names}
        self.files = {"delete": set(), "rewrite": set()}  # bare file entries
        for kind in ("delete", "rewrite"):
            for entry in tc.get(kind, []) or []:
                f, name = temper_plan.split_entry(entry)
                if name is None:
                    self.files[kind].add(f)
                else:
                    self.names[kind].setdefault(f, set()).add(name)

    def any_for(self, path):
        return any(path in self.names[k] or path in self.files[k] for k in ("delete", "rewrite"))

    def names_any(self, kind, path, names):
        return bool(self.names[kind].get(path, set()) & {n for n in names if n is not None})

    def file_deleted(self, path):
        return path in self.files["delete"]


WHOLE_FILE = object()  # a flag whose unit is its whole file at head (RV8.3)
UNIT_ID_VERSION = "unit-1"  # identities by unit; the earlier line-by-line ones never match these


def flag_id(kind, path, test, unit, groups=()):
    """A flag's identity (RV8.3): its kind, path, test name (or none), the groups
    (classes, describe blocks) around it, and a hash of its unit as it is at the
    scanned commit, byte for byte. For a plan's acceptance, `test` is the task. `unit`
    is the unit's bytes, or None for an absent one. Only the hash is kept, never the text."""
    digest = "absent" if unit is None else hashlib.sha256(unit).hexdigest()
    parts = (UNIT_ID_VERSION, kind, path, test or "", "\x1f".join(str(g) for g in groups), digest)
    return hashlib.sha256("\0".join(parts).encode("utf-8")).hexdigest()[:16]


def _groups_at(lay, lineno, block=None):
    """The names of the groups enclosing a test block, or else line `lineno` of `lay`."""
    if block is not None:
        return tuple(block.get("groups") or ())
    if lay is None:
        return ()
    return tuple(g["name"] for g in lay.group_chain(lineno))


# --- scan --------------------------------------------------------------------

def scan(repo, base, head="HEAD", approval=None, amendments=(), docs_root=None, test_changes=None,
         with_counts=False):
    """Scan merge-base(base, head)..head. Returns {"flags": [...], "spec_changes": [...]}.

    Each flag is {"kind", "path", "detail", "test", "id"}: `test` is the test's
    name (None for a file-level flag or shared test code), `id` the flag's
    identity (flag_id). `test_changes` is {"delete": [...], "rewrite": [...]}
    (plan entries, BU1.7): a deleted test, a deleted test file or an edited
    assertion they name is not flagged; precise checks always are, except shared
    test code in a class or file deleted whole under `delete:`. `amendments` are
    plan.amend or spec.change events; they exempt only spec-edit and
    edited-acceptance flags on spec or plan paths (listed in spec_changes). An
    amendment that carries a `blob` (temper_record adds it) exempts only that
    version of the file: when the file at head is any other blob, the edit is
    flagged. `docs_root` defaults to temper.toml's docs_root at `approval`
    (else at the merge base), falling back to docs/temper.

    With `with_counts`, the result also has "counts": {"deleted", "rewritten",
    "declared", "undeclared"}: tests deleted (a deleted file counts its tests, or
    1 when none can be named), tests whose assertions changed, and how many of
    those the Test changes cover and don't (RV8.4).
    """
    mb = git(repo, "merge-base", base, head).strip()
    if docs_root is None:
        docs_root = docs_root_at(repo, approval or mb)
    spec_dir = docs_root.strip("/") + "/specs/"
    plans = plan_re(docs_root)
    declared = Declared(test_changes)
    amended = {}  # path -> blob of its latest amendment (None: recorded without one)
    for a in amendments:
        if a.get("path"):
            blob = a.get("blob")
            amended[a["path"]] = blob if isinstance(blob, str) and blob else amended.get(a["path"])
    flags, changes = [], []
    tally = {"deleted": {}, "rewritten": {}}  # kind -> {test key: declared?}
    diff = parse_diff(git(repo, "diff", *DIFF_SAFE, "--text", "--no-renames", "-U0", mb, head))

    head_blobs = {}
    warned = set()

    def head_blob(path):
        if path not in head_blobs:
            head_blobs[path] = _blob(repo, head, path)
        return head_blobs[path]

    def amendment_covers(path):
        if path not in amended:
            return False
        blob = amended[path]
        if blob is None:  # an amendment recorded without a blob covers the path (older temper)
            if path not in warned:
                warned.add(path)
                sys.stderr.write("temper_tamper: warning: amendment for %s has no blob; recorded by an older temper "
                                 "— re-record it with temper_record.py append\n" % path)
            return True
        return head_blob(path) == blob

    def file_unit(path):
        """A whole file as it is at head (its blob, a hash of its bytes), or None when absent."""
        blob = head_blob(path)
        return None if blob == NULL_BLOB else b"blob " + blob.encode("ascii")

    def add(kind, path, detail, test=None, unit=WHOLE_FILE, groups=(), task=None):
        """Record a flag; `unit` is its unit's bytes at head (RV8.3), WHOLE_FILE for the
        whole file, or None for an absent unit. `task` is the plan task it belongs to."""
        if kind in ("spec-edit", "edited-acceptance") and (path.startswith(spec_dir) or plans.search(path)) \
                and path in amended:
            if amendment_covers(path):
                changes.append({"kind": kind, "path": path, "detail": detail})
                return
            detail += "; edited again after its recorded amendment"
        if unit is WHOLE_FILE:
            unit = file_unit(path)
        flags.append({"kind": kind, "path": path, "detail": detail, "test": test,
                      "id": flag_id(kind, path, task or test, unit, groups)})

    for f in diff:
        path, status = f["path"], f["status"]
        if is_test_path(path):
            if status == "D":
                ok = declared.file_deleted(path) or (language(path) is None and declared.any_for(path))
                old_lay = layout(path, git(repo, "show", "%s:%s" % (mb, path), check=False))
                for i in range(max(1, len(old_lay.tests) if old_lay else 0)):
                    tally["deleted"][(path, "file", i)] = ok
                if not ok:
                    add("deleted-test", path, "test file deleted")
            else:
                _scan_test_file(repo, mb, head, f, declared, add, tally)
        elif CONFIG_RE.search(path):
            if status == "D":
                add("skipped-test", path, "test runner config deleted")
            else:
                for removed, added, _, _ in f["hunks"]:
                    # an added file has nothing to compare with: only deselection counts
                    for kind, detail in config_flags([] if status == "A" else removed, added, path):
                        add(kind, path, detail)
        if os.path.basename(path) == ".gitattributes":
            add("diff-hidden", path, ".gitattributes changed: it can hide diffs from review")
        if (is_test_path(path) or CONFIG_RE.search(path)) and status != "A" \
                and (f.get("binary") or (status == "M" and not f["hunks"])):
            add("diff-hidden", path, "changed with no readable diff (binary or attributes)")
        if plans.search(path):
            if status == "D":
                add("edited-acceptance", path, "plan file deleted")
            elif status == "M":
                old = acceptance_blocks(git(repo, "show", "%s:%s" % (mb, path), check=False))
                raw = git_bytes(repo, "show", "%s:%s" % (head, path), check=False)
                new, raw_lines = acceptance_blocks(_as_text(raw)), raw.split(b"\n")
                for task, was in old.items():  # the task is part of the identity (RV8.3)
                    now = new.get(task)
                    if now is None:
                        add("edited-acceptance", path, "%s heading removed or renamed" % task, unit=None, task=task)
                    elif now["commands"] != was["commands"]:
                        add("edited-acceptance", path, "%s acceptance command changed" % task, task=task,
                            unit=b"\n".join(raw_lines[n - 1] for n in now["lines"]))

    if approval:
        spec_diff = git(repo, "diff", *DIFF_SAFE, "--no-renames", "--name-only", approval, head, "--", spec_dir)
        for path in filter(None, spec_diff.split("\n")):
            add("spec-edit", path, "spec text changed since approval %s" % approval[:12])
    result = {"flags": flags, "spec_changes": changes}
    if with_counts:
        both = list(tally["deleted"].values()) + list(tally["rewritten"].values())
        result["counts"] = {"deleted": len(tally["deleted"]), "rewritten": len(tally["rewritten"]),
                            "declared": sum(both), "undeclared": len(both) - sum(both)}
    return result


def _block_text(lines, block):
    """A test's or group's lines, byte for byte, from its first line (decorators, comments) to its end."""
    return b"\n".join(lines[block["start"] - 1:block["end"]])


def _key_counts(blocks):
    out = {}
    for b in blocks:
        out[_key(b)] = out.get(_key(b), 0) + 1
    return out


SECTION_SKIP_RE = re.compile(r"//|/\*|\*\s|#\s")  # comment lines never hold code


def _sections(lines):
    """Per line, the lines that open the code blocks around it, outermost first (by
    indentation): tells one function from another where the scan can't name tests."""
    out, stack = [], []  # stack: (indent, text)
    for line in lines:
        text = line.strip()
        if text and not SECTION_SKIP_RE.match(text):
            indent, closes = len(line) - len(line.lstrip()), text[0] in ")]}"
            while stack and (stack[-1][0] > indent or (stack[-1][0] == indent and not closes)):
                stack.pop()
            out.append(tuple(t for _, t in stack))
            if not closes:
                stack.append((indent, text))
        else:
            out.append(tuple(t for _, t in stack))
    return out


def _assertion_items(lines, spans, lay, skip, touched, lang):
    """(line items, whole items) for loosened_assertions: every assertion of one version of
    a test file, as its assertion lines and as whole assertions. skip(line, block) leaves out
    deleted tests and classes."""
    owner = {}
    for b in sorted(lay.tests if lay else (), key=lambda b: b["start"] - b["end"]):
        owner.update(dict.fromkeys(range(b["start"], b["end"] + 1), b))  # the innermost test last
    sections, by_line, whole = _sections(lines), [], []

    def item(span, text, shape, nums):
        block = owner.get(span[0])
        return {"scope": _key(block) if block else None, "section": () if block else sections[span[0] - 1],
                "shape": shape, "nums": tuple(nums), "text": text, "span": span, "block": block,
                "touched": any(k in touched for k in range(span[0], span[1] + 1))}

    for span in sorted(set(spans.values())):
        if skip(span[0], owner.get(span[0])):
            continue
        for k in range(span[0], span[1] + 1):
            line = lines[k - 1]
            nums = _numbers(line)
            if nums and (ASSERT_RE.search(line) or _threshold_assign(line)):
                by_line.append(item(span, line, _skeleton(line), nums))
        text = "\n".join(lines[span[0] - 1:span[1]])
        nums = _numbers(text.replace("\\\n", "  "))
        if nums:
            whole.append(item(span, text, _whole_skeleton(text), nums))
    return by_line, whole


def _scan_test_file(repo, mb, head, f, declared, add, tally):
    """Flags for one added or modified test file (RV8)."""
    path, status = f["path"], f["status"]
    old_text = git(repo, "show", "%s:%s" % (mb, path), check=False) if status == "M" else ""
    raw = git_bytes(repo, "show", "%s:%s" % (head, path), check=False)
    new_text = _as_text(raw)
    old_lay, new_lay = layout(path, old_text), layout(path, new_text)
    named = old_lay is not None
    lang = language(path)
    head_lines = raw.split(b"\n")  # units are read byte for byte (RV8.3)
    old_keys = _key_counts(old_lay.tests) if old_lay else {}
    new_keys = _key_counts(new_lay.tests) if new_lay else {}
    new_by_key = {_key(b): b for b in new_lay.tests} if new_lay else {}
    shared_text = []

    def test_name(block):
        return block["name"] if block else None

    def new_test(block, from_base=True):
        """The test at head with this block's name and groups, when exactly one test has
        them there (and, for a block of the base version, exactly one had them), else None."""
        if block is None or block["name"] is None or new_lay is None:
            return None
        key = _key(block)
        if new_keys.get(key) != 1 or (from_base and old_keys.get(key) != 1):
            return None
        return new_by_key[key]

    def test_unit(block, from_base=True):
        """A flag in a test: the test's whole text at head, or the whole file when no single
        test has its name and groups (renamed, deleted, shared or unnamed; RV8.3)."""
        found = new_test(block, from_base)
        return WHOLE_FILE if found is None else _block_text(head_lines, found)

    def shared_unit():
        """Shared test code: every line of the file at head that belongs to no test."""
        if new_lay is None:
            return WHOLE_FILE
        if not shared_text:
            in_test = set()
            for b in new_lay.tests:
                in_test.update(range(b["start"], b["end"] + 1))
            shared_text.append(b"\n".join(l for i, l in enumerate(head_lines, 1) if i not in in_test))
        return shared_text[0]

    # Precise: a new skip, disable or focus marker, whatever is declared.
    for _, added, _, new_start in f["hunks"]:
        for idx, line in enumerate(added):
            if SKIP_RE.search(line):
                lineno = new_start + idx
                t = new_lay.test_at(lineno) if new_lay else None
                if t is not None:
                    unit = test_unit(t, from_base=False)
                else:  # the class or describe block it marks, or the whole file at module level
                    g = new_lay.group_at(lineno) if new_lay else None
                    unit = WHOLE_FILE if g is None else _block_text(head_lines, g)
                add("skipped-test", path, "skipped, disabled or focused: " + line.strip()[:60],
                    test=test_name(t), unit=unit, groups=_groups_at(new_lay, lineno, t))
    if status != "M":
        return  # an added file: new tests and helpers raise nothing else

    removed_at = set()
    for removed, _, old_start, _ in f["hunks"]:
        removed_at.update(range(old_start, old_start + len(removed)))

    def touched(block):
        return any(block["start"] <= n <= block["end"] for n in removed_at)

    def covered(kind, block):
        """Is this test (or its file) declared? `kind` is 'delete' or 'rewrite'."""
        if not named or block is None or block["name"] is None:
            return declared.any_for(path)  # a test the scan can't name: any entry for its file
        return declared.names_any(kind, path, (block["name"],) + tuple(block["groups"]))

    gone_tests, gone_groups = [], []
    if named:
        gone_tests = removed_blocks(old_lay.tests, new_lay.tests, touched)
        gone_groups = removed_blocks(old_lay.groups, new_lay.groups, touched)
        for b in gone_tests:
            tally["deleted"][(path, id(b))] = covered("delete", b)
            if not covered("delete", b):  # a deleted test's unit is the whole file
                add("deleted-test", path, "test no longer defined: " + (b["name"] or "?")[:60],
                    test=b["name"], groups=_groups_at(old_lay, b["line"], b))
    gone_ids = {id(b) for b in gone_tests}
    gone_group_ids = {id(g) for g in gone_groups}

    def shared_covered(lineno):
        """Shared code in a class deleted whole under delete: (or an enclosing one)."""
        return any(id(g) in gone_group_ids and declared.names_any("delete", path, (g["name"],))
                   for g in old_lay.group_chain(lineno))

    data = data_line_numbers(old_text)
    old_lines = old_text.replace("\x00", "").split("\n")
    in_assert = assertion_spans(old_lines, _line_deltas(old_lines, lang), lang)
    # a test-support or fixture file the scan can't name tests in is all shared test code
    support = not named and not (TEST_FILE_NAME_RE.search(path) or TEST_MARK_RE.search(old_text))
    base_defs = head_defs = None
    reported = set()

    # Precise: a loosened threshold, judged whole against every added assertion of its shape
    # in the same test (or the file, outside tests). A deleted test has none (RV8.3).
    new_lines = new_text.replace("\x00", "").split("\n")
    old_items = _assertion_items(
        old_lines, in_assert, old_lay, lambda n, b: id(b) in gone_ids or (named and b is None and shared_covered(n)),
        removed_at, lang)
    new_items = _assertion_items(new_lines, assertion_spans(new_lines, _line_deltas(new_lines, lang), lang), new_lay,
                                 lambda n, b: False, (), lang)
    loosened = {}  # span -> (its test, detail)
    for it, new, _ in loosened_assertions(old_items[0], new_items[0], _line_rule):
        loosened.setdefault(it["span"], (it["block"], "%s -> %s" % (it["text"].strip()[:40], new.strip()[:40])))
    for it, _, clear in loosened_assertions(old_items[1], new_items[1], lambda text: _span_rule(text, lang)):
        loosened.setdefault(it["span"], (it["block"], "%s: %s" % ("loosened bound" if clear else UNCLEAR,
                                                                  it["text"].strip()[:60])))
    for span, (block, detail) in sorted(loosened.items(), key=lambda kv: kv[0]):
        add("loosened-threshold", path, detail, test=test_name(block),
            unit=test_unit(block) if block is not None else shared_unit(), groups=_groups_at(old_lay, span[0], block))

    for removed, added, old_start, new_start in f["hunks"]:
        added_set = set(added)
        for idx, old in enumerate(removed):
            if old in added_set or not old.strip():
                continue
            lineno = old_start + idx
            is_assert = bool(ASSERT_RE.search(old) or _threshold_assign(old)) or lineno in in_assert
            block = old_lay.test_at(lineno) if named else None
            groups = _groups_at(old_lay, lineno, block)
            if in_assert.get(lineno) in loosened:
                continue  # the loosened assertion is one flag
            if support:
                add("shared-test-code", path, "shared test code changed or removed: " + old.strip()[:60])
                continue
            if not named:  # a language the scan can't name tests in: any entry for the file covers it
                if is_assert or lineno in data:
                    tally["rewritten"][(path, None)] = declared.any_for(path)
                if (is_assert or lineno in data) and not declared.any_for(path):
                    what = "changed or removed: " if is_assert else "expected data changed: "
                    add("edited-assertion", path, what + old.strip()[:60])
                if TESTDEF_RE.search(old):
                    if base_defs is None:
                        base_defs, head_defs = def_counts(old_text), def_counts(new_text)
                    name = def_name(old)
                    gone = head_defs.get(name, 0) < base_defs.get(name, 0) if name is not None \
                        else not any(TESTDEF_RE.search(l) for l in added)
                    if gone:
                        tally["deleted"][(path, name, old)] = declared.any_for(path)
                    if gone and (name, old) not in reported and not declared.any_for(path):
                        reported.add((name, old))
                        add("deleted-test", path, "test no longer defined: " + old.strip()[:60], test=name)
                continue
            if block is not None:
                if id(block) in gone_ids:
                    continue  # the deleted test is one flag; its assertions aren't flagged again
                if is_assert or lineno in data:
                    tally["rewritten"][(path, id(block))] = covered("rewrite", block)
                if (is_assert or lineno in data) and not covered("rewrite", block):
                    what = "changed or removed: " if is_assert else "expected data changed: "
                    add("edited-assertion", path, what + old.strip()[:60], test=block["name"],
                        unit=test_unit(block), groups=groups)
            elif not shared_covered(lineno):
                add("shared-test-code", path, "shared test code changed or removed: " + old.strip()[:60],
                    unit=shared_unit(), groups=groups)


def main(argv=None):
    import argparse
    p = argparse.ArgumentParser(prog="temper_tamper.py")
    sub = p.add_subparsers(dest="cmd")
    s = sub.add_parser("scan")
    s.add_argument("--base", required=True)
    s.add_argument("--head", default="HEAD")
    s.add_argument("--approval")
    s.add_argument("--run", help="read amendments and the pinned plan's Test changes from this run")
    s.add_argument("--docs-root", help="docs root (default: docs_root in temper.toml at --approval, else docs/temper)")
    s.add_argument("--task", type=int, help="with --run: apply this task's Test changes (default: every task's)")
    s.add_argument("--record", action="store_true", help="append a tamper event to --run when flags exist")
    args = p.parse_args(argv)
    if args.cmd != "scan":
        p.print_usage(sys.stderr)
        return 2
    try:
        amendments = load_amendments(args.run) if args.run else []
        test_changes = run_test_changes(args.run, args.task) if args.run else None
        result = scan(os.getcwd(), args.base, args.head, args.approval, amendments, args.docs_root, test_changes)
        if args.record:
            if not args.run:
                raise TamperError("--record needs --run <run id>; add the run id from `ls .temper/runs`")
            if result["flags"]:
                import temper_record
                kinds = sorted({f["kind"] for f in result["flags"]})
                event = {"ev": "tamper", "kind": ",".join(kinds)[:100],
                         "paths": sorted({f["path"] for f in result["flags"]})}
                if args.task:
                    event["task"] = args.task
                temper_record.append_event(args.run, event)
    except Exception as exc:  # every failure is reported with its message (X2)
        sys.stderr.write("temper_tamper: %s\n" % exc)
        return 2
    print(json.dumps(result, indent=2))
    return 1 if result["flags"] else 0


if __name__ == "__main__":
    sys.exit(main())
