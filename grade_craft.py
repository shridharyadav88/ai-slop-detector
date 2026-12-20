#!/usr/bin/env python3
"""CRFT v1 — deterministic craft/a11y scorer. Static HTML+CSS analysis, stdlib only, zero tokens.

Usage: python3 grade_craft.py INPUT [--out DIR]
  INPUT: local .html file or http(s) URL. Writes <slug>-craft.json + <slug>-craft.md.

Reports triggered checks with upstream weights (slop-detect craft.ts v2026.11, MIT).
Tiers are trigger-count (OURS convention, stated in every report): 0 Clean / 1-2 Needs work / 3+ Failing.
Renderer-dependent checks (mobile_reflow_failure, form_no_failure_feedback) report unknown and never
score — static analysis cannot measure layout or probe behavior. reduced_motion_ignored is review-only.
"""
import argparse, json, os, re, sys
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import grade_design as WV

VERSION = "crft-1"

def _direct_text(n):
    return "".join(n.text).strip()

def _focusables(ctx):
    out = []
    for n in ctx["nodes"]:
        if n.tag in ("a","button","input","select","textarea") or "tabindex" in n.attrs:
            if n.tag == "a" and not n.attrs.get("href"): continue
            if n.attrs.get("disabled") is not None or n.attrs.get("tabindex") == "-1": continue
            t = WV.subtree_text(n) if n.tag not in ("input",) else n.attrs.get("value", n.attrs.get("placeholder",""))
            out.append(n)
            if len(out) >= 15: break
    return out

def k_gray_on_color(C):
    ctx = C["ctx"]; ev = []
    for n in ctx["nodes"]:
        if n.tag not in ("p","span","div","li","a","small","label","h1","h2","h3","h4","h5","h6","td","th"): continue
        if len(_direct_text(n)) < 3: continue
        fg = WV.first_color(ctx["sheet"].computed(n,"color") or "")
        if not fg: continue
        spread = max(fg)-min(fg)
        import colorsys as _c
        h,l,s = _c.rgb_to_hls(*(c/255 for c in fg))
        if spread >= 25 or l < 0.25 or l > 0.78: continue
        bg = None; a = n
        while a is not None and a.tag != "root":
            v = ctx["sheet"].computed(a,"background") or ctx["sheet"].computed(a,"background-color") or ""
            c = WV.first_color(v)
            if c and "transparent" not in v and "rgba" not in v.replace(" ","").lower().rstrip(")"): bg = c; break
            if c and not re.search(r"rgba?\([^)]*,\s*0(\.0*)?\s*\)", v): bg = c; break
            a = a.parent
        if not bg: continue
        bg_hls = _c.rgb_to_hls(*[c2/255 for c2 in bg])
        if max(bg)-min(bg) < 30 or bg_hls[2] < 0.2: continue
        ev.append(f"<{n.tag}> '{_direct_text(n)[:40]}'")
        if len(ev) >= 3: break
    if len(ev) >= 3: return True, ev
    return False, []

def k_wide_body_tracking(C):
    ctx = C["ctx"]; ev = []
    for n in ctx["nodes"]:
        if n.tag not in ("p","li","blockquote","dd"): continue
        t = WV.subtree_text(n).strip()
        if len(t) < 60: continue
        if (ctx["sheet"].computed(n,"text-transform") or "").lower() == "uppercase": continue
        if t == t.upper() and re.search(r"[A-Z]", t): continue
        fs = WV.resolve_px(ctx["sheet"].computed(n,"font-size"), n, ctx["sheet"]) or 16
        if fs > 22: continue
        ls = (ctx["sheet"].computed(n,"letter-spacing") or "").strip()
        em = None
        if ls.endswith("em"):
            try: em = float(ls[:-2])
            except ValueError: em = None
        elif ls.endswith("px"):
            try: em = float(ls[:-2])/fs
            except ValueError: em = None
        if em and em > 0.05:
            ev.append(f"<{n.tag}> tracking {ls} @ {fs:.0f}px")
            if len(ev) >= 2: break
    if len(ev) >= 2: return True, ev
    return False, []

