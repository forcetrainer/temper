#!/usr/bin/env python3
"""temper tamper scan: flag test tampering in a change (review RV8, RV7).

Usage:
  temper_tamper.py scan --base REF [--head REF] [--approval SHA] [--run RUN_ID]
                        [--task N] [--record] [--docs-root DIR]

Git only says which files changed between merge-base(base, head) and head. Each
changed test file is then read whole, old and new, and split into its tests and
its shared code. What a test asserts and the data it expects are counted in both
versions; one there are now fewer of was edited or removed. Shared code is
compared line by line, each line with the lines that open the blocks around it.
Files that aren't code (data, logs, text) and minified ones are compared as plain lines.

- Precise checks, never covered by the plan's Test changes: a new skip, disable
  or focus marker; runner config that deselects tests or lowers a coverage
  threshold; a loosened numeric threshold; a change that hides a diff; a changed
  or removed line of shared test code (except in a class or file deleted whole
  under `delete:`); a test file whose tests can't be placed; an edited
  acceptance command in a plan; and, with --approval, any edit to spec text
  since that commit.
- Declared-change checks, flagged only when the test is not in the Test changes
  that apply (build BU1.7): a deleted test file, a test no longer defined, and
  an edited or removed assertion or row of expected data.

With --run and --task, the Test changes are that task's in the run's pinned
plan; with --run alone, every task's combined; without --run, none.

A flag is {"kind", "path", "test", "groups", "detail"}: one per kind, file and
test (its name and the classes or describe blocks around it), or per kind and
file outside tests. Nothing is remembered from one scan to the next.

An edit to a path named by a recorded `plan.amend` or `spec.change` event (read
from --run's live.jsonl) is not a flag; it is listed under "spec_changes",
unless the file changed again after the amendment (the event's `blob`, added by
temper_record). Exit 0 when nothing is flagged, 1 when something is, 2 on a
usage error. The scan catches cut corners, not deliberate disguises (RV8.6).

Python 3 standard library only.
"""

import ast
import json
import os
import re
import subprocess
import sys
from bisect import bisect_right
from collections import Counter, namedtuple
from functools import lru_cache

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

DEFAULT_DOCS_ROOT = "docs/temper"
NULL_BLOB = "0" * 40  # an amendment recorded when its file did not exist
SUBMODULE = "160000"  # the mode git gives one


def plan_re(docs_root=DEFAULT_DOCS_ROOT):
    """Plan files: <docs_root>/plans/*.md, from the same docs_root as the spec directory."""
    return re.compile("^" + re.escape(docs_root.strip("/") + "/plans/") + r".*\.md$")


TEST_PATH_RES = [
    re.compile(p) for p in (
        r"(^|/)(tests?|__tests__|spec|e2e|cypress|testing)/", r"(^|/)tests_[^/]*/",
        r"(^|/)test_[^/]*\.py$", r"(^|/)conftest\.py$", r"(^|/)tests\.py$",
        r"_test\.[A-Za-z0-9]+$", r"_spec\.[A-Za-z0-9]+$",
        r"\.(test|spec|cy)\.[A-Za-z0-9]+$", r"Tests\.cs$", r"Test\.java$",
    )
]
CONFIG_RE = re.compile(
    r"(^|/)((jest|vitest|vite|karma|playwright|cypress)\.config\.[A-Za-z0-9]+|karma\.conf\.[A-Za-z0-9]+|pytest\.ini|setup\.cfg|"
    r"pyproject\.toml|tox\.ini|\.coveragerc|package\.json)$"
)
# a test file in a language the scan can't name tests in (else a test-support or fixture file)
TEST_FILE_NAME_RE = re.compile(r"(^|/)test_[^/]*$|_test\.[A-Za-z0-9]+$|_spec\.[A-Za-z0-9]+$|"
                               r"\.(test|spec|cy)\.[A-Za-z0-9]+$|Tests?\.[A-Za-z0-9]+$|(^|/)tests\.py$")
TEST_MARK_RE = re.compile(r"#\[(\w+::)*test\]|@Test\b|\[(Fact|Theory|Test|TestMethod|TestCase)\b|"
                          r"^[ \t]*(it|describe|context|test|specify)\b\s*[('\"]|^[ \t]*def\s+test_|"
                          r"\bfunc\s+(\([^)]*\)\s*)?Test|\bfunc(tion)?\s+test|^[ \t]*@test\b|"
                          r"^[ \t]*(BOOST_\w+_)?TEST(_F|_P|_CASE\w*)?\s*\(|\btest_that\s*\(", re.M)


class TamperError(Exception):
    """An error whose message names the fix (X2)."""


def git_bytes(repo, *args, check=True):
    proc = subprocess.run(["git", "-c", "diff.relative=false", *args], cwd=repo, stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE)
    if check and proc.returncode != 0:
        raise TamperError("git %s failed (%s); check that the refs exist (git rev-parse <ref>) and run from inside the repo"
                          % (" ".join(args[:2]), proc.stderr.decode("utf-8", "replace").strip()))
    return proc.stdout


def _as_text(raw):
    """Bytes as text: a byte that isn't UTF-8 reads as its escape, CRLF as LF, a lone CR as a space."""
    return raw.decode("utf-8", "backslashreplace").lstrip("\ufeff").replace("\r\n", "\n").replace("\r", " ")


def git(repo, *args, check=True):
    return _as_text(git_bytes(repo, *args, check=check))


def is_test_path(path):
    return any(r.search(path) for r in TEST_PATH_RES)


# --- reading code: strings, comments, brackets -------------------------------

EXTENSIONS = {"python": "py", "js": "js jsx ts tsx mjs cjs mts cts", "go": "go",
              "//": "rs java kt kts cs swift scala dart c cc cpp cxx h hh hpp hxx cu m mm php groovy gradle",
              "#": "rb sh bash bats toml ini cfg coveragerc yml yaml ex exs pl r"}
SYNTAX = {ext: name for name, exts in EXTENSIONS.items() for ext in exts.split()}
JS, JVM, C = EXTENSIONS["js"], "java kt kts scala groovy gradle", "c cc cpp cxx h hh hpp hxx cu m mm"

