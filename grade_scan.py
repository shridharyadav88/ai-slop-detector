#!/usr/bin/env python3
"""WASS sample v1: multi-page scoring with code pre-filter + AI seat on uncertain pages.
Usage: python3 grade_scan.py PAGE... [--out DIR] [--margin PTS] [--model M] [--fallback-model M]
Certain page (code-only verdict): code total farther than margin from every band edge
(15/30/50/70) AND code total < 70. Default margin 5. Everything else gets the full hybrid seat.
Rollup reports per-page verdicts plus mean/median/max and seat spend.
Needs `claude` CLI only for uncertain pages; certain pages cost zero tokens."""
import argparse, json, os, statistics, sys

import grade_content
import grade_ai

EDGES = tuple(lim for lim, _ in grade_content.BANDS[:-1])


def code_total(inp):
    url = inp if inp.startswith("http") else ""
    raw, is_html = grade_content.load(inp)
    slug = grade_content.slugify(inp)
    d = grade_content.parse(raw, is_html, slug)
    d["host"] = grade_content.host_of(inp)
    R, ev = grade_content.score(d)
    wpts = {k: round(grade_content.WEIGHTS[k] * v / 5, 2) for k, v in R.items()}
    return round(sum(wpts.values()), 2), R, ev, d, url, slug


def main():
    ap = argparse.ArgumentParser(description="WASS multi-page sample: code filter + seat on uncertain pages")
    ap.add_argument("inputs", nargs="+", help="files or http(s) URLs to score")
    ap.add_argument("--out", default=".", help="output dir")
    ap.add_argument("--margin", type=float, default=5.0, help="band-edge distance marking uncertainty (default 5)")
    ap.add_argument("--model", default=grade_ai.DEFAULT_MODEL)
    ap.add_argument("--fallback-model", default="gemini-4-neon-medium")
    a = ap.parse_args()
    os.makedirs(a.out, exist_ok=True)
    rows, seat_calls, seat_cost = [], 0, 0.0
    for inp in a.inputs:
        try:
            total, R, ev, d, url, slug = code_total(inp)
        except (OSError, ValueError) as e:
            rows.append({"input": inp, "status": "unreadable: %s" % str(e)[:120],
                         "grade_content": None, "files": "-", "seat": "none"})
            continue
        if len(grade_content.toks(d["text"])) < grade_ai.MIN_WORDS:
            rows.append({"input": inp, "status": "not_scored:only_%d_words" % len(grade_content.toks(d["text"])),
                         "grade_content": None, "files": "-", "seat": "none (too short)"})
            continue
        uncertain = total >= 70 or min(abs(total - e) for e in EDGES) <= a.margin
        if not uncertain:
            cjp = os.path.join(a.out, slug + ".code.json")
            cmp_ = os.path.join(a.out, slug + ".code.md")
            with open(cjp, "w") as f:
                json.dump({"input": inp, "status": "scored:code_only", "grade_content": total,
                           "band": grade_content.band(total), "ratings": R, "evidence": ev}, f, indent=2)
            with open(cmp_, "w") as f:
                f.write("# WASS code-only report: %s\n\n**Score %.1f/100 — %s** (code only; AI dims are keyword proxies)\n" % (inp, total, grade_content.band(total)))
            rows.append({"input": inp, "status": "scored:code_only", "grade_content": total,
                         "band": grade_content.band(total), "ratings": R, "files": slug + ".code.md",
                         "seat": "none (certain: code-only; AI dims are keyword proxies)"})
            continue
        try:
            res, L, _s = grade_ai.score_page(inp, a.model, True, a.fallback_model,
                                               _pre=(d, url, slug))
        except grade_ai.WassInputError as e:
            rows.append({"input": inp, "status": "unreadable: %s" % str(e)[:120],
                         "grade_content": None, "files": "-", "seat": "none"})
            continue
        sc = res.get("seat", {})
        if sc.get("model") and not sc.get("cached") and "failed" not in sc:
            seat_calls += 1
            try:
                seat_cost += float((sc.get("tokens") or {}).get("cost_usd") or 0)
            except (TypeError, ValueError):
                pass
        jp = os.path.join(a.out, slug + ".hybrid.json")
        mp = os.path.join(a.out, slug + ".hybrid.md")
        with open(jp, "w") as f:
            json.dump(res, f, indent=2)
        with open(mp, "w") as f:
            f.write("\n".join(L) + "\n")
        if res["status"].startswith("not_scored"):
            seat_txt = "none (too short)"
        elif res["status"] == "scored:code_fallback":
            seat_txt = "code (fallback)"
        else:
            seat_txt = (sc.get("model", "?") + (", cached" if sc.get("cached") else ", fresh") +
                        (" (fallback from %s)" % sc["fallback_from"] if sc.get("fallback_from") else ""))
        rows.append({"input": inp, "status": res["status"], "grade_content": res["grade_content"],
                     "band": res["band"], "ratings": res["ratings"],
                     "files": slug + ".hybrid.md", "seat": seat_txt})
    scored = [r["grade_content"] for r in rows if isinstance(r["grade_content"], (int, float))]
    rollup = {"pages": len(rows), "scored": len(scored),
              "mean": round(statistics.mean(scored), 1) if scored else None,
              "median": round(statistics.median(scored), 1) if scored else None,
              "max": max(scored) if scored else None,
              "seat_calls_fresh": seat_calls, "seat_cost_usd": round(seat_cost, 4)}
    out = {"mode": "sample-v1", "margin": a.margin, "pages": rows, "rollup": rollup}
    jp = os.path.join(a.out, "sample.json")
    mp = os.path.join(a.out, "sample.md")
    with open(jp, "w") as f:
        json.dump(out, f, indent=2)
    L = ["# WASS sample report (%d pages, margin %.0f)" % (len(rows), a.margin),
         "\nRollup: mean %s / median %s / max %s over %d scored; fresh seat calls %d ($%s pool-acct).\n" % (
             rollup["mean"], rollup["median"], rollup["max"], rollup["scored"],
             seat_calls, rollup["seat_cost_usd"]),
         "| Page | Score | Band | Status | Seat | Files |",
         "|---|---|---|---|---|---|"]
    for r in rows:
        L.append("| %s | %s | %s | %s | %s | %s |" % (
            r["input"].split("/")[-1][:40], r["grade_content"], r.get("band", "-"),
            r["status"], r["seat"], r.get("files", "-")))
    with open(mp, "w") as f:
        f.write("\n".join(L) + "\n")
    print(json.dumps({"pages": len(rows), "rollup": rollup, "json": jp, "md": mp}))


if __name__ == "__main__":
    sys.exit(main())