def _viewport_content(ctx):
    for n in ctx["nodes"]:
        if n.tag == "meta" and n.attrs.get("name","").lower() == "viewport":
            return n.attrs.get("content","")
    return None

def k_viewport_meta_missing(C):
    content = _viewport_content(C["ctx"])
    if content is None or not re.search(r"width\s*=\s*device-width", content, re.I):
        if content is None: return True, ["missing <meta viewport width=device-width>"]
        return True, [f"viewport present without device-width: {content[:60]}"]
    return False, []

def k_zoom_disabled(C):
    content = _viewport_content(C["ctx"]) or ""
    if not content: return False, []
    no = bool(re.search(r"user-scalable\s*=\s*(?:no|0)\b", content, re.I))
    m = re.search(r"maximum-scale\s*=\s*([0-9]+(?:\.[0-9]+)?)", content, re.I)
    mx = float(m.group(1)) if m else None
    if no or (mx is not None and mx < 2):
        return True, [f"viewport disables zoom: {content[:80]}"]
    return False, []

def k_focus_indicator_missing(C):
    ctx = C["ctx"]
    suppress, ring = [], []
    for sel, props in ctx["rules"]:
        blob = " ".join(f"{k}:{v}" for k, v in props.items())
        if re.search(r":focus(?:-visible)?::(?:after|before)", sel, re.I) and re.search(r"outline|box-shadow|border", blob, re.I):
            ring.append(sel)
        if re.search(r":focus\b", sel) and re.search(r"outline\s*:\s*(?:none|0(?:px)?)\b", blob, re.I) and not re.search(r"box-shadow|border-color|ring", blob, re.I):
            suppress.append(sel)
    focs = _focusables(ctx)
    if not focs: return False, []
    missing = 0; first5 = 0
    for i, el in enumerate(focs):
        base_hit = any(WV.match_selector(s.replace(":focus-visible","").replace(":focus",""), el)[0] for s in suppress)
        has_ring = any(WV.match_selector(s.replace(":focus-visible","").replace(":focus","").replace("::after","").replace("::before",""), el)[0] for s in ring)
        cls = el.attrs.get("class","")
        tailwind_off = bool(re.search(r"\bfocus:outline-none\b", cls)) and not re.search(r"focus(?:-visible)?(?::ring|:border|:after:ring)\b", cls)
        inline_off = (el.attrs.get("style","") and "outline" in el.attrs.get("style","") and "none" in el.attrs.get("style",""))
        if (base_hit or tailwind_off or inline_off) and not has_ring:
            missing += 1
            if i < 5: first5 += 1
    ratio = missing/max(1, len(focs))
    if first5 >= 1 or (len(focs) >= 2 and ratio >= 0.5):
        return True, [f"{missing}/{len(focs)} focusables suppress outline without ring"]
    return False, []

def k_content_stuck_hidden(C):
    ctx = C["ctx"]; ev = []
    skip_rx = re.compile(r"details|toast|dialog|tooltip|alert|status|toast", re.I)
    for n in ctx["nodes"]:
        if n.tag not in ("p","h1","h2","h3","h4","li","section","article","div"): continue
        a = n
        skip = False
        while a is not None and a.tag != "root":
            if a.tag == "details" and "open" not in a.attrs: skip = True; break
            if a.attrs.get("hidden") is not None or a.attrs.get("aria-hidden") == "true": skip = True; break
            if skip_rx.search(" ".join(a.classes)): skip = True; break
            a = a.parent
        if skip: continue
        if len(_direct_text(n).split()) < 3: continue
        op = (ctx["sheet"].computed(n,"opacity") or "1").strip()
        try: opv = float(op)
        except ValueError: opv = 1.0
        vis = (ctx["sheet"].computed(n,"visibility") or "visible").strip()
        if opv <= 0.01 or vis == "hidden":
            ev.append(f"<{n.tag}> '{_direct_text(n)[:60]}'")
            if len(ev) >= 1: break
    if ev: return True, ev
    return False, []