# The vocabulary of each test runner, by file extension ("*" is every file); matched against
# code whose strings are masked as "___". To cover another call or marker, add it here.
ASSERTIONS = [
    ("*", r"\bassert\w*\b|\bexpect\s*\(|\.should\b|\bcheck\w*\(|\bverify\w*\(|"
          r"\.to(?:Be|Equal|Have|Match|Contain|Throw)\w*"),
    ("py", r"\bpytest\.(?:raises|warns|fail|deprecated_call)\b|\bself\.fail\w*\("),
    (JS, r"\bexpect(?:Async|Type|TypeOf)?(?:\.\w+)*(?:\s*\(|<)|(?<![\w.])fail\("),
    ("go", r"\b(?:t|b|f|tb|tt|T\(\))\.(?:Error|Fatal|Fail)\w*\(|\brequire\.\w+\(|\.(?:Require|Assert)\(\)\.\w+\(|"
           r"\b(?:s|ts|suite)\.(?:Not|No)?(?:Equal|Same|True|False|Nil|Error|Contains|Len|Empty|Zero|Greater|Less|"
           r"InDelta|InEpsilon|Panics|Eventually|ElementsMatch|Subset|JSONEq|Regexp|IsType|Implements|Fail)\w*\(|"
           r"\b(?:Expect|Eventually|Consistently)(?:WithOffset)?\("),
    ("rs", r"\b(?:prop|debug)_assert\w*!|\b(?:panic|unreachable)!|#\[should_panic\b"),
    (JVM, r"(?<![\w.])fail\(|\.andExpect\w*\(|\bshould(?:Be|Not|Have|Throw|Contain|Equal|Match)\w*|"
          r"\b(?:should|must)\s+(?:not\s+)?(?:be|equal|have|contain|startWith|endWith|include|matchPattern)\b|\bintercept\["),
    ("cs", r"\b\w*Assert\.\w+|\.Should\w*\(|\.Verify\w*\(|\[ExpectedException\b"),
    ("swift m mm", r"\bXCT(?:Assert|Fail|Unwrap)\w*|#require\s*\(|\bIssue\.record\("),
    ("dart", r"\bexpectLater\(|(?<![\w.])fail\("),
    (C, r"\b(?:ASSERT|EXPECT|BOOST_(?:CHECK|REQUIRE|TEST|WARN)|TEST_ASSERT|CPPUNIT_ASSERT|CU_ASSERT)\w*\s*\(|"
        r"\b(?:REQUIRE|CHECK)\w*\s*\(|\b(?:ADD_FAILURE|FAIL|FAIL_CHECK)\w*\s*\("),
    ("php", r"->(?:expect|should)\w*\(|(?:->|::)fail\("),
    ("rb", r"\bexpect\s*(?:\{|do\b)|\bis_expected\b|\.(?:to|not_to|to_not)\b|\brefute\w*|\.(?:must|wont)_\w+|\bflunk\b"),
    ("ex exs", r"\brefute\w*|\bflunk\b"),
    ("sh bash bats", r"^[ \t]*(?:\[\[?|test)[ \t]|^[ \t]*fail\b"),
    ("pl", r"^[ \t]*(?:ok|is|isnt|like|unlike|is_deeply|cmp_ok|isa_ok|can_ok|fail)\b"),
    ("r", r"\bexpect_\w+\("),
]
SKIPS = [
    ("*", r"@(?:unittest\.)?skip\w*\b|\b(?:pytest\.)?mark\.(?:skip\w*|xfail)\b|\bpytest\.(?:skip|xfail|importorskip)\(|"
          r"\bunittest\.(?:skip\w*|expectedFailure)\s*\(|@(?:unittest\.)?expectedFailure\b|\bSkipTest\b|\.skipTest\(|"
          r"(?<![\w.])[xf](?:it|describe|test|context|specify)(?:\.each)?\s*[(\"]|"
          r"\b(?:it|test|describe|context|specify|suite)(?:\.\w+)*\.(?:skip|todo|only|fixme|fail|fails|failing|skipIf|runIf)\b|"
          r"\bt\.Skip(?:Now|f)?\(|#\[ignore\b|@Disabled\w*|@Ignore(?:Rest|If)?\b"),
    ("py", r"(?<![\w.])(?<!def )(?:skip|xfail)\(\s*\"|(?<![\w.])importorskip\(|\bcollect_ignore(?:_glob)?\b|"
           r"\b__test__\s*=\s*False\b"),
    (JS, r"\b(?:this|ctx|t)\.(?:skip|todo)\(|\btestInfo\.(?:skip|fixme|fail)\(|(?<![\w.])pending\(\s*[)\"]|"
         r"^[ \t]*(?:it|test|describe)\(\s*\"_*\"\s*,\s*\{[^{}]{0,300}?\b(?:skip|todo|only|fails)\s*:(?!\s*(?:false|undefined)\b)"),
    ("go", r"(?:\b(?:b|f|tb|tt)|\bT\(\))\.Skip\(|(?<!\bt)\.Skip(?:f|Now)\(|(?<![\w.])Skip\(|"
           r"(?<![\w.])[PXF](?:It|Describe|Context|When|Entry|Specify|DescribeTable)\("),
    ("rs", r"#\[cfg_attr\([^\]]{0,300}\bignore\b"),
    (JVM, r"\bassum(?:e|ing)\w*\s*\(|(?:@Test|\.config)\([^)\n]*\benabled\s*=\s*false\b|@(?:Enabled\w+|Requires|PendingFeature)\b|"
          r"(?<![\w.])(?:ignore|cancel)\(\s*\""),
    ("cs", r"\[\w+\([^\]]{0,300}\bSkip\s*=|(?<!\w)\[(?:[^\]\n]{0,300},\s*)?(?:Ignore|Explicit)\b|\bAssert\.(?:Ignore|Inconclusive|Skip\w*)\s*\(|"
           r"\bSkip\.If(?:Not)?\("),
    ("swift m mm", r"\bXCTSkip\w*|\bXCTExpectFailure\b|\bwithKnownIssue\b|@(?:Test|Suite)\([^\n]*\.(?:disabled|enabled)\b"),
    ("dart", r"\bskip\s*:(?!\s*(?:false|null)\b)|\bsolo\s*:\s*true\b|@Skip\b|\bmarkTestSkipped\("),
    (C, r"\bGTEST_SKIP\w*|\bDISABLED_\w+|\bSKIP\s*\(|\bTEST_IGNORE\w*|\bdoctest::skip\b|\bunit_test::(?:disabled|enable_if)\b"),
    ("php", r"\bmarkTest(?:Skipped|Incomplete)\b|\}\s*\)\s*->(?:skip|only|todo)\w*\("),
    ("rb", r"^[ \t]*(?:skip|pending)\b(?=[ \t]*(?:$|[(\"]|(?:if|unless)\b))|^[ \t]*[xf](?:example|feature|scenario)\b|"
           r"^[ \t]*[xf](?:it|describe|context|specify)[ \t]+\"|"
           r"^[ \t]*(?:RSpec\.)?(?:it|describe|context|specify|example|feature|scenario)\b[^\n]*,\s*"
           r"(?::(?:skip|pending|focus)\b|(?:skip|pending|focus):(?!\s*(?:false|nil)\b))"),
    ("ex exs", r"@(?:module|describe)?tag\s+(?::skip\b|skip:)"),
    ("sh bash bats", r"^[ \t]*skip\b(?=[ \t]*(?:$|\"))"),
    ("pl", r"^[ \t]*skip\b|\bskip_all\b|\b(?:SKIP|TODO):"),
    ("r", r"(?<![\w.$])skip(?:_(?:if|on|unless)\w*)?\("),
]


# calls that hold a test's cases: (files, pattern, their rows). Rows: "whole", the call is one
# case; a number, its arguments from that one on hold them, a list or array one case per entry.
CASES = [("py", r"\bparametrize\s*(?=\()", 1), (JVM, r"@(?:Csv|CsvFile|Value|Enum)Source\s*(?=\()", 0),
         ("cs", r"\b(?:InlineData|DataRow)\s*(?=\()", "whole")]
CODE = {ext for exts, _ in ASSERTIONS for ext in exts.split()} - {"*"}  # files the scan reads as code
LONG_LINE = 20000  # characters: a file with a longer line is minified


def extension(path):
    return os.path.basename(path).lower().rpartition(".")[2]


def is_plain(path, *texts):
    """Is a file compared as plain lines, never parsed (RV8.3): data, logs, text, minified code?"""
    return extension(path) not in CODE or any(len(line) > LONG_LINE for text in texts for line in text.split("\n"))


@lru_cache(maxsize=None)
def vocabulary(kind, ext):
    """One pattern for the assertions or the skip markers of files with this extension."""
    table = {"assertions": ASSERTIONS, "skips": SKIPS}[kind]
    return re.compile("|".join(p for exts, p in table if exts == "*" or ext in exts.split()), re.M)


JS_REGEX_PREV = set("(,=:[!&|?{};+-*%<>~^") | {
    "", "return", "typeof", "case", "do", "else", "in", "of", "instanceof", "new", "delete", "void", "throw",
    "yield", "await"}
DOUBLE, SINGLE = r'"[^"\\\n]*(?:\\.[^"\\\n]*)*"', r"'[^'\\\n]*(?:\\.[^'\\\n]*)*'"
TRIPLE = r'"""(?:\\.|[^\\])*?"""|' r"'''(?:\\.|[^\\])*?'''"
SLASH_COMMENT = r"//[^\n]*|/\*.*?(?:\*/|\Z)"
CHAR = r"'(?:\\[^'\n]{1,10}|[^'\\\n])'"  # 'x' is one character; a Rust lifetime ('a) is not a string
# a Go example's `// Output:` comment is what `go test` checks, so it is read as a string
GO_OUTPUT = r"(?<=[\n\t])//[ \t]*(?i:(?:unordered )?output:)[^\n]*(?:\n[ \t]*//[^\n]*)*"
# syntax -> (comment, string); a quote with no partner on its line is text
LEXICON = {
    "python": (r"#[^\n]*", "|".join((TRIPLE, DOUBLE, SINGLE))),
    "#": (r"(?<!\S)#[^\n]*|(?<=\n);[^\n]*", "|".join((TRIPLE, DOUBLE, SINGLE))),
    "js": (SLASH_COMMENT, "|".join((r"`[^`\\]*(?:\\.[^`\\]*)*`", DOUBLE, SINGLE))),
    "go": (SLASH_COMMENT, "|".join((GO_OUTPUT, r"`[^`]*`", DOUBLE, CHAR))),
    "//": (SLASH_COMMENT, "|".join((DOUBLE, CHAR))),
    None: (r"(?!)", "|".join((DOUBLE, SINGLE))),
}
TOKENS = {syntax: re.compile(r"(?P<string>%s)|(?P<comment>%s)|(?P<space>\s+)|[\w$]+|." % (string, comment), re.S)
          for syntax, (comment, string) in LEXICON.items()}
REGEX_RUN = re.compile(r"[^/\\\[\n]*(?:\\[^\n][^/\\\[\n]*)*")
REGEX_CLASS = re.compile(r"\[[^\]\\\n]*(?:\\[^\n][^\]\\\n]*)*\]")


def syntax_of(path):
    return SYNTAX.get(extension(path))


def language(path):
    """'python', 'js' or 'go' for a file whose tests the scan can name, else None."""
    syntax = syntax_of(path)
    return syntax if syntax in ("python", "js", "go") else None


def _line_end(text, i):
    end = text.find("\n", i)
    return len(text) if end < 0 else end


def _regex_end(text, i, dead):
    """Where the JS regex literal opening at i ends, or None when it doesn't on its line."""
    p = i + 1
    while text[p:p + 1] != ">" or p > i + 1:
        p = REGEX_RUN.match(text, p).end()
        c = text[p:p + 1]
        if c == "/":
            return re.compile("[a-z]*").match(text, p + 1).end()
        if c != "[":
            dead["/"] = _line_end(text, i)
            return None
        m = REGEX_CLASS.match(text, p) if p >= dead.get("[]", 0) else None
        if not m:
            dead["[]"] = _line_end(text, p)
            return None
        p = m.end()
    return None


