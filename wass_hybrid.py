#!/usr/bin/env python3
"""WASS hybrid v2: code scores what it can count, one AI seat judges what needs
understanding. Council fixes R1: full schema validation (incl. cache reads),
<30-word guard -> not_scored, worst-first report with fix lines, versioned cache
key, --no-cache skips writes, per-call token/cost logging, headings/meta to seat.
Math stays in code. Usage: python3 wass_hybrid.py INPUT [--out DIR]"""
import argparse, hashlib, json, os, re, subprocess, sys

import wass

AI_DIMS = ["accuracy", "expertise", "research", "authorship"]
CODE_DIMS = [k for k in wass.WEIGHTS if k not in AI_DIMS]
CACHE = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".wass-cache")
TEXT_CAP, LINK_CAP = 8000, 60
MIN_WORDS = 30
PROMPT = """Score ONE web page on 4 AI-slop dimensions, 0 (excellent) to 5 (severe slop).
No browsing happened: judge from the text below plus your own knowledge (knowledge
cutoff applies), and say where live verification would be needed. Quote the page.
- accuracy: are specific claims (numbers, dates, studies, superlatives) plausible and internally consistent? Penalize fabricated-looking stats, contradictions, hallucinated references.
- expertise: first-hand experience (concrete process detail, failures, trade-offs, measurements) or generic surface summary?
- research: do the linked sources look real, relevant, and capable of supporting the claims?
- authorship: credible named author with relevant credentials/bio and dates? (A domain/title name-match is only an identity hint, not proof.)
Return ONLY this JSON, nothing else: {"accuracy":{"r":0,"why":"...","conf":"high|med|low"},"expertise":{"r":0,"why":"...","conf":"high|med|low"},"research":{"r":0,"why":"...","conf":"high|med|low"},"authorship":{"r":0,"why":"...","conf":"high|med|low"}}
PAGE META:
%s
PAGE TEXT:
%s
LINKS:
%s"""
FIX = {
    "originality": "add original examples, data, or analysis instead of paraphrasing existing sources",
    "accuracy": "verify each number/date/study against a primary source, or remove it",
    "density": "cut filler intros and generic background; keep one idea per paragraph",
    "expertise": "add first-hand detail: measurements, failures, trade-offs",
    "research": "link primary sources that directly support each claim",
    "repetitiveness": "merge sections repeating the same point; vary headings",
    "generic_ai": "rewrite formulaic phrases in your own voice; ease off the em-dashes",
    "seo": "drop clickbait/affiliate-first pages; one page per real question",
    "authorship": "add a named byline with credentials, date, and bio",
    "editorial": "fix placeholders, doubled words, missing alt text, broken links"}


class SeatFail(Exception):
    pass


def _run_claude(prompt, model):
    try:
        p = subprocess.run(["claude", "-p", "--model", model, "--max-turns", "8",
                            "--output-format", "json", prompt],
                           capture_output=True, text=True, timeout=280)
    except OSError as e:
        raise SeatFail("seat launch failed (claude CLI missing?): " + str(e)[:150])
    except subprocess.SubprocessError as e:
        raise SeatFail("seat call failed: " + str(e)[:150])
    try:
        env = json.loads(p.stdout)
    except ValueError as e:
        raise SeatFail("seat envelope parse failed: " + str(e)[:150])
    if not isinstance(env, dict) or env.get("is_error"):
        raise SeatFail("seat envelope error: " + json.dumps(env)[:200])
    u = env.get("usage", {}) if isinstance(env.get("usage"), dict) else {}
    return env.get("result") or "", u, env.get("total_cost_usd"), env.get("num_turns")


def _run_cursor(prompt, model):
    try:
        p = subprocess.run(["cursor-agent", "-p", "--force", "--model", model, prompt],
                           capture_output=True, text=True, timeout=280)
    except OSError as e:
        raise SeatFail("fallback launch failed (cursor-agent missing?): " + str(e)[:150])
    except subprocess.SubprocessError as e:
        raise SeatFail("fallback call failed: " + str(e)[:150])
    if p.returncode != 0:
        raise SeatFail("fallback seat failed: " + (p.stderr or p.stdout)[:150])
    return p.stdout, {}, None, None


PROMPT_SHA = hashlib.sha256(PROMPT.encode()).hexdigest()[:12]


def validate(v):
    if not isinstance(v, dict):
        raise SeatFail("seat JSON not a dict")
    out = {}
    for k in AI_DIMS:
        s = v.get(k)
        if not isinstance(s, dict):
            raise SeatFail("seat JSON missing dim " + k)
        try:
            r = int(s.get("r"))
        except (TypeError, ValueError):
            raise SeatFail("seat JSON bad r for " + k)
        why, conf = s.get("why"), s.get("conf")
        if not isinstance(why, str) or not why.strip():
            raise SeatFail("seat JSON bad why for " + k)
        if conf not in ("high", "med", "low"):
            raise SeatFail("seat JSON bad conf for " + k)
        why = why.strip()
        if len(why) > 600:
            why = why[:600].rsplit(" ", 1)[0] + " …"
        out[k] = {"r": max(0, min(5, r)), "why": why, "conf": conf}
    return out