def k_dead_cta_controls(C):
    ctx = C["ctx"]; dead, total, hero_dead = [], 0, False
    for n in ctx["nodes"]:
        if n.tag not in ("a","button") and n.attrs.get("role") != "button": continue
        if n.attrs.get("disabled") is not None or n.attrs.get("aria-disabled") == "true": continue
        t = WV.subtree_text(n).strip()
        if not t or len(t) > 50 or re.search(r"delete|remove|logout|sign out", t, re.I): continue
        href = (n.attrs.get("href") or "").strip() if n.tag == "a" else "btn"
        if re.match(r"^(?:mailto:|tel:|javascript:(?!void\(0\)|;))", href, re.I): continue
        if "download" in n.attrs: continue
        if len(dead) + total >= 12: break
        total += 1
        placeholder = n.tag == "a" and href in ("", "#") or re.match(r"^javascript:\s*(?:void\(0\)|;)?$", href or "", re.I)
        interactive = any(k in n.attrs for k in ("onclick","aria-controls","aria-expanded","aria-haspopup","data-state"))
        if n.tag == "a" and placeholder and not interactive:
            in_hero = False; a = n
            while a is not None and a.tag != "root":
                if a.tag in ("header",) or "hero" in " ".join(a.classes).lower(): in_hero = True; break
                a = a.parent
            dead.append(t[:40])
            if in_hero: hero_dead = True
    ratio = len(dead)/max(1, total)
    if hero_dead or (total and ratio >= 0.3):
        return True, dead[:5] + ([f"hero CTA dead"] if hero_dead else [])
    return False, []

def k_reduced_motion_ignored(C):
    ctx = C["ctx"]
    if "prefers-reduced-motion" in ctx["css"]:
        return False, ["media query present"]
    inf = 0
    for name, body in ctx["keyframes"].items():
        if "infinite" in ctx["css"][max(0,ctx["css"].find(name)-200):ctx["css"].find(name)] or re.search(r"animation[^;]*infinite", ctx["css"]):
            inf += 1
    if re.search(r"animation[^;]*infinite", ctx["css"]): inf = max(inf, 1)
    if inf: return True, ["infinite animation, no reduced-motion guard (review, 0 pts)"]
    return False, []

GENERIC_LABELS = {'learn more','read more','click here','more','here','get started','submit','go',
'link','button','details','view more','see more'}
BAD_ALTS = {'image','photo','picture','graphic','icon','logo','hero','hero image','banner','screenshot',
'placeholder','untitled','img','pic','avatar','thumbnail'}

def k_generic_control_labels(C):
    ctx = C["ctx"]; hits, alts = [], []
    for n in ctx["nodes"]:
        if n.tag == "img":
            alt = (n.attrs.get("alt") or "").strip()
            if not alt: continue
            src = (n.attrs.get("src") or "").split("?")[0].split("/")[-1]
            if alt.lower() in BAD_ALTS or (src and alt.lower() == src.lower()) or re.search(r"\.(png|jpe?g|webp|gif|svg|avif)$", alt, re.I):
                alts.append(alt[:40])
        elif n.tag in ("a","button") or n.attrs.get("role") == "button":
            name = (n.attrs.get("aria-label") or WV.subtree_text(n)).strip().lower()
            if name in GENERIC_LABELS:
                hits.append(f"{name} -> {(n.attrs.get('href') or n.tag)[:40]}")
    targets = len({h.split(" -> ")[1] for h in hits})
    if (len(hits) >= 3 and targets >= 2) or alts:
        return True, (hits[:5] + [f"alt: {a}" for a in alts[:3]])
    return False, []

def k_form_no_failure_feedback(C):
    has_form = any(n.tag == "form" for n in C["ctx"]["nodes"])
    if not has_form: return False, ["no form on page (n/a)"]
    return False, ["form present — behavior needs interaction (unknown, never scored)"]