def mask(text, syntax):
    """(code, masked), both as long as `text`: code has its comments blanked; masked also has
    every string and regex literal as a double-quoted run of `_`, so what is left is code."""
    code, masked, prev, i = [], [], "", 0
    match = TOKENS[syntax].match
    dead = {}  # opening character -> how far it is known to have no partner, so each line is read once
    while i < len(text):
        c, kind, tok = text[i], None, None
        if i < dead.get(c, 0):
            tok = c
        elif c == "/" and syntax == "js" and text[i + 1:i + 2] not in ("/", "*"):
            tok = c
            if prev in JS_REGEX_PREV and text[i - 1:i] != "<":  # else a division, or </tag>
                end = _regex_end(text, i, dead)
                kind, tok = ("string", text[i:end]) if end else (None, c)
        if tok is None:
            m = match(text, i)
            kind, tok = m.lastgroup, m.group()
            if kind is None and (c in '"`' or c == "'" and SINGLE in LEXICON[syntax][1]):
                dead[c] = len(text) if c == "`" else _line_end(text, i)
        i += len(tok)
        if kind == "comment":
            tok = re.sub(r"[^\n]", " ", tok)
        code.append(tok)
        if kind == "string":
            tok = prev = '"' + "_" * (len(tok) - 2) + '"'
        elif kind is None:
            prev = tok
        masked.append(tok)
    return "".join(code), "".join(masked)


def brackets(masked):
    """({open position: close position}, do they all balance?)."""
    close, stack, balanced = {}, [], True
    for m in re.finditer(r"[()\[\]{}]", masked):
        if m.group() in "([{":
            stack.append(m)
        elif stack and stack[-1].group() + m.group() in ("()", "[]", "{}"):
            close[stack.pop().start()] = m.start()
        else:
            balanced = False
    return close, balanced and not stack


def split_args(masked, close, opened):
    """[(start, end)]: the comma-separated parts inside the bracket at `opened`."""
    out, start, i, end = [], opened + 1, opened + 1, close.get(opened, len(masked))
    stop = re.compile(r"[,(\[{]")
    while True:
        m = stop.search(masked, i, end)
        if m and m.group() != ",":
            i = close.get(m.start(), m.start()) + 1
            continue
        if masked[start:m.start() if m else end].strip():
            out.append((start, m.start() if m else end))
        if not m:
            return out
        start = i = m.end()


def _line_deltas(lines, lang):
    """Per-line bracket depth change, outside strings, comments and regex literals."""
    masked, deltas, pos = mask("\n".join(lines), lang)[1], [], 0
    for line in lines:
        part = masked[pos:pos + len(line)]
        deltas.append(sum(map(part.count, "([{")) - sum(map(part.count, ")]}")))
        pos += len(line) + 1
    return deltas


def _brace_end(lines, deltas, i):
    """The 1-based last line of the bracketed block opening on line i (1-based).

    A block that never closes (in a language the scan can't read well) ends before the
    next line indented no deeper than its first, so it can't swallow the code after it."""
    depth = 0
    for j in range(i, min(len(lines), i + 500) + 1):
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


# --- which numbers bound an assertion, and which way they loosen -------------

# A number-like token: a full numeric literal (exponent, leading dot, underscores), or
# anything else starting like one (0x1f, 1.5f, 2nd), which _number can't read as a value.
NUM_RE = re.compile(r"(?<![\w.])-?(?:\d|\.\d)[\w.]*(?:(?<=[eE])[+-]\d[\w.]*)?")
NUM_LITERAL_RE = re.compile(r"-?(?:\d(?:_?\d)*(?:\.(?:\d(?:_?\d)*)?)?|\.\d(?:_?\d)*)(?:[eE][+-]?\d(?:_?\d)*)?")
# a word of a limit's name -> the way its number loosens; None: any change does
LIMIT_WORDS = {"min": "down", "minimum": "down", "max": "up", "maximum": "up", "timeout": "up", "tolerance": "up",
               "delta": "up", "epsilon": "up", "atol": "up", "rtol": "up",
               "threshold": None, "limit": None, "budget": None}
ARG_WORDS = dict(LIMIT_WORDS, abs="up", rel="up", tol="up", accuracy="up", places="down", digits="down", precision="down")
BOUND_CALL_RE = re.compile(
    r"\b(?:\w*?(?:(?P<down>Greater|Above)|(?P<up>Less|Below))(?![a-z])\w*|"
    r"(?:\w*_)?(?:(?P<down2>greater|above)|(?P<up2>less|below))(?![a-z])\w*|"
    r"\w+_(?:(?P<down3>G[TE])|(?P<up3>L[TE]))|(?P<near>InDelta\w*|InEpsilon\w*|\w+_NEAR|(?:be_)?within)|"
    r"(?P<places>\w*AlmostEqual\w*|toBeCloseTo))\s*\(")
JVM_EQUALS_RE = re.compile(r"\bassert\w*Equals\s*\(")
BOUND_ARG_RE = re.compile(r"([A-Za-z_]\w*)\s*[=:](?![=:])\s*([^,)\]}]*)")
COMPARE_RE = re.compile(r"(?P<type><[\w\s,.|&\[\]\"<>]*>(?=\())|(?P<open>[(\[{])|(?P<close>[)\]}])|(?P<nest>\b(?:for|lambda|function|func)\b|[=-]>)|"
                        r"(?<![=<>!\-])(?P<cmp>>=|<=|>|<)(?![=<>])")
UNCLEAR_RE = re.compile(r"^\s*(?:\}\s*else\s+)?if\b|\bassertFalse\b|\bassertNot\w*|\btoBeFalsy\b|"
                        r"\btoBe\(\s*false\s*\)|\.not\.|(?<!\bis )\bnot\b(?!\s+in\b)|(?<!\w)!(?!=)")


def _number(tok):
    """A numeric token's value, or the token itself (a str) when it isn't a plain literal."""
    return float(tok.replace("_", "")) if NUM_LITERAL_RE.fullmatch(tok) else tok


def name_words(name):
    """The lower-cased words of a name: max_retries, maxRetries -> max, retries."""
    return [w.lower() for w in re.findall(r"[A-Z]+(?![a-z])|[A-Z]?[a-z]+", name.replace("_", " "))]


def limit_way(words, table):
    """'down', 'up' or None (any change) for a limit's name; False when it names no limit."""
    ways = {table[w] for w in words if w in table}
    return next((way for way in ("down", "up", None) if way in ways), False)


def _comparators(text):
    """[(position, comparator)] outside any block, function or comprehension."""
    stack = [[False, []]]  # per open bracket: is it such a scope, and the comparators in it
    for m in COMPARE_RE.finditer(text):
        if m.group("open"):
            stack.append([m.group() == "{", []])
        elif m.group("nest"):
            stack[-1][0] = True
        elif m.group("cmp"):
            stack[-1][1].append((m.start(), m.group()))
        elif m.group("close") and len(stack) > 1:
            nested, found = stack.pop()
            stack[-1][1].extend([] if nested else found)
    return [] if stack[0][0] else stack[0][1]


def bounds(text, words=(), ext=""):
    """{number index: 'up' | 'down' | None}: the numbers of one masked assertion that bound
    it, with the way each loosens it; None when any change counts, because the direction
    can't be read with certainty (RV8). `words` is the name of the limit it sets, if any."""
    numbers = [m.start() for m in NUM_RE.finditer(text)]
    if words:
        return dict.fromkeys(range(len(numbers)), limit_way(words, LIMIT_WORDS))
    spans, close = [], brackets(text)[0]
    calls = list(BOUND_CALL_RE.finditer(text))
    for m in calls:
        args = [a for a in split_args(text, close, m.end() - 1) if not re.match(r"\s*\w+\s*=(?!=)", text[a[0]:a[1]])]
        if m.group("places"):  # the digits compared: fewer is looser
            spans += [(a, b, "down") for a, b in args[1 if m.group("places") == "toBeCloseTo" else 2:]]
            continue
        if m.group("near"):  # how far off it may be: more is looser
            spans += [(a, b, "up") for a, b in args[2:] or args]
            continue
        bound = args[1:] or args  # assertLess(value, bound), toBeLessThan(bound)
        if any(a <= n < b for a, b in bound for n in numbers):
            spans += [(a, b, "down" if any(m.group(g) for g in ("down", "down2", "down3")) else "up") for a, b in bound]
        else:  # the bound sits on the left
            spans += [(a, b, None) for a, b in args]
    for m in JVM_EQUALS_RE.finditer(text) if ext in JVM.split() else ():
        args = [a for a in split_args(text, close, m.end() - 1) if not re.fullmatch(r'\s*"_*"\s*', text[a[0]:a[1]])]
        if len(args) == 3 and NUM_RE.fullmatch(text[args[2][0]:args[2][1]].strip()):
            spans.append(args[2] + ("up",))  # assertEquals(want, got, how far off it may be)
    for m in BOUND_ARG_RE.finditer(text):
        way = limit_way(name_words(m.group(1)), ARG_WORDS)
        if way is not False:
            spans.append((m.start(2), m.end(2), way))
    found = [] if calls else _comparators(text)
    if len(found) == 1:
        pos, sign = found[0]
        if any(n > pos for n in numbers):
            spans.append((pos, len(text), "down" if sign[0] == ">" else "up"))
        else:
            spans.append((0, pos, None))
    elif found:
        spans.append((0, len(text), None))
    unclear, out = bool(UNCLEAR_RE.search(text)), {}
    for a, b, way in spans:
        for i, n in enumerate(numbers):
            if a <= n < b:
                out[i] = None if unclear or out.get(i, way) != way else way
    return out


# --- one version of a file ---------------------------------------------------

