#!/usr/bin/env python3
"""Resolve temper tiers to pinned models and explicit efforts (spec HA3).

Standard library only. Every error names the fix (spec X2); nothing falls back
silently to another family, model or effort.

CLI: temper_models.py resolve --harness <claude-code|codex>
                              [--catalog FILE] [--config FILE] [--table FILE]
prints JSON {tier: {"model": ..., "effort": ...}}.
"""
import argparse
import json
import os
import re
import sys

try:
    import tomllib
except ImportError:  # Python < 3.11
    tomllib = None

HARNESSES = ("claude-code", "codex")
TIERS = ("trivial", "standard", "complex")
EFFORTS = ("low", "medium", "high", "xhigh", "max")
TABLE_EFFORTS = ("low", "medium", "high", "xhigh")  # "max" only by override
CLAUDE_ALIASES = ("sonnet", "opus", "haiku", "fable")
SLUG_RE = re.compile(r"^gpt-(\d+(?:\.\d+)*)-([a-z]+)$")
FAMILY_RE = re.compile(r"^[a-z]+$")

_ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), os.pardir)
# In the repo the table is src/models.toml; in a generated plugin it is models.toml at the root.
DEFAULT_TABLE = os.path.join(_ROOT, "src", "models.toml")
if not os.path.exists(DEFAULT_TABLE):
    DEFAULT_TABLE = os.path.join(_ROOT, "models.toml")


class ModelError(Exception):
    """A resolution problem; the message names the fix."""


def _require_toml():
    if tomllib is None:
        raise ModelError(
            "tomllib is unavailable: run temper with Python 3.11 or newer "
            "(python3 --version to check)")


def _load_toml(path, fix):
    _require_toml()
    try:
        with open(path, "rb") as fh:
            return tomllib.load(fh)
    except tomllib.TOMLDecodeError as exc:
        raise ModelError(f"{path}: not valid TOML ({exc}); {fix}")
    except OSError as exc:
        raise ModelError(f"{path}: unreadable ({exc}); {fix}")


def check_effort(effort, where, allow_max):
    if effort == "ultra":
        raise ModelError(
            f"{where}: effort 'ultra' is never used; set effort to one of "
            f"{', '.join(TABLE_EFFORTS + (('max',) if allow_max else ()))}")
    allowed = EFFORTS if allow_max else TABLE_EFFORTS
    if effort == "max" and not allow_max:
        raise ModelError(
            f"{where}: effort 'max' is only allowed as an explicit user override; "
            "set it in your temper config, not in the table")
    if not isinstance(effort, str) or effort not in allowed:
        raise ModelError(
            f"{where}: effort {effort!r} is invalid; use one of {', '.join(allowed)}")


def _check_family(harness, family, where):
    if not isinstance(family, str) or not FAMILY_RE.match(family):
        raise ModelError(f"{where}: family must be a lowercase word, got {family!r}")
    if harness == "claude-code" and family not in CLAUDE_ALIASES:
        raise ModelError(
            f"{where}: {family!r} is not a documented Claude Code alias; "
            f"use one of {', '.join(CLAUDE_ALIASES)}")


def load_table(path=None):
    """Return {harness: {tier: (family, effort)}} after validating the table."""
    path = path or DEFAULT_TABLE
    data = _load_toml(path, "restore src/models.toml from the plugin")
    table = {}
    for harness in HARNESSES:
        section = data.get(harness)
        if not isinstance(section, dict):
            raise ModelError(f"{path}: missing [{harness}] tiers; add "
                             f"[{harness}.trivial], [{harness}.standard], [{harness}.complex]")
        table[harness] = {}
        for tier in TIERS:
            row = section.get(tier)
            where = f"{path} [{harness}.{tier}]"
            if not isinstance(row, dict) or "family" not in row or "effort" not in row:
                raise ModelError(f"{where}: needs both 'family' and 'effort'")
            _check_family(harness, row["family"], where)
            check_effort(row["effort"], where, allow_max=False)
            table[harness][tier] = (row["family"], row["effort"])
        extra = set(section) - set(TIERS)
        if extra:
            raise ModelError(f"{path} [{harness}]: unknown tier(s) "
                             f"{', '.join(sorted(extra))}; allowed: {', '.join(TIERS)}")
    return table


def load_overrides(harness, path):
    """Return {tier: {'family'?, 'effort'?}} from [models.<harness>.<tier>]."""
    if not path:
        return {}
    data = _load_toml(path, "fix or remove the config file")
    models = data.get("models", {})
    if not isinstance(models, dict):
        raise ModelError(f"{path}: 'models' must be a table; write [models.{harness}.<tier>] "
                         "sections with 'family' and/or 'effort'")
    section = models.get(harness, {})
    if not isinstance(section, dict):
        raise ModelError(f"{path}: 'models.{harness}' must be a table of tiers; write "
                         f"[models.{harness}.<tier>] sections")
    out = {}
    for tier, row in section.items():
        where = f"{path} [models.{harness}.{tier}]"
        if tier not in TIERS:
            raise ModelError(f"{where}: unknown tier; allowed: {', '.join(TIERS)}")
        if not isinstance(row, dict):
            raise ModelError(f"{where}: must be a table; write [models.{harness}.{tier}] "
                             "with 'family' and/or 'effort'")
        bad = set(row) - {"family", "effort"}
        if bad:
            raise ModelError(f"{where}: unknown key(s) {', '.join(sorted(bad))}; "
                             "use 'family' and 'effort'")
        if "family" in row:
            _check_family(harness, row["family"], where)
        if "effort" in row:
            check_effort(row["effort"], where, allow_max=True)
        out[tier] = dict(row)
    return out


