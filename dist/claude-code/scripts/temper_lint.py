#!/usr/bin/env python3
"""Deterministic spec lint and ownership lookup (docs-model DM2-DM5, DM9).

    temper_lint.py <specs dir> [--repo <root>]
    temper_lint.py owner <path> [--specs <dir>]

Python 3 standard library only.
"""

import argparse
import fnmatch
import functools
import os
import re
import subprocess
import sys

LINK_RE = re.compile(r"\[([^\]]*)\]\(([^)\s]+)\)")
BOLD_RE = re.compile(r"\*\*([^*]+)\*\*")
NO_OWNS_FILES = ("index.md", "GLOSSARY.md")
SKIP_DIRS = {".git", "__pycache__", "node_modules", "build", "dist", "docs"}
MIN_RULE_WORDS = 6
MAX_SPEC_LINES = 500


class Spec:
    def __init__(self, path, text):
        self.path = path
        self.real = os.path.realpath(path)
        self.name = os.path.basename(path)
        self.text = text
        self.lines = text.splitlines()
        self.header = self._header()
        self.has_owns = "**Owns:**" in self.header
        self.legacy = bool(re.search(
            r"(?:^|[.;|]|\*\*)\s*(?:\*\*Legacy:\*\*|legacy:)\s*true\b",
            self.header, re.I | re.M))
        self.globs = self._paths()
        self.links = self._links()

    def _header(self):
        out = []
        start = 0
        if self.lines and self.lines[0].strip() == "---":
            # a front matter block (forge-style `system:` keys) precedes the header
            end = next((k for k in range(1, len(self.lines)) if self.lines[k].strip() == "---"), None)
            if end is not None:
                start = end + 1
                while start < len(self.lines) and not self.lines[start].strip():
                    start += 1
        for i, line in enumerate(self.lines):
            if i < start:
                continue
            if i == start and line.startswith("# "):
                continue
            if line.startswith("## "):
                break
            out.append(line)
        return "\n".join(out)

    def _paths(self):
        m = re.search(r"\*\*Paths:\*\*(.*?)(?=\*\*[A-Za-z]+:\*\*|\n\s*\n|\Z)",
                      self.header, re.S)
        return re.findall(r"`([^`]+)`", m.group(1)) if m else []

    def _links(self):
        """Real paths of the .md files named in the Links header."""
        m = re.search(r"\*\*Links:\*\*(.*?)(?=\n\s*\n|\Z)", self.header, re.S)
        if not m:
            return []
        return [resolve_link(self.path, t) for _, t in LINK_RE.findall(m.group(1))
                if t.split("#")[0].endswith(".md") and not is_external(t)]


def is_external(target):
    return bool(re.match(r"^[a-z][a-z0-9+.-]*:", target)) or target.startswith("#")


def resolve_link(from_file, target):
    f = target.split("#")[0]
    return os.path.realpath(os.path.join(os.path.dirname(from_file), f))


def load_specs(specs_dir):
    specs = []
    for name in sorted(os.listdir(specs_dir)):
        if name.endswith(".md"):
            p = os.path.join(specs_dir, name)
            with open(p, encoding="utf-8") as fh:
                specs.append(Spec(p, fh.read()))
    return specs


# ---------- globs ----------

def _norm_glob(glob):
    g = glob.lstrip("/")
    return g + "**" if g.endswith("/") else g


def glob_to_regex(glob):
    g = _norm_glob(glob)
    out, i = "", 0
    while i < len(g):
        if g.startswith("**/", i):
            out += "(?:.*/)?"
            i += 3
        elif g.startswith("**", i):
            out += ".*"
            i += 2
        elif g[i] == "*":
            out += "[^/]*"
            i += 1
        elif g[i] == "?":
            out += "[^/]"
            i += 1
        else:
            out += re.escape(g[i])
            i += 1
    return re.compile("^" + out + "$")


def split_globs(spec):
    """(includes, excludes) as normalised glob strings. A '!dir' exclusion also
    excludes everything under dir (gitignore-like)."""
    inc, exc = [], []
    for g in spec.globs:
        if g.startswith("!"):
            e = _norm_glob(g[1:])
            exc.append(e)
            if not e.endswith("**"):
                exc.append(e + "/**")
        else:
            inc.append(_norm_glob(g))
    return inc, exc