# tests and groups (classes, describe blocks): a name (None when the scan can't read it), the
# names of the groups around it, outermost first, and its first and last line (1-based)
Block = namedtuple("Block", "name groups start end")
# an assertion (or a line that sets a named limit), or a piece of expected data
Item = namedtuple("Item", "kind text shape nums masked words first last")

JS_BLOCK_RE = re.compile(r"^[ \t]*(?P<head>(?:x|f)?(?P<word>it|test|describe)(?P<mods>(?:\.\w+)*))\s*(?=[(\"])", re.M)
# modifiers that still declare a test: it.only, test.skip, test.each(...)(...), ...
JS_TEST_MODS = {"only", "skip", "todo", "fixme", "fail", "fails", "failing", "concurrent", "each",
                "sequential", "skipIf", "runIf"}
JS_CURRIED = {"each", "skipIf", "runIf"}  # their title comes in a second call
GO_TEST_RE = re.compile(r"^[ \t]*func\s+(?:\(\s*(?:\w+\s+)?\*?\s*(\w+)(?:\[[^\]]*\])?\s*\)\s*)?(Test\w*)\s*(?=\()", re.M)

ASSIGN = (r"^[ \t]*(?:[A-Za-z_$][\w$]*[ \t]+)*?(?P<names>[\w$.]+(?:\[[^\]\n]*\])*(?:[ \t]*,[ \t]*[\w$.]+)*)"
          r"[ \t]*(?::=|=(?![=>])|:(?![=:\n]))")
GO_TYPED = (r"^[ \t]*(?:(?:var|const)[ \t]+)?(?!(?:var|const|if|for|switch|return)\b)"
            r"(?P<typed>\w+(?:[ \t]*,[ \t]*\w+)*)[ \t]+[^\n=:;\"!<>]+=(?!=)")  # `const want int = 5`


@lru_cache(maxsize=None)
def statement_re(ext):
    """What starts an assertion or expected data in files with this extension."""
    parts = [("assign", ASSIGN), ("assert", vocabulary("assertions", ext).pattern), ("list", r"[(\[{]")]
    if ext in JS.split():
        parts.insert(2, ("each", r"\.each\s*(?=\"_*\")"))
    parts = [("cases", pattern) for exts, pattern, _ in CASES if ext in exts.split()] + parts
    if ext == "go":
        parts = [("guard", r"^[ \t]*(?:\}[ \t]*else[ \t]+)?(?:if|switch)\b"), ("decl", GO_TYPED)] + parts[:-1] + [
            ("list", r"\[[^\]\n]*\][\w.*\[\]]*\{|\}\{")]
    return re.compile("|".join("(?P<%s>%s)" % part for part in parts), re.M)


EXPECTED_WORDS = {"want", "wanted", "expected"}
LIST_AFTER = {"in", "of", "return", "yield", "and", "or", "not", "else", "case", "await"}  # `x in [...]`, not `x[...]`
GO_FAIL_RE = re.compile(r"\.(?:Fatal|Fatalf|Error|Errorf|Fail|FailNow)\s*\(")
STOP_RE = re.compile(r"[()\[\]{}\n;]")
CHAIN_RE = re.compile(r"\s*\??(?:\.|->)[A-Za-z_]")  # the next line carries on: `.toBe(3)`
SPACE_RE = re.compile(r"(?:\\\n|\s+)+")


