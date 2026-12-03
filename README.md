# WASS hybrid — single-page AI-slop scorer
Prereq: `claude` CLI on PATH (Claude Pro login). No API key, no pip deps.
Run: `python3 wass_hybrid.py <file-or-URL> [--out DIR] [--model haiku] [--no-cache]`
Reads: local file or one page fetch (never verification searches — offline lock holds).
Writes: `<slug>.hybrid.json` + `.hybrid.md` in --out. Reruns hit sha-cache (.wass-cache/), $0.
Bands (higher = worse): 0-15 High quality / 16-30 Generally good / 31-50 Mixed / 51-70 High AI slop / 71-100 Severe.
Genre scope: WASS scores experience-driven web content (blogs, marketing, reviews, portfolios — the slop habitat). Reference works (encyclopedias, paper abstracts) read Mixed by construction: no first-hand markers, institutional instead of personal authorship. See critic/rounds/04/calibration.md.
Split: code counts what is countable (repetition, filler, links, dashes, placeholders); one AI seat judges what needs understanding (claim plausibility, real-vs-imitated experience, citation support, credential credibility).
Honesty labels: originality = INTRA-PAGE PROXY (no corpus); accuracy = knowledge-cutoff, no live verification.
Math in code: WASS = sum(Wi*Ri/5). Seat failure -> fallback LLM seat, then labeled code ratings (scored:code_fallback); <30-word input -> not_scored. Never a silent zero.

## Why this seat (one-line counterexample per dim)
- originality/code: intra-page repeat detection is exact trigram overlap; an AI asked about originality reasons about meaning and misses copies.
- density/code: filler-rate per 100 words is arithmetic; an AI "feels" density and drifts.
- repetitiveness/code: shingle overlap is exact; an AI summarizes and undercounts.
- generic_ai/code: phrase/dash rates are regex; an AI normalizes style and excuses it.
- seo/code: affiliate params and clickbait lexicon are patterns; an AI debates intent instead of counting.
- editorial/code: placeholders, doubles, alt text are checkable; an AI proofreads past them.
- accuracy: seat extracts precise claims with verdicts (plausible/dubious/fabricated-looking) plus contradictions; code maps counts to 0-5. Counterexample it replaces: asking the seat to rate directly lets it invent confidence.
- expertise: seat extracts experience markers with quotes; code maps marker count/kinds to 0-5. Counterexample it replaces: keyword counting rewards stuffing.
- research: seat assesses each link (real/relevant/supports); code maps support ratio to 0-5. Counterexample it replaces: link counting rewards padding.
- authorship: seat extracts name/bio/date/credential; code maps presence to 0-5. Counterexample it replaces: presence regex can't judge credibility.

## Measured cost
Fresh page: 1 seat call (haiku default, ~$0.004 pool-acct; sonnet ~$0.07 — see shootout.md, B4). Reruns: sha-cache hit, $0.
Seat input budget: first 8000 chars, 60 links, 12 headings (prompt sha in JSON).
Failure policy: primary claude seat -> fallback LLM seat via cursor-agent (default gemini-4-neon-medium, --fallback-model; empty string disables) -> labeled code ratings, status scored:code_fallback. Never a silent zero.
Prereq detail: `claude` CLI logged in (Claude Pro). No browser, no verification searches — offline lock holds.

## Sampling (wass_sample.py)
`python3 wass_sample.py PAGE... [--out DIR] [--margin 5] [--model haiku]` scores each page code-only, then calls the seat only for uncertain pages (code total within margin of a band edge, or >= 70). Certain pages get `scored:code_only` (AI dims are keyword proxies — said on the row). Rollup reports mean/median/max plus fresh seat calls and pool-acct cost. Short pages (<30 words) are never routed to the seat.

## Extend (named seams)
- Dimension registry: WEIGHTS in wass.py; AI_DIMS/CODE_DIMS + FIX + PROMPT in wass_hybrid.py; add a dim by adding one weight, one seat line or scorer, one fix line.
- Entry seam: score_page(input, model, use_cache) returns (res, report_lines, slug) — sampling loops call it per page, no CLI needed.
- Shared helpers: wass.slugify / wass.host_of / wass.score / wass.band.

## Repeatability note
Fresh seat calls can vary between runs (model judgment, not deterministic). Only cache hits are verdict-identical — rerun to confirm, or pin --model and keep the cache.