def owns(spec, path):
    inc, exc = split_globs(spec)
    return (any(glob_to_regex(g).match(path) for g in inc)
            and not any(glob_to_regex(g).match(path) for g in exc))


def _wild(seg):
    return any(c in seg for c in "*?[")


def _seg_may_match(x, y):
    """Can some one-segment string match both segment patterns x and y?"""
    if not _wild(x) and not _wild(y):
        return x == y
    if not _wild(x):
        return fnmatch.fnmatchcase(x, y)
    if not _wild(y):
        return fnmatch.fnmatchcase(y, x)
    px, py = re.split(r"[*?\[]", x)[0], re.split(r"[*?\[]", y)[0]
    sx, sy = re.split(r"[*?\]]", x)[-1], re.split(r"[*?\]]", y)[-1]
    return ((px.startswith(py) or py.startswith(px))
            and (sx.endswith(sy) or sy.endswith(sx)))


def globs_intersect(a, b):
    """True if some path may match both globs ('**' = zero or more segments).
    Pattern-vs-pattern segments are assumed to intersect unless their literal
    prefixes or suffixes conflict, so this may over-report, never under-report."""
    A, B = a.split("/"), b.split("/")

    @functools.lru_cache(None)
    def inter(i, j):
        if i == len(A) and j == len(B):
            return True
        if i < len(A) and A[i] == "**":
            if inter(i + 1, j) or (j < len(B) and inter(i, j + 1)):
                return True
        if j < len(B) and B[j] == "**":
            if inter(i, j + 1) or (i < len(A) and inter(i + 1, j)):
                return True
        if i == len(A) or j == len(B) or A[i] == "**" or B[j] == "**":
            return False
        return _seg_may_match(A[i], B[j]) and inter(i + 1, j + 1)

    return inter(0, 0)


def glob_covers(e, x):
    """True if every path matching glob x also matches glob e (conservative)."""
    E, X = e.split("/"), x.split("/")

    @functools.lru_cache(None)
    def cov(i, j):
        if i == len(E):
            return j == len(X)
        if E[i] == "**":
            if cov(i + 1, j):
                return True
            return j < len(X) and cov(i, j + 1)
        if j == len(X) or X[j] == "**":
            return False
        ok = (E[i] == X[j] or E[i] == "*"
              or (not _wild(X[j]) and fnmatch.fnmatchcase(X[j], E[i])))
        return ok and cov(i + 1, j + 1)

    return cov(0, 0)


def overlaps(owned):
    """Yield (specA, globA, specB, globB) for every pair of include globs that
    may match a common path and are not excused by an owner's exclusions."""
    parts = [(s,) + split_globs(s) for s in owned]
    for x in range(len(parts)):
        for y in range(x + 1, len(parts)):
            s1, inc1, exc1 = parts[x]
            s2, inc2, exc2 = parts[y]
            for g1 in inc1:
                for g2 in inc2:
                    if not globs_intersect(g1, g2):
                        continue
                    if any(glob_covers(e, g1) or glob_covers(e, g2)
                           for e in exc1 + exc2):
                        continue
                    yield s1, g1, s2, g2


# ---------- rule sentences ----------

def _strip_md(s):
    s = LINK_RE.sub(r"\1", s)
    return re.sub(r"[*_`]", "", s)


def normalise(sentence):
    s = _strip_md(sentence).lower()
    s = re.sub(r"[^a-z0-9\s]", " ", s)
    return " ".join(s.split())


def rule_sentences(spec):
    """Yield (line number, normalised sentence) for requirement lines."""
    in_fence = in_asbuilt = False
    started = False
    for n, line in enumerate(spec.lines, 1):
        st = line.strip()
        if st.startswith("```"):
            in_fence = not in_fence
            continue
        if "<!-- as-built -->" in st:
            in_asbuilt = True
        if "<!-- /as-built -->" in st:
            in_asbuilt = False
            continue
        if line.startswith("## "):
            started = True
        if in_fence or in_asbuilt or not started:
            continue
        if not st or st.startswith("#") or st.startswith("|") or st.startswith("<!--"):
            continue
        if st.startswith("**Links:**") or st.startswith("**Owns:**"):
            continue
        body = re.sub(r"^(?:[-*]|\d+[.)])\s+", "", st)
        body = re.sub(r"^\*\*[A-Z]+\d+\.[^*]*\*\*\s*", "", body)  # rule id title
        for sent in re.split(r"(?<=[.;!?])\s+", _strip_md(body)):
            norm = normalise(sent)
            if len(norm.split()) >= MIN_RULE_WORDS:
                yield n, norm