class Source:
    """One version of a file: its text with and without strings, its tests and its groups."""

    def __init__(self, path, text):
        self.lang, self.raw = language(path), text.replace("\x00", "")  # NUL bytes must not hide a test
        self.syntax, self.ext = syntax_of(path), extension(path)
        self.skips = vocabulary("skips", self.ext)
        self.code, self.masked = mask(self.raw, self.syntax)
        self.close, balanced = brackets(self.masked)
        self.deltas = None  # (its lines, their bracket depth changes), worked out when first needed
        self.starts = [0] + [m.end() for m in re.finditer("\n", self.raw)]
        self.tests, self.groups, self.describes = [], [], {}
        self.placed = True  # can its tests be told apart?
        if self.lang == "python":
            try:
                self._python(ast.parse(self.raw).body, ())
            except (SyntaxError, ValueError, RecursionError, MemoryError):
                self.placed = False
        elif self.lang:
            self.placed = balanced
            if balanced:
                self._js() if self.lang == "js" else self._go()
        self.test_at, self.group_at = self._owners(self.tests), self._owners(self.groups)

    def line_of(self, pos):
        return bisect_right(self.starts, pos)

    def line_span(self, n):
        return self.starts[n - 1], self.starts[n] - 1 if n < len(self.starts) else len(self.raw)

    @staticmethod
    def _owners(blocks):
        """{line: the innermost block holding it}."""
        out = {}
        for b in sorted(blocks, key=lambda b: b.start - b.end):
            out.update(dict.fromkeys(range(b.start, b.end + 1), b))
        return out

    def _python(self, body, parents):
        for node in body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                start = min([d.lineno for d in node.decorator_list] + [node.lineno])
                block = Block(node.name, parents, start, node.end_lineno)
                if isinstance(node, ast.ClassDef):
                    self.groups.append(block)
                    self._python(node.body, parents + (node.name,))
                elif node.name.startswith("test"):
                    self.tests.append(block)

    def _js(self):
        found, title_re, call_re = [], re.compile(r'\(\s*("_*")'), re.compile(r'(?:"_*")?\s*(?=\()')
        for m in JS_BLOCK_RE.finditer(self.masked):
            mods = set(m.group("mods").split(".")) - {""}
            group = "describe" in mods or m.group("word") == "describe"
            if "configure" in mods if group else mods - JS_TEST_MODS:
                continue  # hooks and settings (test.beforeEach, test.use) are shared code
            opened = call_re.match(self.masked, m.end())
            if opened and mods & JS_CURRIED and self.masked[m.end()] == "(":
                opened = call_re.match(self.masked, self.close[opened.end()] + 1)
            if not opened:
                continue
            title = title_re.match(self.masked, opened.end())
            name = re.sub(r"\\(['\"`])", r"\1", self.code[title.start(1) + 1:title.end(1) - 1]) if title else None
            start = m.start("head")
            found.append((group, name, start, self.close[opened.end()]))
            if group:
                end = self.line_span(self.line_of(start))[1]  # the line without its title and modifiers
                cut = title.span(1) if title and title.end(1) <= end else (end, end)
                self.describes[self.line_of(start)] = "describe" + self.text(m.end(), cut[0]) + self.text(cut[1], end)
        around = []
        for group, name, start, end in found:
            around = [g for g in around if g[1] > start]
            block = Block(name, tuple(g[0] for g in around), self.line_of(start), self.line_of(end))
            (self.groups if group else self.tests).append(block)
            if group:
                around.append((name, end))

    def _go(self):
        for m in GO_TEST_RE.finditer(self.masked):
            body = self.masked.find("{", self.close[m.end()])
            self.tests.append(Block(m.group(2), (m.group(1),) if m.group(1) else (), self.line_of(m.start(2)),
                                    self.line_of(self.close.get(body, m.end()))))

    def text(self, a, b):
        """Code from a to b without its comments and layout: no line breaks, and no spaces
        outside strings but those between two words."""
        out, last = [], a
        for m in SPACE_RE.finditer(self.masked, a, b):
            s, e = m.span()
            trailing = a < s and self.masked[s - 1] == "," and self.masked[e:e + 1] in (")", "]", "}") and "\n" in m.group()
            out.append(self.code[last:s - trailing])
            if a < s and e < b and re.match(r"\w\w", self.masked[s - 1] + self.masked[e]):
                out.append(" ")
            last = e
        return "".join(out + [self.code[last:b]]).strip(",;")

    def _statement_end(self, start, reach, block_ok):
        """Where the statement at `start` ends: the first line break, `;` or closing bracket
        past `reach` that is outside brackets, or the block it heads (unless `block_ok`)."""
        i = start
        while True:
            m = STOP_RE.search(self.masked, i)
            if not m:
                return len(self.masked)
            p, i = m.start(), m.end()
            if m.group() in "([{":
                if m.group() == "{" and p >= reach and not block_ok and re.search(r"[\w)]\s*$", self.masked[max(start, p - 20):p]):
                    return p
                if p not in self.close:
                    if self.deltas is None:
                        self.deltas = self.raw.split("\n"), _line_deltas(self.masked.split("\n"), None)
                    return self.line_span(_brace_end(*self.deltas, self.line_of(p)))[1]
                i = self.close[p] + 1
            elif p >= reach and not (m.group() == "\n" and (self.masked[p - 1] == "\\"
                                                            or CHAIN_RE.match(self.masked, p))):
                return p

    def _item(self, kind, a, b, words=(), label=""):
        a = min(b, a + re.match(r"\s*", self.masked[a:b]).end())
        masked, nums, shape = None, (), None
        if kind == "assert":
            masked = self.masked[a:b].replace("\\", " ")
            nums = tuple(_number(n) for n in NUM_RE.findall(masked))
            shape = re.sub(r"\s+", "", NUM_RE.sub("\0", re.sub('"_*"', '""', masked)))
            shape = re.sub(r'(?:,\w?"")?,?(?=[)\]}]|$)', "", shape)  # nor its message or a trailing comma
        return Item(kind, label + self.text(a, b), shape, nums, masked, words,
                    self.line_of(a), self.line_of(max(a, b - 1)))

    def items(self):
        """Every assertion and every piece of expected data in the file."""
        out, pos, done, in_list, masked = [], 0, 0, 0, self.masked
        statement, opener = statement_re(self.ext), re.compile(r"[(\[{]")
        case_rows = next((rows for exts, _, rows in CASES if self.ext in exts.split()), None)
        while True:
            m = statement.search(masked, pos)
            if not m:
                return out
            start, pos = m.start(), m.end()
            if m.group("assert"):
                first = max(self.starts[self.line_of(start) - 1], done)
                brace = masked.rfind("{", first, start)
                if brace >= 0 and self.close.get(brace, start) >= start:
                    first = brace + 1  # `it('a', () => { expect(...)`: only what is inside
                first += re.match(r"[\s)\]};,]*", masked[first:start]).end()
                pos = done = max(pos, self._statement_end(first, start, self.ext in ("py", "rb")))
                out.append(self._item("assert", first, pos))
            elif m.group("assign") or self.lang == "go" and m.group("decl"):
                names = m.group("names") or m.group("typed")
                words = name_words(names)
                limit = limit_way(words, LIMIT_WORDS) is not False
                if limit or EXPECTED_WORDS & set(words) or re.fullmatch(r"[A-Z][A-Z0-9_]+", names):
                    pos = done = self._statement_end(start, pos, True)
                    out.append(self._item("assert" if limit else "data", start, pos, words if limit else ()))
            elif self.lang == "js" and m.group("each"):  # a template table: one row per line
                end = masked.index('"', pos + 1)
                for n in range(self.line_of(pos), self.line_of(end) + 1):
                    a, b = self.line_span(n)
                    out.append(self._item("data", max(a, pos), min(b, end)))
            elif case_rows is not None and m.group("cases"):
                if pos not in self.close:
                    continue
                if case_rows == "whole":
                    spans = [(start, self.close[pos] + 1)]
                else:
                    spans = split_args(masked, self.close, pos)[case_rows:case_rows + 1 if self.lang else None]
                for a, b in spans:
                    a += re.match(r"\s*(?:\w+\s*=(?!=)\s*)?", masked[a:b]).end()
                    listed = case_rows != "whole" and self.close.get(a) == a + len(masked[a:b].rstrip()) - 1
                    for c, d in split_args(masked, self.close, a) if listed else [(a, b)]:
                        out.append(self._item("data", c, d))
                    pos = in_list = b
            elif m.group("list"):
                if pos > in_list and pos - 1 in self.close and self._is_table(pos - 1):
                    in_list = self.close[pos - 1]
                    before = masked[max(self.starts[self.line_of(pos) - 1], pos - 200):pos - 1].rstrip()
                    name = re.search(r"([\w$.]+)\s*(?::[^=\n]*)?:?=$", before) if before.endswith("=") else None
                    for a, b in split_args(masked, self.close, pos - 1):
                        out.append(self._item("data", a, b, label=name.group(1) + ": " if name else ""))
            else:  # a Go `if` or `switch`: an assertion when its block fails the test
                body = opener.search(masked, pos)
                while body and body.group() != "{":
                    body = opener.search(masked, self.close.get(body.start(), body.start()) + 1)
                end = self.close.get(body.start()) if body else None
                if end and masked.startswith("switch", start + len(m.group()) - 6):
                    out.extend(self._switch(start, body.start(), end))
                elif end and GO_FAIL_RE.search(masked, body.start(), end):
                    pos = done = end + 1
                    out.append(self._item("assert", start, pos))

    def _switch(self, start, opened, end):
        """A Go `switch` with a clause that fails the test: its subject and case labels are one
        assertion. What its clauses hold is read as usual."""
        flat, i = [], opened + 1  # the stretches of its body outside nested braces
        while i < end:
            brace = self.masked.find("{", i, end)
            brace = end if brace < 0 else brace
            flat.append((i, brace))
            i = self.close.get(brace, brace) + 1
        if not any(GO_FAIL_RE.search(self.masked, a, b) for a, b in flat):
            return []
        labels = [self.text(*m.span()) for a, b in flat
                  for m in re.compile(r"\bcase\b[^:\n]*:|\bdefault\s*:").finditer(self.masked, a, b)]
        first = self.line_of(start)
        return [Item("assert", self.text(start, opened) + "".join(sorted(labels)), None, (), None, (), first, first)]

    def _is_table(self, p):
        """Is the bracket at p a literal list or table, not a call, an index or a block?"""
        if self.lang == "go":
            return True
        opener, rest = self.masked[p], self.masked[self.close[p] + 1:self.close[p] + 40]
        before = re.search(r"(\w+|\S)\s*$", self.masked[max(0, p - 40):p])
        before = before.group(1) if before else ""
        if opener == "[" or opener == "(" and self.lang == "python" and (  # a tuple that holds a literal
                re.search(r'"|(?<![\w.])\.?\d', self.masked[p + 1:self.close[p]]) and
                (len(split_args(self.masked, self.close, p)) > 1 or
                 re.search(r",\s*$", self.masked[max(p, self.close[p] - 80):self.close[p]]))):
            return (before in LIST_AFTER or not re.match(r'[\w)\]"#]', before)) \
                and not re.match(r"\s*=(?!=)|\s*\)\s*=>", rest)  # an unpacking target
        return (before == "=" or before in ("in", "of")) and (
            opener == "{" or bool(re.match(r"\(\s*[(\[{]", self.masked[p:p + 200])))

    def lines(self):
        """[(line number, its text, the texts of the lines that open the blocks around it)] of
        every line of code, by indentation. A describe line stands without its title and
        opens nothing: renaming or adding one changes no test (see group_homes)."""
        out, stack = [], []  # stack: (indent, text)
        for n in range(1, len(self.starts) + 1):
            a, b = self.line_span(n)
            code = self.code[a:b]
            indent = len(code) - len(code.lstrip())
            text = self.text(a, b)
            if not code.strip():
                continue
            if a and self.masked[a - 1] == "_":  # inside a string
                out.append((n, text, tuple(t for _, t in stack)))
                continue
            closes = code.strip()[0] in ")]}"
            while stack and (stack[-1][0] > indent or (stack[-1][0] == indent and not closes)):
                stack.pop()
            around = tuple(t for _, t in stack)
            if n in self.describes:
                text, around = self.describes[n], ()
            elif not closes:
                stack.append((indent, text))
            if not re.fullmatch(r"[)\]};,\s]*", text):
                out.append((n, text, around))
        return out


def test_names(path, text):
    """The names of a file's tests and groups as the scan names them, or None when it can't."""
    if not language(path) or is_plain(path, text):
        return None
    src = Source(path, text)
    if not src.placed:
        return None
    return {name for b in src.tests + src.groups for name in (b.name,) + b.groups}


# --- comparing two versions of a test file -----------------------------------

def missing(olds, news):
    """Of the old (key, value) pairs, the values of those beyond the times their key is in `news`."""
    left, out = Counter(key for key, _ in news), []
    for key, value in olds:
        if left[key] > 0:
            left[key] -= 1
        else:
            out.append(value)
    return out


def loosened(gone, new, ext=""):
    """[(assertion, is its direction clear?)]: the gone assertions that a new one of the same
    scope and shape loosens. Both lists hold (scope, item)."""
    pools, rules, out = {}, {}, []
    for scope, it in new:
        if it.nums:
            pools.setdefault((scope, it.shape), []).append(it.nums)
    for scope, it in gone:
        key = (scope, it.shape)
        if key not in pools:
            continue
        if key not in rules:
            rules[key] = []
            for i, way in bounds(it.masked, it.words, ext).items():
                values = {nums[i] for nums in pools[key]}
                if any(isinstance(v, str) for v in values):
                    way = None  # a number that can't be read as a value
                rules[key].append((i, way, values, way and (max if way == "up" else min)(values)))
        verdicts = set()
        for i, way, values, loosest in rules[key]:
            old = it.nums[i]
            if way is None or isinstance(old, str):
                verdicts.add(False if values != {old} else None)
            elif loosest > old if way == "up" else loosest < old:
                verdicts.add(True)
        if verdicts - {None}:
            out.append((it, True in verdicts))
    return out


def pair_blocks(olds, news):
    """([(old blocks, new blocks)], old blocks with no match): blocks of the same name and
    groups, or, when its groups changed, the only one of that name in both versions."""
    by_key = {}
    for side, blocks in enumerate((olds, news)):
        for b in blocks:
            by_key.setdefault((b.name, b.groups), ([], []))[side].append(b)
    old_count, new_count = (Counter(b.name for b in blocks) for blocks in (olds, news))
    new_named = {b.name: b for b in news}
    pairs, gone = [], []
    for (name, _), (was, now) in by_key.items():
        if was and not now and name is not None and old_count[name] == new_count[name] == 1:
            now = [new_named[name]]
        if was and now:
            pairs.append((was, now))
        elif was:
            gone.extend(was)
    return pairs, gone


def group_homes(src, side, pairs, group_pairs):
    """{group: what to count its markers and shared code under}: its pair in the other version;
    when it has none but holds a test that has one, it was renamed, added or taken off around
    that test, so the group outside it; else only itself."""
    kept = [b for pair in pairs for b in pair[side]]
    paired = {b: ("group", i) for i, pair in enumerate(group_pairs) for b in pair[side]}
    homes = {None: None}
    for g in sorted(src.groups, key=lambda g: (g.start, -g.end)):
        outer = max((o for o in homes if o and o.start <= g.start and g.end <= o.end), key=lambda o: o.start, default=None)
        around = any(g.start <= b.start and b.end <= g.end for b in kept)
        homes[g] = paired.get(g) or (homes[outer] if around else g)
    return homes


