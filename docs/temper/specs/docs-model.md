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

Durable project rules (e.g. "all money is integer cents"). Carried over from forge: edited only through `temper_memory.py`; a format check; a cap of 12 rules; six authoring tests (specific, checkable, durable, not in a spec, not obvious, has a reason); a new constraint needs the user's approval at a gate; a guard refuses direct edits to the file; per-rule word budgets; a marker directory records approved changes. Loaded into every brief. (Forge J1–J8.)

1. **Where.** The file is `<docs root>/constraints.md`; its markers are in `constraints.approved/` beside it, committed with the repo. `temper_memory.py` with no `--file` uses the docs root from `temper.toml` at the repo's top level (`docs/temper` when there is no `temper.toml`; outside a git repo the current folder stands in for the top level), and with no `--specs-dir` uses that docs root's `specs/`. `check` names the file it checked. A `temper.toml` that can't be read is an error that names the fix, never a silent fall back to the default.
2. **Word budgets apply when a rule is written.** `add` refuses a rule with a field over its budget. `edit` refuses when a field it changes ends over its budget; a field it leaves alone is not checked. A rule already in the file never blocks adding or editing another rule because of its length. On read (`check`, and the check before every brief) a field over its budget is a **warning** that names the rule and its `edit` command: it never fails the check and never blocks a brief. `check` prints it; a brief carries it in its notes. Everything else the check reports still fails it: format, the cap, duplicate ids or rules, and a direct edit.
3. **Adopted constraints.** When `setup` adopts a repo ([DM9](#dm9-adoption)) whose constraints file holds rules and whose marker directory holds no marker, it adds one **adoption marker** that records the file as it stands as approved. The marker is part of the adoption commit.
   - The setup preview says so before anything is written: how many rules are adopted as approved, each with its id and its rule text, and every problem the check would still report once the marker is written, each with its fix. Fields over their budget are listed as warnings; anything that fails the check is listed as "fix before the first run".
   - After adoption the check passes on the untouched file. A later hand edit, emptying or deletion of the file is caught as a direct edit, as with any marker: the adoption marker records each adopted rule's id, and the check before a brief runs even when the file is missing.
   - Setup writes an adoption marker only when the marker directory holds no marker at all. Where one exists, setup writes none, so running setup again never approves a hand edit.
   - A repo adopted before this rule gets its marker by running setup again, in one commit that only adds (with anything else setup finds missing). So that its user finds this out, the direct-edit failure names that fix when the file holds rules and the marker directory holds no marker: "if this repo was adopted from forge, run setup again; it shows the rules and records them as approved".
   - A constraints file that can't be parsed gets no marker; the preview names the line and the fix.

**Must do:**
- In a repo adopted from forge whose constraints file has nothing else wrong with it (format, cap, duplicates), the first brief builds: no direct-edit failure, and a rule over its word budget does not block it.
- In a repo adopted before this change, the failed check names running setup again as the fix; after that the brief builds, when the file has nothing else wrong with it.
- The setup preview for such a repo lists the rules it adopts as approved and every problem with the file, before anything is written.
- A hand edit after adoption still fails the check, and running setup again does not clear it.
- `add` still refuses a rule over budget; `edit` still refuses a changed field over budget.
- In an adopted repo, `temper_memory.py check` with no `--file` checks `docs/forge/constraints.md` and says so.
- The user guide says what adoption does with constraints.

**May miss:**
- Rules adopted over their budget are never forced shorter; they stay as warnings.
- A constraint added through forge's own tool after adoption has no temper marker and reads as a direct edit; the fix is to make the change with `temper_memory.py`.
- `temper_memory.py` reads `temper.toml` from the working tree, not from a run's approved base.

## DM8. Security file (`security.md`)

1. **Sensitive paths** (globs): trigger the security pass and flag the PR. Default seed: auth and sessions, external input handlers, HTML and log output, secrets and crypto, payments, CI and agent-rules files, dependency manifests.
2. **Approval classes:** kinds of change flagged at the PR (default: migrations, CI files, new dependencies, permission or auth rules). Never a stop.
3. **Precedents:** confirmed security fixes and "intended" notes for false alarms; they steer the triggered pass.
4. Read from the **base branch**, so a change can't relax its own rules. Updated only by events: a confirmed security fix adds a precedent; a new trust boundary prompts a proposed amendment; a false alarm adds an "intended" note. Size-budgeted; changes show in Spec changes.
5. `setup` proposes the seed; the user edits or accepts it.

## DM9. Adoption

1. `setup` on a repo with `docs/forge/`: keeps it as `docs_root`, finishes nothing, and moves nothing.
2. Adoption is **one commit that only adds**: the index, glossary, `Owns:` headers on existing specs, the security file, config, and the adoption marker for existing constraints (DM7.3). It lands as its own small PR. Reverting it restores the previous state.
3. Adopted specs are marked `legacy: true` in their header. For legacy specs, overlapping ownership is a lint warning, not an error, until they are consolidated through normal changes. Verify at build time that forge's own lint tolerates the added headers.
4. Forge plans still in flight must finish under forge first; `setup` refuses to adopt while a forge run is in progress and says why.
5. On a repo without specs: `setup` can propose an area map (areas and their path globs) as an index with no specs yet; specs grow through gear 2's as-built sections.