# ---------- index table ----------

def index_rows(index):
    """Map spec real path -> set of path globs from the index table."""
    rows = {}
    for line in index.lines:
        if not line.startswith("|"):
            continue
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        if len(cells) < 3:
            continue
        m = LINK_RE.search(cells[0])
        if m and m.group(2).split("#")[0].endswith(".md") and not is_external(m.group(2)):
            rows[resolve_link(index.path, m.group(2))] = set(re.findall(r"`([^`]+)`", cells[2]))
    return rows


# ---------- glossary ----------

def glossary_terms(gl):
    terms = set()
    for line in gl.lines:
        m = re.match(r"\s*[-*]\s+\*\*([^*]+?):?\*\*", line)
        if m:
            terms.add(_term_key(m.group(1)))
    return terms


def _term_key(t):
    t = re.sub(r"\(.*?\)", "", t).strip().rstrip(":.").lower()
    return " ".join(t.split())


def _term_known(key, defined):
    if key in defined:
        return True
    return any(key.rstrip("s") == d.rstrip("s") for d in defined)


DEF_RE = re.compile(
    r"(?:^\s*[-*]\s+\*\*([^*]+?):\*\*\s+(?:a|an)\s"          # - **Term:** a ...
    r"|\*\*([^*]+?)\*\*:\s+(?:\S+\s+){0,3}(?:is|are|means)\s)",  # **Term**: X is ...
    re.I)


def bold_terms(spec):
    """Definitional bold terms in the body: '**Term:** a ...' / '**Term**: X is ...'.
    Field labels ('**Files:** ...') are not definitions.
    Rule ids, plain emphasis and as-built blocks are excluded."""
    found = {}
    in_fence = in_asbuilt = started = False
    for n, line in enumerate(spec.lines, 1):
        st = line.strip()
        if st.startswith("```"):
            in_fence = not in_fence
        if "<!-- as-built -->" in st:
            in_asbuilt = True
        if "<!-- /as-built -->" in st:
            in_asbuilt = False
        if line.startswith("## "):
            started = True
        if in_fence or in_asbuilt or not started or st.startswith("#"):
            continue
        for m in DEF_RE.finditer(line):
            raw = (m.group(1) or m.group(2)).strip()
            key = _term_key(raw)
            if (key and len(key.split()) <= 3 and re.search(r"[a-z]", key)
                    and not re.match(r"^[A-Z]+\d+\b", raw)):
                found.setdefault(key, (n, raw))
    return found


# ---------- lint ----------

# Glossary check is deliberately narrow: only definitional bold terms
# ("**Term:** a/the ..." or "**Term**: ... is ...", <= 3 words) that appear in two or more specs and
# are absent from GLOSSARY.md. Capitalised-word detection is not implemented:
# too noisy to be reliable.