def k_mobile_reflow_failure(C):
    return False, ["needs narrow-viewport rendering (unknown, never scored)"]

PATTERNS = [
    ("gray_on_color",10,"Grey text on saturated background",k_gray_on_color,True),
    ("wide_body_tracking",8,"Wide body tracking",k_wide_body_tracking,True),
    ("viewport_meta_missing",15,"Missing device-width viewport",k_viewport_meta_missing,True),
    ("zoom_disabled",15,"Pinch-zoom disabled",k_zoom_disabled,True),
    ("mobile_reflow_failure",0,"Mobile reflow (needs render)",k_mobile_reflow_failure,False),
    ("focus_indicator_missing",12,"Missing focus indicator",k_focus_indicator_missing,True),
    ("content_stuck_hidden",10,"Content stuck hidden",k_content_stuck_hidden,True),
    ("dead_cta_controls",10,"Dead CTA controls",k_dead_cta_controls,True),
    ("reduced_motion_ignored",0,"Reduced-motion ignored (review)",k_reduced_motion_ignored,False),
    ("generic_control_labels",10,"Generic control labels",k_generic_control_labels,True),
    ("form_no_failure_feedback",0,"Form feedback (needs interaction)",k_form_no_failure_feedback,False),
]
PAT_FN = {pid: fn for pid, _, _, fn, _ in PATTERNS}

FIX = {
    "gray_on_color": "Set body text to near-black/white; reserve saturated backgrounds for large display type.",
    "wide_body_tracking": "Reset body letter-spacing to normal; tracking belongs on short labels only.",
    "viewport_meta_missing": 'Add <meta name="viewport" content="width=device-width, initial-scale=1">.',
    "zoom_disabled": "Remove maximum-scale/user-scalable=no; never disable pinch zoom.",
    "focus_indicator_missing": "Restore :focus-visible outlines; style the ring, don't delete it.",
    "content_stuck_hidden": "Remove the opacity:0/visibility:hidden or gate it behind IntersectionObserver with a no-JS fallback.",
    "dead_cta_controls": "Point every CTA at a real destination or wire its handler; delete href='#' stubs.",
    "generic_control_labels": "Name controls by outcome ('Download the report'), write real alt text.",
}

def tier_of(triggers):
    if triggers == 0: return "Clean"
    if triggers <= 2: return "Needs work"
    return "Failing"

UNKNOWN = {pid for pid, _, _, _, sc in PATTERNS if not sc}


def _pub(res):
    # JSON shows issues only: clean (0) and unscorable (renderer-dependent,
    # never scored) entries are omitted from ratings/evidence.
    r = dict(res)
    ratings = r.get("ratings", {})
    r["ratings"] = {k: v for k, v in ratings.items()
                    if v != 0 and k not in UNKNOWN}
    ev = r.get("evidence", {})
    r["evidence"] = {k: v for k, v in ev.items() if k in r["ratings"]}
    return r


def score_page(inp):
    raw, base, css_text, sk, fd = WV.load_input(inp)
    ctx = WV.build_ctx(raw, base, css_text)
    words = len(re.findall(r"[A-Za-z']+", WV.subtree_text(ctx["root"])))
    if words < 30:
        return {"input": inp, "status": "not_scored", "reason": f"only {words} visible words (thin page)", "craft": None}
    C = {"ctx": ctx}
    ratings, evidence, scored_triggers = {}, {}, 0
    for pid, wt, _name, _fn, scorable in PATTERNS:
        try: hit, ev = PAT_FN[pid](C)
        except Exception as e: hit, ev = False, [f"check error (counted as miss): {e}"]
        ratings[pid] = 1 if hit else 0
        if hit or ev:
            evidence[pid] = ev[:5]
            if hit and wt > 0: scored_triggers += 1
    points = sum(wt for pid, wt, _, _, _ in PATTERNS if ratings.get(pid) == 1)
    return {"input": inp, "status": "scored", "craft": points, "triggers": scored_triggers,
        "tier": tier_of(scored_triggers),
        "method": "static HTML+CSS, stdlib only, no rendering; check IDs + weights verbatim slop-detect craft.ts v2026.11; tiers are OURS trigger-count convention",
        "credits": "check table + weights: ravidsrk/slop-detect (MIT)",
        "ratings": ratings, "evidence": evidence,
        "stats": {"nodes": len(ctx["nodes"]), "css_rules": len(ctx["rules"]),
                  "stylesheets_linked": fd, "stylesheets_skipped": sk}}