def default_catalog_path():
    base = os.environ.get("CODEX_HOME") or os.path.join(os.path.expanduser("~"), ".codex")
    return os.path.join(base, "models_cache.json")


def _warn(msg):
    print(f"temper_models: warning: {msg}", file=sys.stderr)


def version_key(text):
    """Numeric version key; trailing zeros are insignificant (6 == 6.0)."""
    parts = [int(p) for p in text.split(".")]
    while len(parts) > 1 and parts[-1] == 0:
        parts.pop()
    return tuple(parts)


def load_catalog(path, broken=None):
    """Return [(version_key, family, slug, efforts)] for listed gpt-<v>-<family> models.

    Only plain slugs gpt-<version>-<family> are candidates; preview, dated or
    otherwise suffixed variants (for example gpt-6-sol-preview) are skipped, as
    are hidden entries. Malformed entries are skipped with a warning on stderr;
    those whose slug still parses are appended to `broken` as
    (version_key, family, slug) so resolve can refuse to pin an older model.
    """
    fix = "run codex once to create it, or pass --catalog <file>"
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
    except FileNotFoundError:
        raise ModelError(f"model catalog missing at {path}: {fix}")
    except json.JSONDecodeError as exc:
        raise ModelError(f"{path}: not valid JSON ({exc}); {fix}")
    except OSError as exc:
        raise ModelError(f"{path}: unreadable ({exc}); {fix}")
    if not isinstance(data, dict) or not isinstance(data.get("models"), list):
        raise ModelError(f"{path}: top level must be an object with a 'models' list; {fix}")
    cands = []
    for i, entry in enumerate(data["models"]):
        if not isinstance(entry, dict) or not isinstance(entry.get("slug"), str):
            _warn(f"{path}: skipping entry {i}: it needs a string 'slug' ({fix})")
            continue
        m = SLUG_RE.match(entry["slug"])
        if not m or entry.get("visibility", "list") != "list":
            continue
        levels = entry.get("supported_reasoning_levels")
        if not isinstance(levels, list) or not all(
                isinstance(x, dict) and isinstance(x.get("effort"), str) for x in levels):
            _warn(f"{path}: skipping entry {i} ({entry['slug']}): "
                  "'supported_reasoning_levels' must be a list of objects with a "
                  f"string 'effort' ({fix})")
            if broken is not None and entry.get("visibility", "list") == "list":
                broken.append((version_key(m.group(1)), m.group(2), entry["slug"]))
            continue
        cands.append((version_key(m.group(1)), m.group(2),
                      entry["slug"], [x["effort"] for x in levels]))
    return cands


def resolve(harness, catalog=None, config=None, table=None):
    """Return {tier: {'model': str, 'effort': str}} for the harness."""
    if harness not in HARNESSES:
        raise ModelError(f"unknown harness {harness!r}; use one of {', '.join(HARNESSES)}")
    rows = load_table(table)[harness]
    overrides = load_overrides(harness, config)
    broken = []
    cat_path = catalog or default_catalog_path()
    cands = load_catalog(cat_path, broken) if harness == "codex" else None
    out = {}
    for tier in TIERS:
        family, effort = rows[tier]
        ovr = overrides.get(tier, {})
        family = ovr.get("family", family)
        effort = ovr.get("effort", effort)
        fam_src = f"override in {config}" if "family" in ovr else "table src/models.toml"
        eff_src = f"override in {config}" if "effort" in ovr else "table src/models.toml"
        fam_fix = config if "family" in ovr else "src/models.toml"
        if harness == "claude-code":
            out[tier] = {"model": family, "effort": effort}
            continue
        pool = [c for c in cands if c[1] == family]
        if not pool:
            raise ModelError(
                f"tier {tier}: no valid listed model of family '{family}' in the catalog "
                f"(family from {fam_src}); change the family in {fam_fix} "
                "or update Codex so the catalog lists it")
        best = max(pool, key=lambda c: (c[0], c[2]))
        newer = [b for b in broken if b[1] == family and b[0] > best[0]]
        if newer:
            raise ModelError(
                f"tier {tier}: catalog entry {newer[0][2]} is newer than {best[2]} but "
                f"malformed, so no model is pinned; fix its 'supported_reasoning_levels' "
                f"in {cat_path} (run codex once to refresh it) or pass another --catalog")
        if effort not in best[3]:
            offered = [e for e in best[3] if e in EFFORTS
                       and (e != "max" or eff_src.startswith("override"))]
            eff_fix = config if "effort" in ovr else "src/models.toml"
            if not offered:
                raise ModelError(
                    f"tier {tier}: {best[2]} offers no allowed effort (effort from {eff_src}, "
                    f"family from {fam_src}); pick another family in {fam_fix}")
            raise ModelError(
                f"tier {tier}: {best[2]} does not support effort '{effort}' "
                f"(effort from {eff_src}, family from {fam_src}); change the effort in "
                f"{eff_fix} to one of {', '.join(offered)}")
        out[tier] = {"model": best[2], "effort": effort}
    return out


def main(argv=None):
    p = argparse.ArgumentParser(prog="temper_models.py")
    sub = p.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("resolve", help="print {tier: {model, effort}} as JSON")
    r.add_argument("--harness", required=True, choices=HARNESSES)
    r.add_argument("--catalog", help="Codex model catalog (default ~/.codex/models_cache.json)")
    r.add_argument("--config", help="user config file with per-tier overrides")
    r.add_argument("--table", help="tier table (default src/models.toml)")
    args = p.parse_args(argv)
    try:
        result = resolve(args.harness, args.catalog, args.config, args.table)
    except ModelError as exc:
        print(f"temper_models: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