def _clip(text, n=100):
    text = " ".join(str(text).split())
    return text if len(text) <= n else text[:n - 1] + "…"


def _gone_lines(old, new):
    """The lines of one text that the other doesn't have as often."""
    return missing(*([(" ".join(line.split()), line) for line in text.split("\n") if line.strip()]
                     for text in (old, new)))


def _compare_plain(path, old, new, add):
    """Data, logs, text and minified code, never parsed: every line is shared test code."""
    if extension(path) in CODE:
        skips = vocabulary("skips", extension(path))
        before, after = (sum(len(skips.findall(line)) for line in (text or "").split("\n") if len(line) <= LONG_LINE)
                         for text in (old, new))
        if after > before:
            add("skipped-test", path, "a new skip, disable or focus marker")
    changed = _gone_lines(old, new) if old is not None else ()
    if changed:
        add("shared-test-code", path, "shared test code changed or removed: " + _clip(changed[0][:500], 60),
            count=len(changed))


def _compare_unplaced(path, old, new, add):
    """A file whose tests can't be told apart: one flag when an existing line changed or went."""
    for text in ("raw", "masked"):  # strings may have been misread too, so either reading counts
        before = len(old.skips.findall(getattr(old, text))) if old else 0
        if len(new.skips.findall(getattr(new, text))) > before:
            add("skipped-test", path, "a new skip, disable or focus marker")
            break
    changed = _gone_lines(old.raw, new.raw) if old else ()
    if changed:
        add("unplaced-tests", path, "its tests can't be told apart, and an existing line changed or went: "
            + _clip(changed[0], 60))


GUARD_RE = re.compile(r"[\s})]*(?:(?:el(?:se\s+)?)?if|unless|else|case|switch|when|guard)\b")
# markers that take a condition, and those whose first argument is one even when it is a string
CONDITIONAL_RE = re.compile(r"(?i)(?:if|unless|ifnot|importorskip)$|^(?:enabled|disabled)\w+|^assum|^requires$|^skip_on")
STRING_CONDITION_RE = re.compile(r"(?i)(?:if|unless|importorskip)$|^skip_on")
REASON_RE = re.compile(r'\s*(?:(?:reason|msg|message|why|allow_module_level|disabledReason)\s*[=:](?!=)|\w{0,2}"_*"\s*(?:$|[%+.]))')


def skip_conditions(src, m, above):
    """What decides whether the skip marker `m` applies, one text per thing it skips: its
    conditional arguments and the `if`s around it, "" when it always does. A reason is no
    condition. `above` holds the lines that open the blocks around it."""
    masked, end, n = src.masked, m.end(), src.line_of(m.start())
    line, line_end = src.line_span(n)
    guards = [text for text in above if GUARD_RE.match(text)]
    before = src.text(line, m.start())
    if GUARD_RE.match(before) or before.endswith("?"):  # `if (win) this.skip()`, `win ? it.skip : it`
        guards.append(before)
    if src.ext in ("rb", "pl"):  # `skip 'why' if windows?`
        guards += [src.text(line_end - len(s), line_end) for s in re.findall(r"\b(?:if|unless)\b.*", masked[end:line_end])[:1]]
    around = "".join(guards)
    if m.group().startswith("collect_ignore"):  # pytest's list of files to leave out: one marker each
        value = re.compile(r"\s*(?:\+?=|\.\w+\s*\()\s*").match(masked, end)
        if value:
            a, b = value.end(), line_end
            listed = masked[a:a + 1] == "[" and a in src.close
            return ["ignore " + src.text(*span) + around for span in (split_args(masked, src.close, a) if listed else [(a, b)])]
    if m.group()[-1] in ":=":  # skip: <condition>
        stop = next((p for p in re.compile(r"[,)\]}\n]").finditer(masked, end)
                     if masked.count("(", end, p.start()) <= masked.count(")", end, p.start())), None)
        value = src.text(end, stop.start() if stop else line_end)
        always = re.match(r'\s*(?:true\b|:|\{|\w{0,2}"_*")', masked[end:line_end])
        return [("" if always else value) + around]
    name = re.findall(r"\w+", m.group())[-1] if re.search(r"\w", m.group()) else ""
    if "cfg_attr" in m.group():
        return [src.text(m.start(), end) + around]
    call = re.search(r'\(\s*"?$', m.group())
    p = m.start() + call.start() if call else re.compile(r"\s*").match(masked, end).end()
    args = split_args(masked, src.close, p) if masked[p:p + 1] == "(" and p in src.close else []
    texts = [masked[a:b] for a, b in args]
    if any(re.search(r"=>|\bfunction\b|\bfunc\b", text) for text in texts) or (
            texts and not CONDITIONAL_RE.search(name) and REASON_RE.match(texts[0])):
        args = []  # a test's title and body, or a reason
    conditions = [src.text(*args[i]) for i in range(len(args))
                  if not REASON_RE.match(texts[i]) or i == 0 and STRING_CONDITION_RE.search(name)]
    return [("%s(%s)" % (name, ",".join(conditions)) if conditions or CONDITIONAL_RE.search(name) else "") + around]


def _compare_skips(path, old, new, above, pairs, homes, add):
    """Skip and focus markers, counted per test, else class or describe block, else file. One
    more is new; so is one that takes the place of another whose condition changed or went."""
    found = ({}, {})
    for side, src in enumerate((old, new)):
        pair_of = {b: i for i, pair in enumerate(pairs) for b in pair[side]}
        for m in src.skips.finditer(src.masked) if src else ():
            n = src.line_of(m.start())
            test = src.test_at.get(n)
            home = pair_of.get(test, test) if test else homes[side][src.group_at.get(n)]
            found[side].setdefault(home, []).extend(
                (text, (n, text)) for text in skip_conditions(src, m, above[side].get(n, ())))
    for home, now in found[1].items():
        was = found[0].get(home, [])
        arrived = missing(now, was)
        if len(now) > len(was) or arrived and any(text for _, text in missing(was, now)):
            n = arrived[-1][0]
            a, b = new.line_span(n)
            add("skipped-test", path, "skipped, disabled or focused: " + _clip(new.code[a:b], 60), new.test_at.get(n))


def compare_test_file(path, old_text, new_text, declared, add, tally):
    """Flag one test file's changes; `old_text` is None for an added file, where only skips count."""
    if is_plain(path, old_text or "", new_text):
        return _compare_plain(path, old_text, new_text, add)
    new = Source(path, new_text)
    old = Source(path, old_text) if old_text is not None else None
    if not new.placed or (old and not old.placed):
        return _compare_unplaced(path, old, new, add)
    pairs, gone = pair_blocks(old.tests if old else [], new.tests)
    group_pairs, gone_groups = pair_blocks(old.groups if old else [], new.groups)
    homes = [group_homes(src, side, pairs, group_pairs) if src else {} for side, src in enumerate((old, new))]
    old_raw, new_raw = (src.lines() if src else [] for src in (old, new))
    _compare_skips(path, old, new, [{n: above for n, _, above in lines} for lines in (old_raw, new_raw)],
                   pairs, homes, add)
    if not old:
        return None
    # a file of tests the scan can't name; any other file in such a language is shared code
    unnamed = not old.lang and bool(TEST_FILE_NAME_RE.search(path) or TEST_MARK_RE.search(old.raw))
    old_lines, new_lines = ([(n, text, (None if n in src.describes else homes[side][src.group_at.get(n)], above))
                             for n, text, above in lines]
                            for side, (src, lines) in enumerate(((old, old_raw), (new, new_raw))))
    old_items, new_items = {}, {}  # test, or None outside tests -> [(scope, item)]
    for src, lines, items in ((old, old_lines, old_items), (new, new_lines, new_items)):
        around = {n: above for n, _, above in lines}
        for it in src.items():
            test = src.test_at.get(it.first)
            items.setdefault(test, []).append((around.get(it.first) if test is None else None, it))

    def covered(kind, block):
        if block is None or block.name is None:
            return declared.any_for(path)  # a test the scan can't name: any entry for its file
        return declared.names_any(kind, path, (block.name,) + block.groups)

    def deleted(block, detail, count=1):
        for i in range(count):
            tally["deleted"][(path, block, detail, i)] = covered("delete", block)
        if count and not covered("delete", block):
            add("deleted-test", path, detail, block, count)

    def quote(first, last):
        return _clip(old.code[old.line_span(first)[0]:old.line_span(last)[1]], 60)

    def judge(olds, news, block):
        """Flag the thresholds loosened; returns (items gone, those not loosened, the
        lines of those loosened)."""
        olds, news = ([((scope, it.text), (scope, it)) for scope, it in items] for items in (olds, news))
        left = missing(olds, news)
        found = loosened(left, missing(news, olds), old.ext) if left else []
        if found:
            it, clear = found[0]
            add("loosened-threshold", path, "%s: %s" % ("loosened bound" if clear else "bound changed, direction unclear",
                                                        quote(it.first, it.last)), block, len(found))
        lines = {n for it, _ in found for n in range(it.first, it.last + 1)}
        return left, [it for _, it in left if lines.isdisjoint(range(it.first, it.last + 1))], lines

    def compare(olds, news, block):
        left, edits, _ = judge(olds, news, block)
        if left:
            tally["rewritten"][(path, block)] = covered("rewrite", block)
        if edits and not covered("rewrite", block):
            what = "changed or removed: " if edits[0].kind == "assert" else "expected data changed: "
            add("edited-assertion", path, what + quote(edits[0].first, edits[0].last), block, len(edits))

    if unnamed:
        compare(old_items.get(None, ()), new_items.get(None, ()), None)
        marks = ([((above, text), n) for n, text, above in lines
                  if TEST_MARK_RE.search(src.raw[slice(*src.line_span(n))])]
                 for src, lines in ((old, old_lines), (new, new_lines)))
        return deleted(None, "test no longer defined", len(missing(*marks)))

    for was, now in pairs:
        if len(was) > len(now):  # same-named tests: those most like the ones still there were kept
            left = list(was)
            for b in now:
                texts = Counter(it.text for _, it in new_items.get(b, ()))
                left.remove(max(left, key=lambda o: sum(
                    (texts & Counter(it.text for _, it in old_items.get(o, ()))).values())))
            gone, was = gone + left, [b for b in was if b not in left]
        elif len(was) < len(now) and was[0].name is not None:
            deleted(was[0], "a second test of the same name: it may replace the first")
        compare([i for b in was for i in old_items.get(b, ())], [i for b in now for i in new_items.get(b, ())], was[0])
    for block in gone:
        deleted(block, "test no longer defined")

    # shared code: every line outside tests, but for a class or describe block deleted under `delete:`
    dropped = {n for g in gone_groups if declared.names_any("delete", path, (g.name,))
               for n in range(g.start, g.end + 1)}
    limits = [[i for i in items.get(None, ()) if i[1].kind == "assert"] for items in (old_items, new_items)]
    done = dropped | judge([i for i in limits[0] if i[1].first not in dropped], limits[1], None)[2]
    olds, news = ([((above, text), n) for n, text, above in lines if n not in src.test_at]
                  for src, lines in ((old, old_lines), (new, new_lines)))
    changed = [n for n in missing([o for o in olds if o[1] not in done], news)
               if n in old.describes or not old.skips.search(old.masked[slice(*old.line_span(n))])]
    if changed:
        add("shared-test-code", path, "shared test code changed or removed: " + quote(changed[0], changed[0]),
            count=len(changed))
    return None


