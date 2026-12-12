# docs-model

**Owns:** living specs, finish line, ownership headers, the index, glossary, spec lint, doc-sync, constraints, security file, approval classes, adoption. **Paths:** `scripts/temper_lint.py`, `scripts/temper_memory.py`.
**Links:** [flow](flow.md), [review](review.md) (security RV9), [harness](harness.md) (setup), [index](index.md) (X1–X5).

## DM1. Layout (in a user's repo)

Docs root (setting `docs_root`, default `docs/temper/`; an adopted forge repo keeps `docs/forge/`):
- `specs/index.md`, `specs/GLOSSARY.md`, `specs/<name>.md`;
- `plans/<date>-<slug>.md`;
- `constraints.md`;
- `security.md`.

Specs, plans and constraints are committed and tool-neutral: plain markdown about the user's code.

## DM2. Living specs

1. One spec per area the user chooses (by system, layer or concern); the current state, not per-change history.
2. Header: `Owns:` rules and code path globs, with `!glob` exclusions; `Links:` the cross-cutting specs it relies on. A path is owned by exactly one spec after exclusions.
3. Cross-cutting concerns (auth, errors, design tokens…) have their own spec. Other specs link to them and never restate their rules.
4. Telegraphic style; no history, no plan language, no code beyond interfaces.
5. **As built** sections are marked `<!-- as-built -->` … `<!-- /as-built -->`. Reviewers and briefs treat them as context, not requirements. An as-built rule becomes a requirement when an approved change edits it and removes the marker.
6. **Finish line.** Every spec or amendment temper writes has two short lists, in the section that carries the change: **Must do** (the outcomes that make it done, each checkable) and **May miss** (gaps it accepts, or "none named"). Together they are the change's finish line. They are current rules like the rest of the spec: a later change to that behaviour edits them. After gate 1 of a run, its finish line changes only with the user's yes.

## DM3. Finding the specs for a change

Map each touched or expected file to the spec whose `Owns:` paths match it, then add one hop of linked cross-cutting specs. Briefs and reviewers load only those. Unmatched files are reported by lint.

## DM4. Spec lint (`temper_lint.py`, deterministic)

Errors: broken links; a spec missing from the index; overlapping path ownership; a rule stated in two specs (normalised sentence match); a missing `Owns:` header (except `index.md` and `GLOSSARY.md`). Warnings: code paths no spec owns; a spec over about 500 lines (suggests a split along ownership lines; never blocks); glossary terms used but undefined. Runs before spec review, at doc-sync, and on demand.

## DM5. Index and glossary

`index.md` lists every spec with its owned rules and paths. `GLOSSARY.md` defines domain terms; design questions use and extend it.

## DM6. Doc-sync (end of final review)

1. May write: behaviour settled where the spec was silent (test cases from spec review, rulings); index and glossary updates; new security precedents.
2. Never rewrites an approved requirement to match the build. A mismatch is a finding.
3. Every spec change since gate 1 appears in the PR's Spec changes. Lint must pass.

## DM7. Constraints (`constraints.md`)

Durable project rules (e.g. "all money is integer cents"). Carried over from forge unchanged: edited only through `temper_memory.py`; a format check; a cap of 12 rules; six authoring tests (specific, checkable, durable, not in a spec, not obvious, has a reason); a new constraint needs the user's approval at a gate; a guard refuses direct edits to the file; per-rule word budgets; a marker directory records approved changes. Loaded into every brief. (Forge J1–J8.)

## DM8. Security file (`security.md`)

1. **Sensitive paths** (globs): trigger the security pass and flag the PR. Default seed: auth and sessions, external input handlers, HTML and log output, secrets and crypto, payments, CI and agent-rules files, dependency manifests.
2. **Approval classes:** kinds of change flagged at the PR (default: migrations, CI files, new dependencies, permission or auth rules). Never a stop.
3. **Precedents:** confirmed security fixes and "intended" notes for false alarms; they steer the triggered pass.
4. Read from the **base branch**, so a change can't relax its own rules. Updated only by events: a confirmed security fix adds a precedent; a new trust boundary prompts a proposed amendment; a false alarm adds an "intended" note. Size-budgeted; changes show in Spec changes.
5. `setup` proposes the seed; the user edits or accepts it.

## DM9. Adoption

1. `setup` on a repo with `docs/forge/`: keeps it as `docs_root`, finishes nothing, and moves nothing.
2. Adoption is **one commit that only adds**: the index, glossary, `Owns:` headers on existing specs, the security file, and config. It lands as its own small PR. Reverting it restores the previous state.
3. Adopted specs are marked `legacy: true` in their header. For legacy specs, overlapping ownership is a lint warning, not an error, until they are consolidated through normal changes. Verify at build time that forge's own lint tolerates the added headers.
4. Forge plans still in flight must finish under forge first; `setup` refuses to adopt while a forge run is in progress and says why.
5. On a repo without specs: `setup` can propose an area map (areas and their path globs) as an index with no specs yet; specs grow through gear 2's as-built sections.