def lint(specs_dir, repo=None):
    errors, warnings = [], []
    specs = load_specs(specs_dir)
    by_name = {s.name: s for s in specs}
    rel = lambda s: os.path.relpath(s.path)

    # broken links (fences and inline code spans are skipped)
    for s in specs:
        in_fence = False
        for n, line in enumerate(s.lines, 1):
            if line.strip().startswith("```"):
                in_fence = not in_fence
            if in_fence:
                continue
            for _, target in LINK_RE.findall(re.sub(r"`[^`]*`", "", line)):
                if is_external(target):
                    continue
                f = target.split("#")[0]
                if not os.path.exists(resolve_link(s.path, target)):
                    errors.append(f"{rel(s)}:{n}: broken link to '{target}'; "
                                  f"fix the path or create {f}")

    # index membership (links resolved to files, not compared as text)
    index = by_name.get("index.md")
    spec_files = [s for s in specs if s.name not in NO_OWNS_FILES]
    if index is None:
        errors.append(f"{specs_dir}: no index.md; create it listing every spec")
    else:
        linked = {resolve_link(index.path, t) for _, t in LINK_RE.findall(index.text)
                  if not is_external(t)}
        for s in spec_files:
            if s.real not in linked:
                errors.append(f"{rel(s)}: not listed in index.md; add a row "
                              f"linking [{s.name[:-3]}]({s.name})")

    # owns header
    for s in spec_files:
        if not s.has_owns:
            errors.append(f"{rel(s)}: missing '**Owns:**' header; add "
                          f"'**Owns:** <rules>. **Paths:** `glob`, ...' under the title")

    # index table vs headers
    if index is not None:
        rows = index_rows(index)
        for s in spec_files:
            if s.real in rows and s.has_owns and rows[s.real] != set(s.globs):
                a = sorted(rows[s.real] ^ set(s.globs))
                errors.append(f"{rel(s)}: Paths header disagrees with index.md table "
                              f"(differs on {', '.join(a)}); the header is authoritative, "
                              f"so update the index row")

    # path ownership overlap: glob intersection, minus the owners' exclusions
    owned = [s for s in spec_files if s.globs]
    for s1, g1, s2, g2 in overlaps(owned):
        legacy = s1.legacy and s2.legacy
        msg = (f"{s1.name} (`{g1}`) and {s2.name} (`{g2}`) may own the same path; "
               f"add a '!glob' exclusion so exactly one spec owns it "
               f"(reported when unsure)")
        if legacy:
            warnings.append(msg + " [legacy]")
        else:
            errors.append(msg)

    # unowned code paths
    if repo:
        specs_rel = os.path.relpath(os.path.realpath(specs_dir), os.path.realpath(repo))
        for p in repo_files(repo, specs_rel):
            if not any(owns(s, p) for s in owned):
                warnings.append(f"{p}: no spec owns this path; add a glob to a spec's "
                                f"**Paths:** header (and its index row)")

    # rule duplication
    seen = {}
    for s in specs:
        if s.name == "GLOSSARY.md":
            continue
        for n, norm in rule_sentences(s):
            seen.setdefault(norm, []).append((s, n))
    for norm, hits in sorted(seen.items(), key=lambda kv: (kv[1][0][0].name, kv[1][0][1])):
        names = []
        for s, n in hits:
            if s.name not in [x for x, _ in names]:
                names.append((s.name, n))
        if len(names) > 1:
            where = "; ".join(f"{os.path.join(os.path.dirname(rel(hits[0][0])), nm)}:{ln}"
                              for nm, ln in names)
            errors.append(f"rule stated in more than one spec ({where}): "
                          f"'{norm[:70]}'; keep it in one spec and link from the others")

    # size
    for s in specs:
        if len(s.lines) > MAX_SPEC_LINES:
            warnings.append(f"{rel(s)}: {len(s.lines)} lines (over {MAX_SPEC_LINES}); "
                            f"consider splitting along ownership lines")

    # glossary
    gl = by_name.get("GLOSSARY.md")
    if gl is None:
        warnings.append(f"{specs_dir}: no GLOSSARY.md; add one defining domain terms")
    else:
        defined = glossary_terms(gl)
        texts = {s.name: " ".join(normalise(l) for l in s.lines) for s in spec_files}
        for s in spec_files:
            for key, (n, raw) in sorted(bold_terms(s).items(), key=lambda kv: kv[1][0]):
                users = sum(1 for t in texts.values()
                            if re.search(r"\b" + re.escape(key) + r"\b", t))
                if users >= 2 and not _term_known(key, defined):
                    warnings.append(f"{rel(s)}:{n}: term '{raw}' is defined here but "
                                    f"not in GLOSSARY.md; define it there")
    return errors, warnings