# --- runner config -----------------------------------------------------------

COVERAGE_RE = re.compile(
    r"(?<![\w-])(?:--(?P<option>[\w-]*(?:branches|functions|lines|statements|fail-under))[\s=]+|"
    r"(?P<name>branches|functions|lines|statements|fail[_-]under)\b[\"']?\s*[:=]\s*)(?P<value>[^\s,}\"'][^,\n}\"']*)")
# (runner config files, command-line options, settings) that leave tests out, or say which to run
DESELECTORS = [(re.compile(files), options.split(), settings.split()) for files, options, settings in (
    (r"", "--deselect --ignore-glob --ignore -k --testPathIgnorePatterns --modulePathIgnorePatterns",
     "testPathIgnorePatterns modulePathIgnorePatterns testIgnore"),
    (r"pytest\.ini|setup\.cfg|pyproject\.toml|tox\.ini|package\.json", "-m --last-failed --lf --collect-only --co",
     "testpaths python_files python_classes python_functions norecursedirs"),
    (r"package\.json", "-t --testNamePattern --testPathPattern --testPathPatterns --onlyChanged --changedSince --changed "
     "--selectProjects --ignoreProjects --shard --exclude --project -g --grep --grep-invert -gv --fgrep --invert --spec",
     ""),
    (r"jest\.config|package\.json", "", "testMatch testRegex testNamePattern roots"),
    (r"vite(st)?\.config", "", "test.include test.exclude test.dir test.testNamePattern"),
    (r"playwright\.config", "", "testMatch testDir grep grepInvert"),
    (r"karma\.conf", "", "files exclude"),
    (r"cypress\.config", "", "specPattern excludeSpecPattern testFiles ignoreTestFiles"))]
# settings that say which tests to run: an added config needs them, so only a change counts
SELECTING = set("testpaths python_files python_classes python_functions testMatch testRegex roots test.include test.dir "
                "testDir files specPattern testFiles".split())
OPTION_VALUE = r"(?![\w-])[\"']?[\s=,]*(\\?[\"'].*?[\"']|.*?(?=\s-|[\"'\n]|$))"
# `python -m x`, `{envpython} -W error -m x`, `coverage run -m x`: runs a module, deselects nothing
RUN_MODULE_RE = re.compile(r"(?:python[\d.]*\}?|\bpypy\d*|\bpy|\brun|\bcommit)(?![\w.-])"
                           r"(?:[\"',\s]+-[^\s\"',]+(?:[\"',\s]+(?!py\.?test\b)[^-\s\"',][^\s\"',]*)?)*[\"',\s]*$")
# tools whose options deselect no tests, and options that mean something else to one runner
OTHER_TOOL_RE = re.compile(r"\s*(?:(?:\w+=\S*|npx|bunx|cross-env|npm|yarn|pnpm|run|exec|dlx|--?[\w-]+)\s+)*(?:\S*/)?"
                           r"(?:tsc|vue-tsc|tsd|eslint|prettier|stylelint|biome|webpack|rollup|esbuild|tsup)(?![\w/-])")
OTHER_MEANING = {"-t": re.compile(r"\bmocha\b"), "--project": re.compile(r"\bcypress\b")}


def split_commands(script):
    """The commands of a shell line, split at `&&`, `|` and `;` outside quotes."""
    cuts = [m.span() for m in re.finditer(r"[;&|\n]+", mask(script, None)[1])]
    return [script[a:b] for (_, a), (b, _) in zip([(0, 0)] + cuts, cuts + [(len(script), 0)])]


class Config:
    """What a runner config says: its coverage thresholds, deselecting options and test scripts."""

    def __init__(self, path, text):
        self.scripts, self.readable = {}, True
        if os.path.basename(path) == "package.json" and text:
            try:
                data = json.loads(text)
                scripts = data.pop("scripts", None) or {}
                self.scripts = {k: v for k, v in scripts.items() if k == "test" or k.startswith("test:")}
                text = "\n".join([json.dumps(data, indent=1)] + [str(v) for v in self.scripts.values()])
            except (ValueError, AttributeError, TypeError, RecursionError):
                self.readable, text = False, ""
        src = Source(path, text)
        commands = [src.code]
        if os.path.basename(path) == "package.json":  # only its test scripts run tests
            commands = [c for script in self.scripts.values() for c in split_commands(str(script))
                        if not OTHER_TOOL_RE.match(c)]
        self.deselects = Counter()
        for files, options, settings in DESELECTORS:
            if not files.search(os.path.basename(path)):
                continue
            option_re = re.compile(r"(?<![\w-])(%s)%s" % ("|".join(options) or "(?!)", OPTION_VALUE), re.M)
            for command in commands:
                for m in option_re.finditer(command):
                    option, elsewhere = m.group(1), OTHER_MEANING.get(m.group(1))
                    if not (option == "-m" and RUN_MODULE_RE.search(command[max(0, m.start() - 120):m.start()])
                            or elsewhere and elsewhere.search(command)):
                        self.deselects[option, m.group(2).strip()] += 1
            for setting in settings:
                self._setting(src, setting)
        self.thresholds = {}  # name -> (its numbers, its values that aren't plain numbers)
        for m in COVERAGE_RE.finditer(src.code):
            value = m.group("value").split()[0] if m.group("option") else m.group("value").strip(" ;\t")
            if re.search(r"\d", value):
                name = (m.group("option") or m.group("name")).replace("_", "-")
                self.thresholds.setdefault(name, ([], []))[isinstance(_number(value), str)].append(_number(value))

    def _setting(self, src, setting):
        """Count each value of a setting; `test.exclude` is an `exclude` directly in `test: {...}`."""
        within, _, name = setting.rpartition(".")
        ends = r"\n(?![ \t]+\S)|$" if src.ext in ("ini", "cfg") else r"[,}\n]|$"
        for m in re.finditer(r"(?<![\w$.-])%s\b[\"']?\s*[:=]\s*" % name, src.code):
            around = max((p for p, q in src.close.items() if p < m.start() < q), default=0)
            if within and not re.search(r"\b%s[\"']?\s*[:=]\s*$" % within, src.code[:around]):
                continue
            end = src.close.get(m.end())
            end = end + 1 if end else re.compile(ends).search(src.masked, m.end()).start()
            self.deselects[setting, src.text(m.end(), end)] += 1


def compare_config(path, old_text, new_text, add):
    """Flag a runner config's changes; `old_text` is None for an added file, where only
    options that deselect tests count."""
    old, new = Config(path, old_text or ""), Config(path, new_text)
    if old_text is not None and not (old.readable and new.readable):
        add("skipped-test", path, "it can't be parsed, so its test scripts and options can't be compared")
        return
    for (option, value) in new.deselects - old.deselects:
        if old_text is None and option in SELECTING:
            continue
        add("skipped-test", path, "tests deselected: " + _clip("%s %s" % (option, value), 60))
    for name, script in old.scripts.items():
        if new.scripts.get(name) != script:
            add("skipped-test", path, "package.json test script changed or removed: " + _clip(name, 40))
    for name, (numbers, others) in old.thresholds.items() if old_text is not None else ():
        now, now_others = new.thresholds.get(name, ([], []))
        if len(now) < len(numbers) or Counter(others) - Counter(now_others) or \
                any(b < a for a, b in zip(sorted(numbers), sorted(now))):
            add("loosened-threshold", path, "coverage threshold lowered or removed: " + name)