def judge(text, links, meta, model, fallback_model="", use_cache=True):
    key_body = json.dumps({"prompt_sha": PROMPT_SHA, "model": [model, fallback_model],
                           "trunc": [TEXT_CAP, LINK_CAP, 12], "text": text,
                           "links": links, "meta": meta}, sort_keys=True)
    key = hashlib.sha256(key_body.encode()).hexdigest()[:16]
    cp = os.path.join(CACHE, key + ".json")
    if use_cache:
        try:
            os.makedirs(CACHE, exist_ok=True)
        except OSError:
            pass  # cache unusable; scoring continues, nothing cached
    if use_cache and os.path.exists(cp):
        try:
            v = validate(json.load(open(cp)))
            v["_cached"] = True
            return v
        except (SeatFail, ValueError, OSError):
            pass  # corrupt cache entry -> fresh call, overwrite below
    meta_line = "title=%s | headings=%s | author=%s | url=%s" % (
        meta.get("title", ""), " / ".join(meta.get("headings", [])[:12]),
        meta.get("author", ""), meta.get("url", ""))
    pr = PROMPT % (meta_line, text[:TEXT_CAP], "\n".join(links[:LINK_CAP]))
    attempts = [("claude", model)] + ([("cursor", fallback_model)] if fallback_model else [])
    errors = []
    for transport, m in attempts:
        try:
            if transport == "claude":
                result, usage, cost, turns = _run_claude(pr, m)
            else:
                result, usage, cost, turns = _run_cursor(pr, m)
            mm = re.search(r"\{.*\}", result, re.S)
            if not mm:
                raise SeatFail("seat result no-JSON")
            v = validate(json.loads(mm.group(0)))
        except (SeatFail, ValueError, OSError, subprocess.SubprocessError) as e:
            errors.append("%s:%s: %s" % (transport, m, str(e)[:150]))
            continue
        v["_seat"] = {"transport": transport, "input_tokens": usage.get("input_tokens"),
                      "cache_creation_tokens": usage.get("cache_creation_input_tokens"),
                      "cache_read_tokens": usage.get("cache_read_input_tokens"),
                      "output_tokens": usage.get("output_tokens"),
                      "num_turns": turns, "cost_usd": cost}
        v["_model"] = "%s:%s" % (transport, m)
        if len(attempts) > 1 and (transport, m) != attempts[0]:
            v["_fallback_from"] = "%s:%s" % attempts[0]
        v["_cached"] = False
        if use_cache:
            try:
                with open(cp, "w") as f:
                    json.dump(v, f, indent=2)
            except OSError:
                pass  # cache is an optimization; a failed write must not fail the score
        return v
    raise SeatFail("all seats failed: " + " | ".join(errors)[:300])


class WassInputError(Exception):
    pass