def repo_files(repo, specs_rel=None):
    """Repo files to check for ownership: tracked and untracked-not-ignored when
    in a git repo, else a walk. Skips the top-level docs/ dir, the specs
    themselves, hidden paths and bytecode."""
    files = None
    try:
        r = subprocess.run(["git", "ls-files", "--cached", "--others", "--exclude-standard"],
                           cwd=repo, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                           text=True, check=True)
        files = sorted(set(r.stdout.split("\n")) - {""})
        top = subprocess.run(["git", "rev-parse", "--show-toplevel"], cwd=repo,
                             stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                             text=True, check=True).stdout.strip()
        if os.path.realpath(top) != os.path.realpath(repo):
            files = None  # repo arg is a subdirectory; walk it instead
    except (subprocess.CalledProcessError, OSError):
        files = None
    if files is None:
        files = []
        for root, dirs, fs in os.walk(repo):
            if os.path.realpath(root) == os.path.realpath(repo):
                dirs[:] = [d for d in dirs if d not in SKIP_DIRS]
            dirs[:] = sorted(d for d in dirs if not d.startswith("."))
            for f in sorted(fs):
                files.append(os.path.relpath(os.path.join(root, f), repo).replace(os.sep, "/"))
    out = []
    for p in files:
        segs = p.split("/")
        if any(x.startswith(".") for x in segs) or p.endswith(".pyc") or "__pycache__" in segs:
            continue
        if segs[0] == "docs":
            continue
        if specs_rel and (p == specs_rel or p.startswith(specs_rel.rstrip("/") + "/")):
            continue
        if os.path.exists(os.path.join(repo, p)):
            out.append(p)
    return out


# ---------- owner ----------

def repo_root(specs_dir):
    try:
        return subprocess.run(["git", "rev-parse", "--show-toplevel"], cwd=specs_dir,
                              stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                              text=True, check=True).stdout.strip()
    except (subprocess.CalledProcessError, OSError):
        pass
    d = os.path.realpath(specs_dir)
    while True:
        if os.path.exists(os.path.join(d, ".git")):
            return d
        if os.path.dirname(d) == d:
            return os.getcwd()
        d = os.path.dirname(d)


def to_repo_path(specs_dir, path):
    """Repo-relative, '/'-separated. Absolute and '..' paths are resolved
    against the cwd and relativised to the repo root; others are taken as
    already repo-relative."""
    if os.path.isabs(path) or ".." in path.split("/"):
        path = os.path.relpath(os.path.realpath(path), os.path.realpath(repo_root(specs_dir)))
    return os.path.normpath(path).replace(os.sep, "/")


def find_owners(specs_dir, path):
    """Return (all owning specs, linked specs one hop from the owners)."""
    specs = load_specs(specs_dir)
    by_real = {s.real: s for s in specs}
    path = to_repo_path(specs_dir, path)
    owners = [s for s in specs
              if s.name not in NO_OWNS_FILES and s.globs and owns(s, path)]
    linked = []
    for o in owners:
        for t in o.links:
            sp = by_real.get(t)
            if sp and sp not in owners and sp not in linked:
                linked.append(sp)
    return owners, linked


def find_owner(specs_dir, path):
    """Return (first owning spec or None, linked specs)."""
    owners, linked = find_owners(specs_dir, path)
    return (owners[0] if owners else None), linked


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv and argv[0] == "owner":
        ap = argparse.ArgumentParser(prog="temper_lint.py owner")
        ap.add_argument("path")
        ap.add_argument("--specs", default="docs/temper/specs")
        a = ap.parse_args(argv[1:])
        if not os.path.isdir(a.specs):
            print(f"error: specs dir '{a.specs}' not found; pass --specs <dir>", file=sys.stderr)
            return 2
        owners, linked = find_owners(a.specs, a.path)
        if not owners:
            print(f"no spec owns '{a.path}'; add a glob to a spec's **Paths:** header")
            return 1
        if len(owners) > 1:
            print(f"ambiguous: {len(owners)} specs own '{a.path}' (legacy overlap); "
                  f"add a '!glob' exclusion so one spec owns it")
        for o in owners:
            print(f"owner: {o.path}")
        for s in linked:
            print(f"linked: {s.path}")
        return 0
    ap = argparse.ArgumentParser(prog="temper_lint.py")
    ap.add_argument("specs_dir")
    ap.add_argument("--repo", default=None)
    a = ap.parse_args(argv)
    if not os.path.isdir(a.specs_dir):
        print(f"error: specs dir '{a.specs_dir}' not found; pass the specs directory", file=sys.stderr)
        return 2
    errors, warnings = lint(a.specs_dir, a.repo)
    for w in warnings:
        print(f"warning: {w}")
    for e in errors:
        print(f"error: {e}")
    print(f"{len(errors)} error(s), {len(warnings)} warning(s)")
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
