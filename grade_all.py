#!/usr/bin/env python3
"""WASS-ALL v1 — one command, full analysis. $0, deterministic, stdlib only, zero tokens.

Usage: python3 grade_all.py INPUT [--out DIR] [--max-slop N]
  INPUT = local file or http(s) URL. Runs WASS (content) + VASS (visual) +
  CASS (copy) + CRFT (craft) on the single input and writes ONE report:
  <slug>-all.json + <slug>-all.md, with a unified Fix-first list an AI (or a
  human) can work through top to bottom. No hybrid seat here: anything that
  needs a judgment call stays in grade_ai.py, which spends real tokens.

Exit codes: 0 scored (or not_scored with reason), 2 = breach (WASS over
--max-slop, or any axis in its worst band: WASS>=51, VASS Heavy, CASS Heavy,
CRFT Failing).
"""
import argparse, json, os, sys
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import grade_content as WASS
import grade_design as VASS
import grade_words as CASS
import grade_craft as CRFT

VERSION = "grade-all-1"
DISP = {"WASS": "Content", "VASS": "Visual", "CASS": "Copy", "CRFT": "Craft"}


def run_content(inp):
    try:
        raw, is_html = WASS.load(inp)
    except FileNotFoundError:
        return {"axis": "WASS", "status": "not_scored", "reason": "file not found"}
    except IsADirectoryError:
        return {"axis": "WASS", "status": "not_scored", "reason": "is a directory, not a file"}
    except Exception as e:
        return {"axis": "WASS", "status": "not_scored", "reason": f"{type(e).__name__}: {e}"}
    d = WASS.parse(raw, is_html, WASS.slugify(inp))
    d["host"] = WASS.host_of(inp)
    nwords = len(WASS.toks(d["text"]))
    if nwords < 30:
        return {"axis": "WASS", "status": "not_scored", "reason": f"only {nwords} words (min 30)"}
    R, ev = WASS.score(d)
    wpts = {k: round(WASS.WEIGHTS[k] * v / 5, 2) for k, v in R.items()}
    total = round(sum(wpts.values()), 2)
    fixes = [{"dim": k, "cost": wpts[k], "action": WASS.FIX[k],
              "signal": ev[k][0] if ev[k] else ""}
             for k in sorted(WASS.WEIGHTS, key=lambda k: -wpts[k]) if wpts[k] > 0]
    return WASS._pub({"axis": "WASS", "status": "scored", "score": total, "band": WASS.band(total),
            "ratings": R, "weighted_points": wpts, "evidence": ev, "fix": fixes,
            "words": nwords, "chrome_words_skipped": d.get("chrome_skipped", 0)})


def axis_fixes(mod, res):
    out = []
    for pid, wt, name, *_ in mod.PATTERNS:
        if res.get("ratings", {}).get(pid) == 1:
            ev = res.get("evidence", {}).get(pid, [])
            out.append({"dim": f"{name} ({pid})", "cost": wt,
                        "action": mod.FIX.get(pid, ""), "signal": ev[0] if ev else ""})
    out.sort(key=lambda e: -e["cost"])
    return out


def main():
    ap = argparse.ArgumentParser(description="WASS-ALL v1: all four axes, one report")
    ap.add_argument("input", help="local file or http(s) URL")
    ap.add_argument("--out", default=".")
    ap.add_argument("--max-slop", type=float, default=None,
                    help="CI gate on the WASS score (higher = worse)")
    a = ap.parse_args()
    w = run_content(a.input)
    axes = [w]
    for mod, key, tkey in ((VASS, "VASS", "tier"), (CASS, "CASS", "tier"), (CRFT, "CRFT", "tier")):
        try:
            r = mod.score_page(a.input)
            if r.get("status") == "scored":
                r = mod._pub(r)
        except FileNotFoundError:
            r = {"axis": key, "status": "not_scored", "reason": "file not found"}
        except IsADirectoryError:
            r = {"axis": key, "status": "not_scored", "reason": "is a directory, not a file"}
        except Exception as e:
            r = {"axis": key, "status": "not_scored", "reason": f"{type(e).__name__}: {e}"}
        r["axis"] = key
        axes.append(r)
    for r, mod in zip(axes[1:], (VASS, CASS, CRFT)):
        if r.get("status") == "scored":
            r["fix"] = axis_fixes(mod, r)
    for r in axes:
        r["axis"] = DISP.get(r["axis"], r["axis"])
    order = {"Content": 0, "Visual": 1, "Copy": 2, "Craft": 3}
    scored = [r for r in axes if r.get("status") == "scored"]
    band_rank = {"Severe AI slop": 0, "High AI slop": 0, "Failing": 0, "Heavy": 0,
                 "Mixed quality": 1, "Mild": 1, "Needs work": 1,
                 "Generally good": 2, "Clean": 2, "High quality": 2}
    band_of = {"Content": (lambda r: r.get("band", "")),
               "Visual": (lambda r: r.get("tier", "")),
               "Copy": (lambda r: r.get("tier", "")),
               "Craft": (lambda r: r.get("tier", ""))}
    unified = []
    for r in sorted(scored, key=lambda r: (band_rank.get(band_of[r["axis"]](r), 3), order[r["axis"]])):
        for f in r.get("fix", []):
            unified.append({"axis": r["axis"], **f})
    res = {"input": a.input, "tool": VERSION,
           "method": "4 code axes, stdlib only, zero tokens; no hybrid seat (see grade_ai.py)",
           "axes": axes, "fix_first_unified": unified}
    os.makedirs(a.out, exist_ok=True)
    slug = WASS.slugify(a.input)
    jp, mp = os.path.join(a.out, slug + "-all.json"), os.path.join(a.out, slug + "-all.md")
    with open(jp, "w") as f:
        json.dump(res, f, indent=2)
    L = [f"# Grade report (all axes): {a.input}",
         "_Axes: Content, Visual, Copy, Craft (machine keys `wass`/`vass`/`cass`/`crft` in JSON)._", ""]
    L.append("| Axis | Score | Band |")
    L.append("|---|---|---|")
    for r in axes:
        if r.get("status") == "scored":
            sc = r.get("score", r.get("vass", r.get("cass", r.get("craft"))))
            bd = r.get("band", r.get("tier"))
            L.append(f"| {DISP.get(r['axis'], r['axis'])} | {sc} | {bd} |")
        else:
            L.append(f"| {DISP.get(r['axis'], r['axis'])} | not scored | {r.get('reason', '')} |")
    L.append("")
    if unified:
        L.append("## Fix first, all axes (worst band first, then worst cost)")
        L.append("_Costs are per-axis points, not cross-axis commensurable: "
                 "fix the top band first, then the highest cost inside it._")
        for i, f in enumerate(unified, 1):
            L.append(f"\n### {i}. [{DISP.get(f['axis'], f['axis'])}] {f['dim']} ({f['cost']} pts)")
            if f["action"]:
                L.append(f"- Do this: {f['action']}")
            if f["signal"]:
                L.append(f"- Signal: {f['signal']}")
    else:
        L.append("_Nothing to fix: all scored axes are clean._")
    with open(mp, "w") as f:
        f.write("\n".join(L) + "\n")
    print(json.dumps({"axes": [(r["axis"], r.get("status")) for r in axes],
                      "fixes": len(unified), "json": jp, "md": mp}))
    breach = ((a.max_slop is not None and w.get("score", 0) > a.max_slop)
              or any((r.get("band", r.get("tier")) in ("High AI slop", "Severe AI slop",
                                                       "Heavy", "Failing"))
                     for r in scored))
    return 2 if breach else 0



if __name__ == "__main__":
    sys.exit(main())