def slug(inp):
    s = re.sub(r"^https?://", "", inp).lower()
    return (re.sub(r"[^a-z0-9]+", "-", s).strip("-") or "page")[:60]

def main():
    ap = argparse.ArgumentParser(description="CRFT v1 craft/a11y scorer")
    ap.add_argument("input"); ap.add_argument("--out", default=".")
    ap.add_argument("--max-slop", type=float, default=None,
                    help="CI gate: exit 2 when craft points exceed N (higher = worse)")
    a = ap.parse_args()
    try: res = score_page(a.input)
    except FileNotFoundError:
        res = {"input": a.input, "status": "not_scored", "reason": "file not found", "craft": None}
    except IsADirectoryError:
        res = {"input": a.input, "status": "not_scored", "reason": "is a directory, not a file", "craft": None}
    except Exception as e:
        res = {"input": a.input, "status": "not_scored", "reason": f"{type(e).__name__}: {e}", "craft": None}
    os.makedirs(a.out, exist_ok=True)
    jp = os.path.join(a.out, slug(a.input) + "-craft.json")
    with open(jp, "w") as f: json.dump(_pub(res), f, indent=2)
    if res.get("status") != "scored":
        mp = os.path.join(a.out, slug(a.input) + "-craft.md")
        with open(mp, "w") as f: f.write(f"# CRFT: {a.input}\n\n**{res['status']}** — {res.get('reason','')}\n")
        print(json.dumps({"status": res["status"], "reason": res.get("reason")}))
        return
    rows = [(pid, wt, name) for pid, wt, name, _, _ in PATTERNS if res["ratings"].get(pid) == 1]
    rows.sort(key=lambda r: -r[1])
    L = [f"# Craft {res['craft']}pts — {res['tier']} ({a.input})",
         "_(axis: Craft, machine key `craft`)_", "",
         f"*{res['method']}*", f"Scored triggers: {res['triggers']} | Nodes: {res['stats']['nodes']} | rules: {res['stats']['css_rules']}", "",
         "## Fix first (worst first)"]
    for pid, wt, name in rows:
        if wt == 0: continue
        L.append(f"- **{name}** (+{wt}): {FIX.get(pid,'')} Evidence: " + "; ".join(res["evidence"].get(pid, [])))
    L += ["", "## Watch list (0 pts, review-only)"]
    rev = [(pid, name) for pid, wt, name in rows if wt == 0]
    seen = {pid for pid, _ in rev}
    for pid, wt, name, _, _ in PATTERNS:
        if pid not in seen and pid not in UNKNOWN and res["ratings"].get(pid) == 0 and res["evidence"].get(pid):
            rev.append((pid, name))
    L += [f"- {name}: " + "; ".join(res["evidence"].get(pid, [])) for pid, name in rev] or ["- none"]
    L += ["", "## Coverage notes",
        "- mobile_reflow_failure + form_no_failure_feedback need a renderer / interaction; reported unknown, never scored.",
        "- reduced_motion_ignored is review-only upstream.",
        "- Tiers count scored triggers (OURS): 0 Clean / 1-2 Needs work / 3+ Failing."]
    with open(os.path.join(a.out, slug(a.input) + "-craft.md"), "w") as f: f.write("\n".join(L) + "\n")
    print(json.dumps({"craft": res["craft"], "tier": res["tier"], "json": jp}))
    if a.max_slop is not None and (res.get("craft") or 0) > a.max_slop: return 2
    return 0

if __name__ == "__main__":
    import sys; sys.exit(main())