def score_page(inp, model, use_cache, fallback_model="gemini-4-neon-medium"):
    """Score one page. Returns (res_dict, report_lines, slug). Raises WassInputError."""
    if re.match(r"https?://", inp):
        url = inp
        try:
            raw, is_html = wass.load(inp)
        except Exception as e:
            raise WassInputError("fetch failed for %s (%s)" % (inp, str(e)[:120]))
    else:
        url = ""
        if not os.path.isfile(inp):
            raise WassInputError("not a readable file: " + inp)
        try:
            raw, is_html = wass.load(inp)
        except OSError as e:
            raise WassInputError("cannot read %s (%s)" % (inp, str(e)[:120]))
    slug = wass.slugify(inp)
    d = wass.parse(raw, is_html, slug)
    d["host"] = wass.host_of(inp)
    words = len(wass.toks(d["text"]))
    R, ev = wass.score(d)
    meta = {"title": d["title"], "headings": d["heads"], "author": d["author"], "url": url}
    status, seat_info = "scored", {}
    if words < MIN_WORDS:
        status = "not_scored:only_%d_words" % words
    else:
        try:
            J = judge(d["text"], d["links"], meta, model, fallback_model=fallback_model,
                      use_cache=use_cache)
            seat_info = {"model": J.get("_model", model), "cached": J["_cached"],
                           "tokens": J.get("_seat"), "fallback_from": J.get("_fallback_from")}
            for k in AI_DIMS:
                R[k] = J[k]["r"]
                ev[k] = ["AI seat (%s, knowledge-cutoff, no live verification) [conf %s]: %s"
                         % (J.get("_model", model), J[k]["conf"], J[k]["why"])]
        except SeatFail as e:
            status = "scored:code_fallback"
            seat_info = {"model": model, "failed": str(e)[:200]}
            for k in AI_DIMS:
                ev[k] = ["AI seat FAILED (%s), code fallback: " % str(e)[:120]] + ev[k]
    wpts = {k: round(wass.WEIGHTS[k] * v / 5, 2) for k, v in R.items()}
    total = round(sum(wpts.values()), 2) if not status.startswith("not_scored") else None
    res = {"input": inp, "status": status,
           "wass": total, "band": wass.band(total) if total is not None else "not scored",
           "mode": "hybrid-v2", "code_dims": CODE_DIMS, "ai_dims": AI_DIMS,
           "seat": seat_info, "prompt_sha": PROMPT_SHA,
           "ratings": R, "weighted_points": wpts, "evidence": ev,
           "stats": {"words": words, "links": len(d["links"])}}
    order = sorted(wass.WEIGHTS, key=lambda k: -wpts[k])  # worst-first
    if total is None:
        L = ["# WASS hybrid report: %s" % inp,
             "\n**NOT SCORED — only %d words (min %d).**\n" % (words, MIN_WORDS),
             "Fix: feed a real page; this input has too little text to judge.\n"]
    else:
        failed = "failed" in seat_info
        seat_label = "code (fallback)" if failed else "%s%s%s" % (
            seat_info.get("model", model), ", cached" if seat_info.get("cached") else ", fresh",
            " (fallback from %s)" % seat_info["fallback_from"] if seat_info.get("fallback_from") else "")
        L = ["# WASS hybrid report: %s" % inp,
             "\n**Score %.1f/100 — %s** (seat: %s)\n" % (total, wass.band(total), seat_label)]
        if not failed:
            L.append("Seat saw %d of %d chars, %d of %d links, %d headings (prompt sha %s).\n" % (
                min(TEXT_CAP, len(d["text"])), len(d["text"]),
                min(LINK_CAP, len(d["links"])), len(d["links"]),
                min(12, len(d["heads"])), PROMPT_SHA))
        L.append("## Fix first (worst-first)")
        flagged = False
        for k in order:
            if R[k] >= 3:
                flagged = True
                sig = next((e for e in ev[k] if not e.startswith("AI seat FAILED")), ev[k][0])
                L.append("- %s (costs %.1f pts): %s — signal: %s" % (k, wpts[k], FIX[k], sig))
        if not flagged:
            L.append("- No dimension at 3+; nothing urgent (biggest single cost %.1f pts)." % max(wpts.values()))
        L += ["\n| Dimension | Wt | 0-5 | Pts | Seat |", "|---|---|---|---|---|"]
        fallback = (status == "scored:code_fallback")
        for k in order:
            seat_col = ("code (fallback)" if (fallback and k in AI_DIMS)
                        else "AI" if k in AI_DIMS else "code")
            L.append("| %s | %d | %d | %.1f | %s |" % (
                k, wass.WEIGHTS[k], R[k], wpts[k], seat_col))
    L.append("\n## Evidence")
    for k in order:
        L.append("\n### %s (%d/5)" % (k, R[k]))
        L += ["- " + e for e in ev[k]]
    return res, L, slug


def main():
    ap = argparse.ArgumentParser(description="WASS hybrid: code counts, one AI seat judges (offline, cached)")
    ap.add_argument("input", help="local file or http(s) URL of the page to score")
    ap.add_argument("--out", default=".", help="output dir for .hybrid.json + .hybrid.md")
    ap.add_argument("--model", default="sonnet", help="primary judge seat model on claude CLI (default: sonnet)")
    ap.add_argument("--fallback-model", default="gemini-4-neon-medium", help="fallback LLM seat via cursor-agent when primary fails; empty string disables")
    ap.add_argument("--no-cache", action="store_true", help="fresh seat call; skips cache read AND write")
    a = ap.parse_args()
    try:
        res, L, slug = score_page(a.input, a.model, use_cache=not a.no_cache,
                                  fallback_model=a.fallback_model)
    except WassInputError as e:
        sys.exit("wass: " + str(e))
    try:
        os.makedirs(a.out, exist_ok=True)
    except OSError as e:
        sys.exit("wass: cannot write --out dir %s (%s)" % (a.out, str(e)[:120]))
    jp = os.path.join(a.out, slug + ".hybrid.json")
    mp = os.path.join(a.out, slug + ".hybrid.md")
    try:
        with open(jp, "w") as f:
            json.dump(res, f, indent=2)
        with open(mp, "w") as f:
            f.write("\n".join(L) + "\n")
    except OSError as e:
        sys.exit("wass: cannot write report (%s)" % str(e)[:150])
    print(json.dumps({"status": res["status"], "wass": res["wass"], "json": jp, "md": mp,
                      "seat": res["seat"]}))


if __name__ == "__main__":
    sys.exit(main())
