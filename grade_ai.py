#!/usr/bin/env python3
"""WASS hybrid v2: code scores what it can count, one AI seat judges what needs
understanding. Council fixes R1: full schema validation (incl. cache reads),
<30-word guard -> not_scored, worst-first report with fix lines, versioned cache
key, --no-cache skips writes, per-call token/cost logging, headings/meta to seat.
Math stays in code. Usage: grade ai INPUT [--out DIR]"""
# Seats shell out to user-installed CLIs by design; all calls are argv lists with shell=False.
import argparse, hashlib, json, os, re, subprocess, sys  # nosec B404

import grade_content

AI_DIMS = ["accuracy", "expertise", "research", "authorship"]
CODE_DIMS = [k for k in grade_content.WEIGHTS if k not in AI_DIMS]
CACHE = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".grade_content-cache")
DEFAULT_MODEL = "haiku"
TEXT_CAP, LINK_CAP = 8000, 60
MIN_WORDS = 30
PROMPT = """Extract checkable facts from ONE web page. Score nothing. Return ONLY JSON.
Rules: quote the page EXACTLY (character-for-character substrings) — never invent quotes, numbers, names, or links. No browsing happened: where you cannot verify something, say so in the note field, do not guess.
{"accuracy":{"precise_claims":[{"quote":"exact page substring carrying a specific number, date, study, statistic, or superlative","kind":"number|date|study|statistic|superlative|quotation","verdict":"plausible|dubious|fabricated-looking","note":"why, in a few words"}],"contradictions":[{"quote_a":"...","quote_b":"...","note":"..."}]},"expertise":{"markers":[{"quote":"exact page substring showing first-hand experience","kind":"measurement|failure|tradeoff|process|deployment|credential"}]},"research":{"assessments":[{"url":"exact URL copied from LINKS below","real":true,"relevant":true,"supports_claims":true,"note":"..."}]},"authorship":{"name":"exact author name from the page, or null","bio_present":true,"date_present":true,"credential":"exact credential text from the page, or null"}}
For research assessments: supports_claims may be null when support genuinely cannot be told offline — do not guess; null counts as half-support in scoring.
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
        # Security note (B603/B607): argv list, shell=False; page text travels
        # as one argv element (data, never code); model is a fixed CLI flag value.
        p = subprocess.run(["claude", "-p", "--model", model, "--max-turns", "1",  # nosec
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
        # Security note (B603/B607): argv list, shell=False; page text travels
        # as one argv element (data, never code); model is a fixed CLI flag value.
        p = subprocess.run(["cursor-agent", "-p", "--force", "--model", model, prompt],  # nosec
                           capture_output=True, text=True, timeout=280)
    except OSError as e:
        raise SeatFail("fallback launch failed (cursor-agent missing?): " + str(e)[:150])
    except subprocess.SubprocessError as e:
        raise SeatFail("fallback call failed: " + str(e)[:150])
    if p.returncode != 0:
        raise SeatFail("fallback seat failed: " + (p.stderr or p.stdout)[:150])
    return p.stdout, {}, None, None


PROMPT_SHA = hashlib.sha256(PROMPT.encode()).hexdigest()[:12]


def _clip(s, n=300):
    s = s.strip()
    return s if len(s) <= n else s[:n].rsplit(" ", 1)[0] + " …"


def validate(v):
    """Validate an extraction seat response. Returns cleaned extraction or raises SeatFail."""
    if not isinstance(v, dict):
        raise SeatFail("seat JSON not a dict")
    for k in AI_DIMS:
        if k not in v or not isinstance(v[k], dict):
            raise SeatFail("seat JSON missing dim " + k)
    out = {}
    acc = v["accuracy"]
    claims = acc.get("precise_claims")
    contra = acc.get("contradictions")
    if not isinstance(claims, list) or not isinstance(contra, list):
        raise SeatFail("accuracy must carry precise_claims[] + contradictions[]")
    clean_claims = []
    for i, c in enumerate(claims):
        if not isinstance(c, dict):
            raise SeatFail("accuracy claim %d not a dict" % i)
        q = c.get("quote")
        if not isinstance(q, str) or not q.strip():
            raise SeatFail("accuracy claim %d bad quote" % i)
        if c.get("kind") not in ("number", "date", "study", "statistic", "superlative", "quotation"):
            raise SeatFail("accuracy claim %d bad kind" % i)
        if c.get("verdict") not in ("plausible", "dubious", "fabricated-looking"):
            raise SeatFail("accuracy claim %d bad verdict" % i)
        clean_claims.append({"quote": q.strip()[:600], "kind": c["kind"],
                             "verdict": c["verdict"], "note": _clip(str(c.get("note", "")))})
    clean_contra = []
    for i, c in enumerate(contra):
        if not isinstance(c, dict):
            raise SeatFail("contradiction %d not a dict" % i)
        for f in ("quote_a", "quote_b", "note"):
            if not isinstance(c.get(f), str) or not c[f].strip():
                raise SeatFail("contradiction %d bad %s" % (i, f))
        clean_contra.append({"quote_a": c["quote_a"].strip()[:600],
                             "quote_b": c["quote_b"].strip()[:600], "note": _clip(c["note"])})
    out["accuracy"] = {"precise_claims": clean_claims, "contradictions": clean_contra}
    markers = v["expertise"].get("markers")
    if not isinstance(markers, list):
        raise SeatFail("expertise must carry markers[]")
    clean_markers = []
    for i, m in enumerate(markers):
        if not isinstance(m, dict):
            raise SeatFail("marker %d not a dict" % i)
        q = m.get("quote")
        if not isinstance(q, str) or not q.strip():
            raise SeatFail("marker %d bad quote" % i)
        if m.get("kind") not in ("measurement", "failure", "tradeoff", "process",
                                 "deployment", "credential"):
            raise SeatFail("marker %d bad kind" % i)
        clean_markers.append({"quote": q.strip()[:600], "kind": m["kind"]})
    out["expertise"] = {"markers": clean_markers}
    assess = v["research"].get("assessments")
    if not isinstance(assess, list):
        raise SeatFail("research must carry assessments[]")
    clean_assess = []
    for i, a in enumerate(assess):
        if not isinstance(a, dict):
            raise SeatFail("assessment %d not a dict" % i)
        if not isinstance(a.get("url"), str) or not a["url"].strip():
            raise SeatFail("assessment %d bad url" % i)
        for f in ("real", "relevant"):
            if not isinstance(a.get(f), bool):
                raise SeatFail("assessment %d bad %s (must be true/false)" % (i, f))
        sup = a.get("supports_claims")
        if not (sup is True or sup is False or sup is None):
            raise SeatFail("assessment %d bad supports_claims (must be true/false/null)" % i)
        clean_assess.append({"url": a["url"].strip()[:300], "real": a["real"],
                             "relevant": a["relevant"], "supports_claims": a["supports_claims"],
                             "note": _clip(str(a.get("note", "")))})
    out["research"] = {"assessments": clean_assess}
    au = v["authorship"]
    name, cred = au.get("name"), au.get("credential")
    if name is not None and (not isinstance(name, str) or not name.strip()):
        raise SeatFail("authorship bad name (must be exact text or null)")
    if cred is not None and (not isinstance(cred, str) or not cred.strip()):
        raise SeatFail("authorship bad credential (must be exact text or null)")
    for f in ("bio_present", "date_present"):
        if not isinstance(au.get(f), bool):
            raise SeatFail("authorship bad %s (must be true/false)" % f)
    out["authorship"] = {"name": name.strip()[:200] if name else None,
                         "bio_present": au["bio_present"], "date_present": au["date_present"],
                         "credential": cred.strip()[:300] if cred else None}
    return out


def _grounded(q, normtext):
    nq = "".join(ch for ch in q.lower() if ch.isalnum() or ch == " ")
    return bool(nq) and nq in normtext


def score_extraction(X, model, text="", links=(), extra=""):
    """Deterministic 0-5 ratings from a validated extraction. Every threshold lives here, in code.
    Quotes/URLs not found in the page are dropped and counted (fabrication firewall).
    Grounding corpus = page text + extra (title/headings/meta author), so real bylines survive."""
    normtext = "".join(ch for ch in (text + " " + extra).lower() if ch.isalnum() or ch == " ")
    linkset = set(links)
    tag = "knowledge-cutoff, no live verification (seat %s extracts, code scores)" % model
    E = {}
    raw_claims = X["accuracy"]["precise_claims"]
    claims = [c for c in raw_claims if _grounded(c["quote"], normtext)]
    dropped_q = len(raw_claims) - len(claims)
    grounded_contra = []
    for c in X["accuracy"]["contradictions"]:
        if _grounded(c["quote_a"], normtext) and _grounded(c["quote_b"], normtext):
            grounded_contra.append(c)
        else:
            dropped_q += 1
    contra = grounded_contra
    f = sum(1 for c in claims if c["verdict"] == "fabricated-looking")
    d = sum(1 for c in claims if c["verdict"] == "dubious")
    s = 2 * f + d + 2 * min(len(contra), 2)
    if not claims and not contra:
        r = 0
    else:
        r = 0 if s == 0 else 1 if s <= 1 else 2 if s <= 2 else 3 if s <= 4 else 4 if s <= 6 else 5
    lines = ["INTRA-CLAIM audit: %d precise claims (%d fabricated-looking, %d dubious, %d contradictions)"
             % (len(claims), f, d, len(contra))]
    if dropped_q:
        lines.append("%d ungrounded quotes dropped (not found in page text)" % dropped_q)
    for c in claims:
        if c["verdict"] != "plausible":
            lines.append("[%s] '%s' — %s" % (c["verdict"], c["quote"][:160], c["note"][:120]))
    for c in contra:
        lines.append("[contradiction] '%s' vs '%s' — %s"
                     % (c["quote_a"][:120], c["quote_b"][:120], c["note"][:120]))
    lines.append(tag)
    E["accuracy"] = (r, lines)
    raw_markers = X["expertise"]["markers"]
    markers = [m for m in raw_markers if _grounded(m["quote"], normtext)]
    dropped_m = len(raw_markers) - len(markers)
    kinds = {m["kind"] for m in markers}
    ft = bool(kinds & {"failure", "tradeoff"})
    m = len(markers)
    if m == 0:
        r = 5
    elif m == 1:
        r = 4
    elif m == 2:
        r = 3
    elif ft and len(kinds) >= 4 and m >= 5:
        r = 0
    elif ft and len(kinds) >= 2:
        r = 1
    else:
        r = 2
    lines = ["%d experience markers (%s)" % (m, ", ".join(sorted(kinds)) or "none")]
    if dropped_m:
        lines.append("%d ungrounded quotes dropped (not found in page text)" % dropped_m)
    for mm in markers[:4]:
        lines.append("[%s] '%s'" % (mm["kind"], mm["quote"][:160]))
    lines.append(tag)
    E["expertise"] = (r, lines)
    raw_a = X["research"]["assessments"]
    a = [x for x in raw_a if x["url"] in linkset]
    dropped_u = len(raw_a) - len(a)
    if not a:
        stmt = (("seat assessed none of %d page links" % len(links)) if links
                else "no links on page — no evidence base")
        E["research"] = (4, [stmt, tag])
    else:
        sup = sum(1 for x in a if x["supports_claims"] is True)
        unk = sum(1 for x in a if x["supports_claims"] is None)
        fake = sum(1 for x in a if not x["real"])
        r = min(5, round((1 - (sup + 0.5 * unk) / len(a)) * 4) + min(fake, 2))
        lines = ["%d/%d assessed links support claims (%d unknown); %d look unreal" % (sup, len(a), unk, fake)]
        if dropped_u:
            lines.append("%d assessments dropped (URL not on page)" % dropped_u)
        for x in a:
            if not x["real"] or x["supports_claims"] is not True:
                lbl = "unreal" if not x["real"] else ("unknown" if x["supports_claims"] is None else "unsupporting")
                lines.append("[%s] %s — %s" % (lbl, x["url"][:100], x["note"][:120]))
        lines.append(tag)
        E["research"] = (r, lines)
    au = X["authorship"]
    cred, cred_note = au["credential"], ""
    if cred and not _grounded(cred, normtext):
        cred, cred_note = None, " (credential not found in page text — dropped)"
    name = au["name"]
    name_note = ""
    if name and not _grounded(name, normtext):
        name_note = " (name not found in page text — treated as unverified)"
    r = max(0, 5 - (2 if name else 0) - (1 if au["bio_present"] else 0)
            - (1 if au["date_present"] else 0) - (1 if cred else 0))
    desc = "name %s, bio %s, date %s, credential %s" % (
        "'%s'%s" % (name[:60], name_note) if name else "none",
        "yes" if au["bio_present"] else "no", "yes" if au["date_present"] else "no",
        "'%s'%s" % (cred[:60], cred_note) if cred else "none")
    E["authorship"] = (r, [desc, tag])
    return E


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
            raw_cached = json.load(open(cp))
            v = validate(raw_cached)
            for k in ("_model", "_seat", "_fallback_from"):
                if k in raw_cached:
                    v[k] = raw_cached[k]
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


def score_page(inp, model, use_cache, fallback_model="gemini-4-neon-medium", _pre=None):
    """Score one page. Returns (res_dict, report_lines, slug). Raises WassInputError.
    _pre=(d, url, slug) skips loading+parsing (the sampler already parsed)."""
    if _pre is None:
        if re.match(r"https?://", inp):
            url = inp
            try:
                raw, is_html = grade_content.load(inp)
            except Exception as e:
                raise WassInputError("fetch failed for %s (%s)" % (inp, str(e)[:120]))
        else:
            url = ""
            if not os.path.isfile(inp):
                raise WassInputError("not a readable file: " + inp)
            try:
                raw, is_html = grade_content.load(inp)
            except OSError as e:
                raise WassInputError("cannot read %s (%s)" % (inp, str(e)[:120]))
        slug = grade_content.slugify(inp)
        d = grade_content.parse(raw, is_html, slug)
        d["host"] = grade_content.host_of(inp)
    else:
        d, url, slug = _pre
    words = len(grade_content.toks(d["text"]))
    R, ev = grade_content.score(d)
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
            E = score_extraction(J, J.get("_model", model), d["text"], d["links"],
                                 " ".join([d["title"]] + d["heads"] + [d["author"]]))
            for k in AI_DIMS:
                R[k], ev[k] = E[k]
        except SeatFail as e:
            status = "scored:code_fallback"
            seat_info = {"model": model, "failed": str(e)[:200]}
            for k in AI_DIMS:
                ev[k] = ["AI seat FAILED (%s), code fallback: " % str(e)[:120]] + ev[k]
    wpts = {k: round(grade_content.WEIGHTS[k] * v / 5, 2) for k, v in R.items()}
    total = round(sum(wpts.values()), 2) if not status.startswith("not_scored") else None
    res = {"input": inp, "status": status,
           "grade_content": total, "band": grade_content.band(total) if total is not None else "not scored",
           "mode": "hybrid-v2", "code_dims": CODE_DIMS, "ai_dims": AI_DIMS,
           "seat": seat_info, "prompt_sha": PROMPT_SHA,
           "ratings": R, "weighted_points": wpts, "evidence": ev,
           "stats": {"words": words, "links": len(d["links"])}}
    order = sorted(grade_content.WEIGHTS, key=lambda k: -wpts[k])  # worst-first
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
             "\n**Score %.1f/100 — %s** (seat: %s)\n" % (total, grade_content.band(total), seat_label)]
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
                k, grade_content.WEIGHTS[k], R[k], wpts[k], seat_col))
    L.append("\n## Evidence")
    for k in order:
        L.append("\n### %s (%d/5)" % (k, R[k]))
        L += ["- " + e for e in ev[k]]
    return res, L, slug


def main():
    ap = argparse.ArgumentParser(description="WASS hybrid: code counts, one AI seat judges (offline, cached)")
    ap.add_argument("input", help="local file or http(s) URL of the page to score")
    ap.add_argument("--out", default=".", help="output dir for .hybrid.json + .hybrid.md")
    ap.add_argument("--model", default=DEFAULT_MODEL, help="primary judge seat model on claude CLI (default: haiku; shootout-verified at parity with sonnet for a fraction of the cost)")
    ap.add_argument("--fallback-model", default="gemini-4-neon-medium", help="fallback LLM seat via cursor-agent when primary fails; empty string disables")
    ap.add_argument("--no-cache", action="store_true", help="fresh seat call; skips cache read AND write")
    a = ap.parse_args()
    try:
        res, L, slug = score_page(a.input, a.model, use_cache=not a.no_cache,
                                  fallback_model=a.fallback_model)
    except WassInputError as e:
        sys.exit("grade_content: " + str(e))
    try:
        os.makedirs(a.out, exist_ok=True)
    except OSError as e:
        sys.exit("grade_content: cannot write --out dir %s (%s)" % (a.out, str(e)[:120]))
    jp = os.path.join(a.out, slug + ".hybrid.json")
    mp = os.path.join(a.out, slug + ".hybrid.md")
    try:
        with open(jp, "w") as f:
            json.dump(res, f, indent=2)
        with open(mp, "w") as f:
            f.write("\n".join(L) + "\n")
    except OSError as e:
        sys.exit("grade_content: cannot write report (%s)" % str(e)[:150])
    print(json.dumps({"status": res["status"], "grade_content": res["grade_content"], "json": jp, "md": mp,
                      "seat": res["seat"]}))


if __name__ == "__main__":
    sys.exit(main())
