#!/usr/bin/env python3
"""WASS-SITE v1 — 4-axis site sampler. $0, deterministic, stdlib only, zero tokens.

Usage: python3 grade_site.py PAGE... [--out DIR]  (or --list FILE with one input per line)
Scores each page on WASS (content) + VASS (visual) + CASS (copy) + CRFT (craft) and rolls up
per-axis mean/median/max. Reports a site PROFILE (4 bands) — no invented single number.
"""
import argparse, json, os, re, statistics, sys
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import grade_content as WASS
import grade_design as VASS
import grade_words as CASS
import grade_craft as CRFT

VERSION = "grade_content-site-1"

def score_content(inp):
    try:
        raw, is_html = WASS.load(inp)
        d = WASS.parse(raw, is_html, WASS.slugify(inp))
        d["host"] = WASS.host_of(inp)
        R, ev = WASS.score(d)
        total = round(sum(WASS.WEIGHTS[k]*v/5 for k, v in R.items()), 2)
        return {"status": "scored", "grade_content": total, "band": WASS.band(total)}
    except FileNotFoundError:
        return {"status": "not_scored", "reason": "file not found"}
    except Exception as e:
        return {"status": "not_scored", "reason": f"{type(e).__name__}: {e}"}

def one(inp):
    w = score_content(inp)
    v = VASS.score_page(inp)
    c = CASS.score_page(inp)
    k = CRFT.score_page(inp)
    return {"input": inp,
        "grade_content": w.get("grade_content"), "content_band": w.get("band"), "content_status": w.get("status", "scored"),
        "content_reason": w.get("reason"),
        "vass": v.get("vass"), "vass_tier": v.get("tier"), "vass_status": v.get("status"),
        "vass_reason": v.get("reason"),
        "vass_skipped_sheets": (v.get("stats") or {}).get("stylesheets_skipped", 0),
        "cass": c.get("cass"), "cass_tier": c.get("tier"), "cass_status": c.get("status"),
        "cass_reason": c.get("reason"),
        "cass_confidence": (c.get("stats") or {}).get("prose_confidence"),
        "craft": k.get("craft"), "craft_tier": k.get("tier"), "craft_status": k.get("status"),
        "craft_reason": k.get("reason")}

def flags(p):
    f = []
    if p.get("cass_confidence") in ("low", "thin"): f.append(f"CASS:{p['cass_confidence']}-confidence(half-weight)")
    if p.get("vass_skipped_sheets"): f.append(f"VASS:{p['vass_skipped_sheets']} sheets skipped")
    for ax in ("grade_content", "vass", "cass", "craft"):
        if p.get(ax + "_status") != "scored" and p.get(ax + "_reason"):
            f.append(f"{ax.upper()}:{p[ax + '_reason'][:60]}")
    return "; ".join(f) or "-"

def roll(vals):
    vals = [v for v in vals if isinstance(v, (int, float))]
    if not vals: return {"n": 0}
    return {"n": len(vals), "mean": round(statistics.mean(vals), 1),
            "median": round(statistics.median(vals), 1), "max": max(vals)}

def main():
    ap = argparse.ArgumentParser(description="WASS-SITE v1 4-axis sampler")
    ap.add_argument("pages", nargs="*")
    ap.add_argument("--list", default=None)
    ap.add_argument("--out", default=".")
    a = ap.parse_args()
    inputs = list(a.pages)
    if a.list:
        try:
            with open(a.list) as f: inputs += [l.strip() for l in f if l.strip() and not l.startswith("#")]
        except OSError as e:
            print(json.dumps({"status": "not_scored", "reason": f"list file: {e}"}))
            return
    if not inputs: ap.error("no pages given")
    pages = []
    for p in inputs:
        try: pages.append(one(p))
        except Exception as e:
            pages.append({"input": p, "grade_content": None, "content_band": None, "content_status": "not_scored",
                "content_reason": f"sampler: {type(e).__name__}: {e}",
                "vass": None, "vass_tier": None, "vass_status": "not_scored", "vass_reason": "sampler error",
                "cass": None, "cass_tier": None, "cass_status": "not_scored", "cass_reason": "sampler error",
                "craft": None, "craft_tier": None, "craft_status": "not_scored", "craft_reason": "sampler error"})
    site = {"tool": VERSION, "pages": pages,
        "rollup": {"grade_content": roll([p["grade_content"] for p in pages]),
                   "vass": roll([p["vass"] for p in pages]),
                   "cass": roll([p["cass"] for p in pages]),
                   "craft": roll([p["craft"] for p in pages])},
        "note": "Site profile = 4 axis rollups. No single-number site score: axes measure different things."}
    os.makedirs(a.out, exist_ok=True)
    jp = os.path.join(a.out, "site.json")
    with open(jp, "w") as f: json.dump(site, f, indent=2)
    L = ["# Site profile (4 axes, no single score)", "",
         "| page | Content | Visual | Copy | Craft | flags |",
         "|---|---|---|---|---|---|"]
    for p in pages:
        L.append(f"| {p['input'][:40]} | {p['grade_content']} {p['content_band'] or p['content_status']} | {p['vass']} {p['vass_tier'] or p['vass_status']} | {p['cass']} {p['cass_tier'] or p['cass_status']} | {p['craft']} {p['craft_tier'] or p['craft_status']} | {flags(p)[:80]} |")
    L += ["", "## Rollup (mean / median / max over scored pages)"]
    for ax in ("grade_content", "vass", "cass", "craft"):
        r = site["rollup"][ax]
        L.append(f"- {ax}: {r}")
    L += ["", "_No single-number site score: axes measure different things._"]
    with open(os.path.join(a.out, "site.md"), "w") as f: f.write("\n".join(L) + "\n")
    print(json.dumps({"pages": len(pages), "rollup": site["rollup"], "json": jp}))

if __name__ == "__main__":
    main()
