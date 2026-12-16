# VALIDATION — ai-slop-scorer v1.1.0 (2026-12-04)

How this system is proven. Every number below is produced by the fixtures in this repo —
rerun any line to reproduce it. No seats, no network (except live-URL rows).

## Fixture separations (G1)

| axis | clean fixture | slop fixture | separation |
|---|---|---|---|
| WASS content (0-100) | `good.md` 13.2 High quality | `slop.md` 70.0 High AI slop | 56.8 |
| VASS visual (0-100) | `good-visual.html` 0 Clean | `slop-visual.html` 100 Heavy | 100 |
| CASS copy (0-100) | `copy-good.md` 0 Clean | `copy-slop.md` 34 Heavy | 34 |
| CRFT craft (points) | `craft-good.html` 0 Clean | `craft-slop.html` 75 Failing (7 triggers) | 75 |

Error fixtures: `fix-empty.md`, `fix-garbage.md`, `fix-jsonly.html` → `not_scored`, zero cache writes.
`craft-empty.html` → `not_scored` (thin page). Missing inputs → `not_scored`, never traceback.
`--max-slop N` exits 2 on breach, 0 otherwise (all four scorers).

## Determinism (G3)

Reruns byte-identical (`cmp` clean), including across `PYTHONHASHSEED=0/1/42`.
Hybrid AI seats vary run to run (same band, e.g. 11.8/13.8/17.2 observed) — cache hits are exact.

## Dogfood (live pages, 4 axes each)

| page | WASS | VASS | CASS | CRFT |
|---|---|---|---|---|
| own profile site | 15.8 Generally good | 18 Mild | 0 Clean | 0 Clean |
| paulgraham.com greatwork essay | 35.6 Mixed | 0 | 16 Mild | 15 (no viewport meta — true positive) |
| example.com | not_scored (25 words, min 30) | 0 | thin | 0 |
| tailwindcss.com | 32.8 Mixed | 0 Clean | 0 Clean | 0 Clean |

Two engine bugs caught by dogfood and fixed: empty text on tag-soup pages, var()-blind CSS.
WASS input pipeline (scoring untouched): MHTML unwrapped to the page-URL part,
quoted-printable decoded, reader-visible text only — script/style, header/nav/
footer/aside/form, common chrome classes (separator-boundary matched, so hashed
atomic classes don't false-positive), hidden/display:none/aria-hidden subtrees
stripped; skipped words counted in stats. Saved LinkedIn profile: 616,867 raw
words -> 829 scored + 484 chrome-skipped, 51.2 High -> 29.6 Generally good.
PG essay Mixed confirmed by a fresh hybrid seat (40.2, same band — seat agrees expertise 4,
research 4): scope finding, rubric untouched. Tailwind VASS 0 is honest (system stack resolved,
no template tells).

## Council review

R11 blind council (3 seats, frozen 8-row scorecard): medians 8/6/8/7/7/4/8/8, 3x REWORK.
Every quoted grievance fixed and re-verified (two crash bugs, thin-page gate, error-evidence
retention, effective-weight fix lists, sampler flags column, batch failure isolation).
Shipped on green W gates per owner call.

## Security (all clean, 2026-12-16)

- Safety DB: no vulnerabilities found for ai-slop-scorer 1.1.3; Safety CLI
  `check` over the installed env: 13 findings, all in `filelock` (the
  scanners' own dependency), zero in this package. pip-audit (OSV) agrees.
- Bandit 1.9.4 over all modules: 0 issues, 0 warnings. 8 initial findings
  triaged honestly: 3x B310 closed by adding sink-side http(s) scheme
  allowlists in the three loaders; 5x subprocess findings (B404/B603/B607)
  marked `# nosec` with justification (argv lists, shell=False, page text
  passed as data). No behavior changed except refusing non-http(s) schemes.
- Gitleaks 8.30.1: no leaks in tree or across all 18 commits.
- Standing reason: zero third-party dependencies, so no transitive
  vulnerabilities are possible by construction.

## Scope limits (read before citing)
- Scores pages, not sites (use `grade site` for multi-page rollups — no single site score).
- Knowledge cutoff, no live verification (accuracy dim is plausibility, not fact-check).
- Originality is intra-page (no web corpus for copy detection).
- Visual/craft checks are static (no rendering; geometry-gated rules use documented proxies;
  mobile reflow + form behavior report unknown, never scored).
- Genre: experience-driven web content. Reference works read Mixed by construction.
- Copy gates: <150 words statistical unknown; 150-299 half weight; >=300 full.

## Method lineage

Pattern weights verbatim from slop-detect spec v2026.11 (MIT, ravidsrk/slop-detect):
design patterns, copy-axis, craft checks. Review-status items ship at 0 pts, reported only.
`[OURS]` marks the 6 visual + 3 copy additions plus trigger-count craft tiers.
Tiers: WASS bands 15/30/50/70/100 · VASS 9/27/100 · CASS 7/19/100 · CRFT 0/1-2/3+ triggers.