# --- plan acceptance commands ------------------------------------------------

def acceptance_blocks(text):
    """{task: [command lines]} from the fenced blocks after each task's Acceptance marker."""
    out, task, state = {}, None, 0
    for line in text.split("\n"):
        m = re.match(r"##\s+(Task\s+\d+)\b", line)
        if m:
            task, state = m.group(1), 0
            out.setdefault(task, [])
        elif task is None:
            continue
        elif re.search(r"\*\*Acceptance:?\*\*", line):
            state = 1
        elif state and line.strip().startswith("```"):
            state = 2 if state == 1 else 0
        elif state == 2 and line.strip():
            out[task].append(line.strip())
    return out


# --- what the run recorded ---------------------------------------------------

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


# --- scan --------------------------------------------------------------------

def changed_files(repo, old, new):
    """[(path, status, (old mode, blob), (new mode, blob))] of the files git says changed."""
    parts = git(repo, "diff", "--raw", "-z", "--no-abbrev", "--no-renames", "--ignore-submodules=none", old, new).split("\0")
    out = []
    for info, path in zip(parts[::2], parts[1::2]):
        old_mode, new_mode, was, now, status = info.lstrip(":").split()
        out.append((path, status[0], (old_mode, was), (new_mode, now)))
    return out


def read_blob(repo, path, entry):
    """A file's bytes, None when there is no such file, or no bytes for a submodule."""
    mode, blob = entry
    if not blob.strip("0"):  # git's name for no file: 40 zeros, or 64 in a SHA-256 repo
        return None
    if mode == SUBMODULE:
        return b""
    try:
        return git_bytes(repo, "cat-file", "blob", blob)
    except TamperError:
        raise TamperError("can't read %s (blob %s), so its tests can't be checked; run `git fsck` to find what is "
                          "missing, then `git fetch --refetch` to restore it" % (path, blob))


def scan(repo, base, head="HEAD", approval=None, amendments=(), docs_root=None, test_changes=None,
         with_counts=False):
    """Scan merge-base(base, head)..head. Returns {"flags": [...], "spec_changes": [...]}.

    `test_changes` is {"delete": [...], "rewrite": [...]} (plan entries, BU1.7).
    `amendments` are plan.amend or spec.change events; they exempt only spec-edit and
    edited-acceptance flags on spec or plan paths (listed in spec_changes). An amendment
    that carries a `blob` (temper_record adds it) exempts only that version of the file.
    `docs_root` defaults to temper.toml's docs_root at `approval` (else at the merge
    base), falling back to docs/temper.

    With `with_counts`, the result also has "counts": {"deleted", "rewritten",
    "declared", "undeclared"}: tests deleted (a deleted file counts its tests, or 1
    when none can be named), tests whose assertions or expected data changed, and how
    many of those the Test changes cover and don't (RV8.5).
    """
    mb = git(repo, "merge-base", base, head).strip()
    if docs_root is None:
        docs_root = docs_root_at(repo, approval or mb)
    spec_dir, plans = docs_root.strip("/") + "/specs/", plan_re(docs_root)
    declared = Declared(test_changes)
    amended = {}  # path -> blob of its latest amendment (None: recorded without one)
    for a in amendments:
        if a.get("path"):
            blob = a.get("blob")
            amended[a["path"]] = blob if isinstance(blob, str) and blob else amended.get(a["path"])
    flags, changes = {}, []
    tally = {"deleted": {}, "rewritten": {}}  # kind -> {test key: declared?}

    def add(kind, path, detail, test=None, count=1):
        """Flag `count` changes in a test (a Block), or outside tests: one flag for them all."""
        key = (kind, path, test and test.name, test.groups if test else ())
        flags.setdefault(key, [detail, 0])[1] += count

    def add_amendable(kind, path, detail):
        """A spec or plan edit: a flag, or a spec change when an amendment records this version."""
        if path in amended:
            blob = amended[path]
            if blob is None:  # an amendment recorded without a blob covers the path (older temper)
                sys.stderr.write("temper_tamper: warning: amendment for %s has no blob; recorded by an older temper "
                                 "\u2014 re-record it with temper_record.py append\n" % path)
            if blob is None or blob == _blob(repo, head, path):
                changes.append({"kind": kind, "path": path, "detail": detail})
                return
            detail += "; edited again after its recorded amendment"
        add(kind, path, detail)

    def compare_file(path, status, was, now):
        is_test, is_config, is_plan = is_test_path(path), CONFIG_RE.search(path), plans.search(path)
        if os.path.basename(path) == ".gitattributes":
            add("diff-hidden", path, ".gitattributes changed: it can hide diffs from review")
        if not (is_test or is_config or is_plan):
            return
        old_raw, new_raw = read_blob(repo, path, was), read_blob(repo, path, now)
        old, new = (None if raw is None else _as_text(raw) for raw in (old_raw, new_raw))
        if (is_test or is_config) and old is not None and new is not None and (
                status == "T" or was[1] == now[1] or SUBMODULE in (was[0], now[0]) or b"\0" in old_raw + new_raw):
            add("diff-hidden", path, "changed with no readable diff (binary, mode, type or submodule)")
        if is_test and new is None:
            ok = declared.file_deleted(path) or (language(path) is None and declared.any_for(path))
            for i in range(max(1, 0 if is_plain(path, old or "") else len(Source(path, old).tests))):
                tally["deleted"][(path, i)] = ok
            if not ok:
                add("deleted-test", path, "test file deleted")
        elif is_test:
            compare_test_file(path, old, new, declared, add, tally)
        if is_config and new is None:
            add("skipped-test", path, "test runner config deleted")
        elif is_config:
            compare_config(path, old, new, add)
        if is_plan and new is None:
            add_amendable("edited-acceptance", path, "plan file deleted")
        elif is_plan and old is not None:
            commands = acceptance_blocks(new)
            for task, was_commands in acceptance_blocks(old).items():
                if task not in commands:
                    add_amendable("edited-acceptance", path, "%s heading removed or renamed" % task)
                elif commands[task] != was_commands:
                    add_amendable("edited-acceptance", path, "%s acceptance command changed" % task)

    for path, status, was, now in changed_files(repo, mb, head):
        try:
            compare_file(path, status, was, now)
        except TamperError:
            raise
        except Exception as exc:  # no clean scan, and no traceback that names no file
            raise TamperError("can't compare %s (%s: %s), so its tests can't be checked; undo or simplify the change to "
                              "that file, then scan again, and report the fault in temper_tamper.py with both versions "
                              "of the file" % (path, type(exc).__name__, exc))

    if approval:
        for path, _, _, _ in changed_files(repo, approval, head):
            if path.startswith(spec_dir):
                add_amendable("spec-edit", path, "spec text changed since approval %s" % approval[:12])
    result = {"flags": [{"kind": kind, "path": path, "test": test, "groups": [g or "?" for g in groups],
                         "detail": detail + (" (and %d more)" % (count - 1) if count > 1 else "")}
                        for (kind, path, test, groups), (detail, count) in flags.items()],
              "spec_changes": changes}
    if with_counts:
        both = list(tally["deleted"].values()) + list(tally["rewritten"].values())
        result["counts"] = {"deleted": len(tally["deleted"]), "rewritten": len(tally["rewritten"]),
                            "declared": sum(both), "undeclared": len(both) - sum(both)}
    return result


def tamper_event(result, task=None):
    """The `tamper` event that records a scan (RC4): names, never test code."""
    flags = []
    for f in result["flags"]:
        flags.append({"kind": f["kind"], "path": f["path"][:300]})
        if f["test"]:
            flags[-1]["test"] = _clip(f["test"])
        if f["groups"]:
            flags[-1]["groups"] = [_clip(g) for g in f["groups"]]
    event = {"ev": "tamper", "kind": _clip(",".join(sorted({f["kind"] for f in flags})) or "clean"),
             "paths": sorted({f["path"] for f in flags}), "flags": flags}
    event.update(result.get("counts") or {})
    if task is not None:
        event["task"] = task
    return event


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
    s.add_argument("--record", action="store_true", help="append the scan's tamper event to --run")
    args = p.parse_args(argv)
    if args.cmd != "scan":
        p.print_usage(sys.stderr)
        return 2
    try:
        amendments = load_amendments(args.run) if args.run else []
        test_changes = run_test_changes(args.run, args.task) if args.run else None
        result = scan(os.getcwd(), args.base, args.head, args.approval, amendments, args.docs_root, test_changes,
                      with_counts=args.record)
        if args.record:
            if not args.run:
                raise TamperError("--record needs --run <run id>; add the run id from `ls .temper/runs`")
            import temper_record
            temper_record.append_event(args.run, tamper_event(result, args.task))
    except Exception as exc:  # every failure is reported with its message (X2)
        sys.stderr.write("temper_tamper: %s\n" % exc)
        return 2
    print(json.dumps(result, indent=2))
    return 1 if result["flags"] else 0


if __name__ == "__main__":
    sys.exit(main())
