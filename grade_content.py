#!/usr/bin/env python3
"""WASS v1 — deterministic single-page AI-slop scorer. Stdlib only, no LLM, no search.
Usage: python3 grade_content.py INPUT [--out DIR]   # INPUT = local file or http(s) URL
Writes <slug>.json + <slug>.md. Score math in code; heuristics output evidence.
Grill-locked 2026-12-03: single-page MVP, code-first, offline-only, Python CLI."""
import argparse, hashlib, html as ihtml, json, os, quopri, re, sys
from html.parser import HTMLParser
from urllib.request import Request, urlopen
from urllib.parse import urlsplit


_re_search = re.compile('boundary=\\s*\\"?([^\\"\\s;]+)', re.I)
_re_search_2 = re.compile('Snapshot-Content-Location:\\s*(\\S+)', re.I)
_re_split = re.compile('\\r?\\n\\r?\\n')
_re_search_3 = re.compile('Content-Location:\\s*(\\S+)', re.I)

WEIGHTS = {"originality": 15, "accuracy": 15, "density": 10, "expertise": 10,
           "research": 10, "repetitiveness": 10, "generic_ai": 8, "seo": 8,
           "authorship": 7, "editorial": 7}
BANDS = [(15, "High quality"), (30, "Generally good"), (50, "Mixed quality"),
         (70, "High AI slop"), (100, "Severe AI slop")]

FILLER = ["in today's rapidly evolving", "in todays rapidly evolving", "in conclusion",
          "it is important to note", "it's important to note", "furthermore", "moreover",
          "delve", "landscape", "unlock the", "supercharge", "game-changer", "game changer",
          "revolutionize", "cutting-edge", "cutting edge", "in the world of", "when it comes to",
          "a wide range of", "look no further", "without further ado", "boasts", "testament to"]
EXP = ["i tested", "we tested", "i measured", "we measured", "in production", "trade-off",
       "tradeoff", "failed", "failure", "lesson learned",
       "we deployed", "i deployed", "debugged", "profiled"]
PRIMARY_DOM = ("edu", "gov", "nature.com", "science.org", "arxiv.org", "doi.org",
               "github.com", "ietf.org", "w3.org", "nih.gov", "acm.org", "ieee.org")


CHROME_TAGS = {"header", "nav", "footer", "aside", "form", "noscript", "template"}
CHROME_CLS = ("sidebar", "sidenav", "menu", "navbar", "nav-", "footer", "header",
              "masthead", "ad", "advert", "banner", "popup", "modal", "cookie",
              "subscribe", "share", "social", "widget", "related", "recommend",
              "comment", "breadcrumb", "pagination", "toolbar", "dropdown",
              "drawer", "overlay", "skip-link")
CHROME_ROLE = {"navigation", "banner", "contentinfo", "complementary", "search",
               "dialog", "alertdialog"}
# Class triggers match on token boundaries, not raw substrings: obfuscated
# atomic classes (LinkedIn's "cvakfc" soup) contain "ad"/"menu"-shaped runs
# by chance, and one false positive poisons the whole subtree below it.
# Real chrome names use separators ("site-ad", "main_nav", " ad ") or stand
# alone, so boundaries keep the hits and drop the soup.
CHROME_CLS_RX = [re.compile(r"(?<![a-z0-9])" + re.escape(c) + r"(?![a-z0-9])")
                 for c in CHROME_CLS]
VOID = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link",
        "meta", "param", "source", "track", "wbr"}


class T(HTMLParser):
    def __init__(self):
        super().__init__()
        self.txt, self.links, self.heads, self.bolds, self.imgs, self.noalt = [], [], [], 0, 0, 0
        self.title, self._in, self.author = "", None, ""
        self.meta_author = ""
        self._stack, self.chrome_words = [], 0
    def _own_chrome(self, t, d, depth):
        if t in ("script", "style") or t in CHROME_TAGS: return True
        # Class matching never applies to the page wrappers themselves: one
        # false positive at depth 0-1 (e.g. LinkedIn's <body class="..nav-v2..">,
        # a theme marker, not a nav element) would poison the whole page.
        if depth >= 2:
            cls = (d.get("class", "") + " " + (d.get("id", "") or "")).lower()
            if any(rx.search(cls) for rx in CHROME_CLS_RX): return True
        if d.get("role", "").lower() in CHROME_ROLE: return True
        if "hidden" in d: return True
        if d.get("aria-hidden", "").lower() == "true": return True
        if "display:none" in d.get("style", "").replace(" ", "").lower(): return True
        return False
    def handle_starttag(self, t, a):
        d = dict(a)
        # Void elements never wrap content: count them, never push them.
        # (Pushing <br>/<img>/<meta> desyncs the stack and the poison
        # spreads: one stale chrome flag then swallows all later siblings.)
        if t in VOID:
            if t == "img":
                self.imgs += 1
                if not d.get("alt"): self.noalt += 1
            if t == "meta" and d.get("name", "").lower() == "author": self.meta_author = d.get("content", "")
            return
        chrome = self._own_chrome(t, d, len(self._stack)) or any(c for _, c in self._stack)
        self._stack.append((t, chrome))
        if chrome: return
        if t == "a" and d.get("href"): self.links.append(d["href"])
        if t in ("h1", "h2", "h3"): self._in = t
        if t in ("b", "strong"): self.bolds += 1
        if t == "img":
            self.imgs += 1
            if not d.get("alt"): self.noalt += 1
        if t == "title": self._in = "title"
        if t == "meta" and d.get("name", "").lower() == "author": self.meta_author = d.get("content", "")
    def handle_endtag(self, t):
        # Pop back to the matching open tag; stray close tags are ignored
        # rather than popping someone else's entry (same desync guard).
        while self._stack and self._stack[-1][0] != t:
            self._stack.pop()
        if self._stack: self._stack.pop()
        if self._in == t: self._in = None
    def handle_data(self, d):
        if any(c for _, c in self._stack):
            self.chrome_words += len(re.findall(r"[a-z0-9]+(?:'[a-z]+)?", d.lower()))
            return
        if self._in == "title": self.title += d
        elif self._in in ("h1", "h2", "h3"): self.heads.append(d.strip())
        else: self.txt.append(d)


def load(inp):
    # Bandit-hardened fetch: only http(s) ever reaches urlopen. Anything else
    # with a scheme is refused outright; scheme-less paths are local files.
    scheme = urlsplit(inp).scheme.lower()
    if scheme and scheme not in ("http", "https"):
        raise ValueError(f"refusing non-http(s) URL scheme: {scheme}")
    if scheme in ("http", "https"):
        r = urlopen(Request(inp, headers={"User-Agent": "grade/1.0"}), timeout=30)  # nosec B310
        raw = r.read().decode("utf-8", "replace")
        return _maybe_unqp(_unwrap_multipart(raw)), True
    with open(inp, encoding="utf-8", errors="replace") as f:
        return _maybe_unqp(_unwrap_multipart(f.read())), False


def _maybe_unqp(raw):
    # Saved pages (SingleFile, MHTML exports) are often quoted-printable
    # encoded: soft breaks ("=\n") split words and "=XX" escapes mint fake
    # numbers. Decode only when QP markers are dense; plain pages pass
    # through byte-identical (fixtures: zero markers, zero change).
    if len(re.findall(r"=\r?\n", raw)) > 50:
        try:
            return quopri.decodestring(raw.encode("utf-8", "replace")).decode("utf-8", "replace")
        except Exception:
            return raw
    return raw


def _unwrap_multipart(raw):
    # Browser "save as MHTML"/email-style exports wrap the page in a
    # multipart/related envelope (MIME headers + base64 image parts).
    # Score the text/html part, not the envelope. Plain pages (no MIME
    # markers) pass through untouched.
    if "multipart/related" not in raw[:2000].lower() or "boundary=" not in raw[:2000].lower():
        return raw
    m = _re_search.search(raw[:2000])
    if not m:
        return raw
    parts = raw.split(m.group(1))
    snap = _re_search_2.search(raw[:2000])
    snap_url = snap.group(1).strip() if snap else ""
    best, best_main = "", False
    for part in parts:
        if "text/html" not in part[:800].lower():
            continue
        body = _re_split.split(part, maxsplit=1)
        cand = body[1] if len(body) > 1 else part
        cl = _re_search_3.search(part[:800])
        is_main = bool(cl and snap_url and cl.group(1).strip() == snap_url)
        # MHTML wraps the page plus its iframes: prefer the part saved
        # from the page URL itself; else fall back to the largest part.
        if (is_main and not best_main) or (is_main == best_main and len(cand) > len(best)):
            best, best_main = cand, is_main or best_main
    return best if best else raw


def parse(raw, is_html, hint):
    p = T()
    if is_html or "<html" in raw[:500].lower() or "</p>" in raw:
        p.feed(raw)
        text = re.sub(r"\s+", " ", " ".join(p.txt)).strip()
        return {"text": ihtml.unescape(text), "links": p.links, "heads": p.heads,
                "bolds": p.bolds, "imgs": p.imgs, "noalt": p.noalt,
                "title": p.title.strip(), "author": p.meta_author, "raw": raw,
                "chrome_skipped": p.chrome_words}
    t = re.sub(r"```.*?```", " ", raw, flags=re.S)
    links = re.findall(r"https?://[^\s\)]+", t)
    heads = re.findall(r"^#{1,3}\s+(.+)$", t, flags=re.M)
    bolds = len(re.findall(r"\*\*.+?\*\*", t))
    text = re.sub(r"[#>*`\-]", " ", t)
    text = re.sub(r"https?://\S+", " ", text)
    m = re.search(r"^(?:by|author)[:\s]+(.+)$", t, flags=re.M | re.I)
    return {"text": re.sub(r"\s+", " ", text).strip(), "links": links, "heads": heads,
            "bolds": bolds, "imgs": 0, "noalt": 0, "title": hint, "author": m.group(1).strip() if m else "", "raw": raw, "chrome_skipped": 0}


def toks(text):
    w = re.findall(r"[a-z0-9]+(?:'[a-z]+)?", text.lower())
    return w


def shingles(w, n=5):
    return {" ".join(w[i:i + n]) for i in range(max(0, len(w) - n + 1))}


def slugify(inp):
    return re.sub(r"\W+", "-", inp.split("/")[-1].split("?")[0].lower()).strip("-") or "page"


def host_of(inp):
    m = re.match(r"https?://([^/]+)", inp)
    return m.group(1) if m else ""


def band(s):
    for lim, name in BANDS:
        if s <= lim: return name
    return BANDS[-1][1]


def _ctx(d):
    t = d["text"]
    w = toks(t)
    return {"d": d, "t": t, "w": w, "n": max(1, len(w)),
            "sents": [s for s in re.split(r"[.!?]+", t) if s.strip()],
            "low": t.lower()}


def _u(c):
    return c["t"], c["w"], c["n"], c["sents"], c["low"], c["d"]


def _d_originality(c):
    t, w, n, sents, low, d = _u(c)
    # 1 originality: unique-trigram ratio (single-page proxy; cross-doc needs corpus)
    counts = {}
    for i in range(max(0, len(w) - 2)):
        g = " ".join(w[i:i + 3]); counts[g] = counts.get(g, 0) + 1
    dup_tri = sum(1 for c in counts.values() if c > 1)
    uniq = 1 - dup_tri / max(1, len(counts))
    r1 = 0 if uniq >= .97 else 1 if uniq >= .93 else 2 if uniq >= .88 else 3 if uniq >= .80 else 4 if uniq >= .70 else 5
    return r1, [f"INTRA-PAGE PROXY — unique trigram share {uniq:.2f} over {len(counts)} trigrams (no corpus)"]


def _d_density(c):
    t, w, n, sents, low, d = _u(c)
    # 2 density: filler hits per 100w + avg sentence length bloat
    fh = sum(low.count(f) for f in FILLER)
    f100 = fh * 100 / n
    avglen = n / max(1, len(sents))
    r2 = min(5, (2 if f100 >= 1 else 1 if f100 >= .4 else 0) + (2 if avglen > 32 else 1 if avglen > 24 else 0) + (1 if n > 1200 and len(set(w)) / n < .35 else 0))
    return r2, [f"{fh} filler-phrase hits ({f100:.2f}/100w)", f"avg sentence {avglen:.1f} words over {len(sents)} sents"]


def _d_accuracy(c):
    t, w, n, sents, low, d = _u(c)
    # 3 accuracy (OFFLINE proxy): precise claims w/o sources = risk, not verdict
    nums = len(re.findall(r"\d+(?:\.\d+)?\s*(?:%|percent|x\b|million|billion|ms|s\b)", low))
    dates = len(re.findall(r"\b(?:19|20)\d{2}\b", t))
    sups = len(re.findall(r"\b(best|fastest|most|guaranteed|always|never|proven)\b", low))
    claims = nums + dates + sups
    cites = len(d["links"]) + len(re.findall(r"doi:|arxiv|et al\.|\(\d{4}\)|\[\d+\]", low))
    risk = claims / max(1, cites + 1)
    r3 = 0 if claims == 0 else 1 if risk <= 1 else 2 if risk <= 2 else 3 if risk <= 4 else 4 if risk <= 7 else 5
    return r3, [f"OFFLINE PROXY — {claims} precise claims (nums/dates/superlatives) vs {cites} citation signals",
                "no live verification performed (grill-locked offline)"]


def _d_expertise(c):
    t, w, n, sents, low, d = _u(c)
    # 4 expertise: concrete experience markers per 100w
    eh = sum(low.count(e) for e in EXP) + len(re.findall(r"\d+(?:\.\d+)?\s*(?:ms|µs|gb|mb|rpm|mpg|kg|cm|mm|khz|hz|v\b|a\b|psi|hz)", low))
    e100 = eh * 100 / n
    r4 = 0 if e100 >= 2 else 1 if e100 >= 1 else 2 if e100 >= .5 else 3 if e100 >= .2 else 4 if eh > 0 else 5
    return r4, [f"{eh} experience/concrete markers ({e100:.2f}/100w)"]


def _d_research(c):
    t, w, n, sents, low, d = _u(c)
    # 5 research: links + primary sources
    prim = sum(1 for u in d["links"] if any(p in u.lower() for p in PRIMARY_DOM))
    nl = len(d["links"])
    claims = len(re.findall(r"\d+(?:\.\d+)?\s*(?:%|percent|x\b|million|billion|ms|s\b)", low)) + len(re.findall(r"\b(?:19|20)\d{2}\b", t)) + len(re.findall(r"\b(best|fastest|most|guaranteed|always|never|proven)\b", low))
    cites = nl + len(re.findall(r"doi:|arxiv|et al\.|\(\d{4}\)|\[\d+\]", low))
    r5 = 0 if prim >= 2 else 1 if prim == 1 or nl >= 5 else 2 if nl >= 3 else 3 if nl >= 1 else 4
    if claims >= 8 and cites <= 1: r5 = 5
    return r5, [f"{nl} outbound links, {prim} primary-source domains"]


def _d_repetitiveness(c):
    t, w, n, sents, low, d = _u(c)
    # 6 repetitiveness: dup shingles + top-word share + repeated heading words
    sh5 = {}
    for i in range(max(0, len(w) - 4)):
        g = " ".join(w[i:i + 5]); sh5[g] = sh5.get(g, 0) + 1
    rep = sum(1 for c in sh5.values() if c > 1) / max(1, len(sh5))
    from collections import Counter
    stop = set("the and of to a in is that it for on with as at be are was were this an by from or have has had not but they their you your we our can will".split())
    cw = Counter(x for x in w if x not in stop)
    top = cw.most_common(1)[0][1] / n if cw else 0
    hw = " ".join(d["heads"]).lower().split()
    hrep = len(hw) - len(set(hw))
    r6 = min(5, (2 if rep >= .02 else 1 if rep >= .008 else 0) + (2 if top >= .04 else 1 if top >= .025 else 0) + (1 if hrep >= 3 else 0))
    return r6, [f"dup 5-gram share {rep:.3f}", f"top content word share {top:.3f}", f"{hrep} repeated heading words"]


def _d_generic_ai(c):
    t, w, n, sents, low, d = _u(c)
    # 7 generic AI patterns
    gh = sum(low.count(f) for f in FILLER)
    em = t.count("—") + t.count("–")
    fm = low.count("furthermore") + low.count("moreover")
    concl = 1 if re.search(r"in conclusion|in summary|overall,|ultimately,", low) else 0
    g100 = (gh + fm) * 100 / n
    em100 = em * 100 / n
    r7 = min(5, (2 if g100 >= 1.5 else 1 if g100 >= .5 else 0) + (1 if fm >= 2 else 0) + (1 if em100 >= .8 else 0) + concl)
    return r7, [f"{gh} generic-phrase hits ({g100:.2f}/100w)", f"{em} em/en dashes ({em100:.2f}/100w)", f"bold spans {d['bolds']}"]


def _d_seo(c):
    t, w, n, sents, low, d = _u(c)
    # 8 SEO intent
    aff = sum(1 for u in d["links"] if any(k in u.lower() for k in ("utm_", "affiliate", "amzn", "amazon.", "a8.net", "clickbank", "shareasale")))
    click = len(re.findall(r"\b(?:shocking|unbelievable|you won'?t believe|#1|top \d+|best .* deal|miracle|secret)\b", low))
    loc = len(re.findall(r"best .{1,40} in [A-Z][a-z]+", t))
    r8 = min(5, (2 if aff >= 3 else 1 if aff >= 1 else 0) + (2 if click >= 2 else 1 if click == 1 else 0) + (1 if loc >= 2 else 0))
    return r8, [f"{aff} affiliate-tagged links", f"{click} clickbait markers, {loc} location-template hits"]


def _d_authorship(c):
    t, w, n, sents, low, d = _u(c)
    # 9 authorship
    NONAME = {"the", "a", "an", "this", "that", "these", "those", "my", "your",
              "all", "no", "any", "each", "one", "two", "god", "far", "faraway"}
    m_by = re.search(r"\b[Bb]y ([A-Z][a-z]+) ([A-Z][a-z]+)\b", t)
    by = 1 if (d["author"] or (m_by and m_by.group(2).lower() not in NONAME)) else 0
    hint = ""
    if not by and d.get("host"):
        drop = {"www", "github", "gitlab", "blog", "site", "pages", "web", "app"}
        ht = [x for x in re.findall(r"[a-z0-9]{4,}", d["host"].lower()) if x not in drop]
        nt = re.findall(r"[a-z]{4,}", (d["title"] + " " + " ".join(d["heads"])).lower())
        hit = next((h + "~" + w for h in ht for w in nt if h in w or w in h), "")
        if hit:
            by, hint = 1, hit
    dt = 1 if re.search(r"\b(?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]* \d{1,2},? \d{4}\b|\b\d{4}-\d{2}-\d{2}\b", t, re.I) else 0
    bio = 1 if re.search(r"about the author|author bio|credentials|ph\.?d\b|years of experience", low) else 0
    miss = 3 - by - dt - bio
    r9 = 0 if miss == 0 else 2 if miss == 1 else 3 if miss == 2 else 5
    return r9, [f"byline {'yes' if by else 'no'}{'' if not hint else ' (identity hint %s, unverified)' % hint}, date {'yes' if dt else 'no'}, bio/credentials {'yes' if bio else 'no'}"]


def _d_editorial(c):
    t, w, n, sents, low, d = _u(c)
    # 10 editorial
    dbl = len(re.findall(r"\b(\w+)\s+\1\b", low))
    ph = len(re.findall(r"lorem|todo|tbd|\[insert|placeholder|coming soon", low))
    hj = 1 if re.search(r"h1.*h3|h2.*h4", " ".join(d["heads"])) else 0
    brk = len(re.findall(r'\]\(\)|\[.*?\]\(\)|href=""', d["raw"]))
    r10 = min(5, (2 if ph else 0) + (1 if dbl >= 3 else 0) + (1 if d["noalt"] else 0) + (1 if brk else 0) + hj)
    e = [f"{dbl} doubled words, {ph} placeholders, images {d['imgs']} ({d['noalt']} w/o alt)"]
    if not t or n < 30:
        r10 = 5
        e.append("near-empty input")
    return r10, e


DIM_SCORERS = (("originality", _d_originality), ("density", _d_density),
               ("accuracy", _d_accuracy), ("expertise", _d_expertise),
               ("research", _d_research), ("repetitiveness", _d_repetitiveness),
               ("generic_ai", _d_generic_ai), ("seo", _d_seo),
               ("authorship", _d_authorship), ("editorial", _d_editorial))


def score(d):
    c = _ctx(d)
    R, ev = {}, {}
    for name, fn in DIM_SCORERS:
        r, e = fn(c)
        R[name], ev[name] = r, e
    return R, ev


FIX = {
    "originality": "rewrite repeated passages in your own words; add material no other page has (data, cases, illustrations)",
    "density": "cut sentences that restate the heading; keep one idea per paragraph",
    "accuracy": "verify each number, date, and strong claim against a primary source, or cut it",
    "expertise": "add first-hand detail only you could know: what you did, measured, or decided",
    "research": "attach a source link for each precise claim; link primary sources, not listicles",
    "repetitiveness": "merge sections that say the same thing; say it once, in the strongest spot",
    "generic_ai": "replace filler openers and formulaic closers with the specific point of the section",
    "seo": "write for the reader first; cut keyword-stuffed headings and bait links",
    "authorship": "add a visible byline: who wrote it and why they know this topic",
    "editorial": "fix doubled words, leftover placeholders, images missing alt text, and dead links",
}


def _pub(res):
    # JSON shows issues only: clean (0) and unscorable ("unknown") entries
    # are omitted from ratings/evidence. Nothing else changes.
    r = dict(res)
    ratings = r.get("ratings", {})
    r["ratings"] = {k: v for k, v in ratings.items() if v not in (0, "unknown")}
    ev = r.get("evidence", {})
    r["evidence"] = {k: v for k, v in ev.items() if k in r["ratings"]}
    return r


def main():
    ap = argparse.ArgumentParser(description="WASS v1 deterministic single-page slop scorer")
    ap.add_argument("input", help="local file or http(s) URL")
    ap.add_argument("--out", default=".", help="output dir")
    ap.add_argument("--max-slop", type=float, default=None,
                    help="CI gate: exit 2 when the score exceeds N (slop direction: higher = worse)")
    a = ap.parse_args()
    try:
        raw, is_html = load(a.input)
    except FileNotFoundError:
        print(json.dumps({"input": a.input, "status": "not_scored",
                           "reason": "file not found"}))
        return 0
    except IsADirectoryError:
        print(json.dumps({"input": a.input, "status": "not_scored",
                           "reason": "is a directory, not a file"}))
        return 0
    except Exception as e:
        print(json.dumps({"input": a.input, "status": "not_scored",
                           "reason": f"{type(e).__name__}: {e}. Login-walled or bot-guarded pages "
                                     "(e.g. LinkedIn HTTP 999) cannot be fetched: save the page "
                                     "as HTML and score the file."}))
        return 0
    slug = slugify(a.input)
    d = parse(raw, is_html, slug)
    d["host"] = host_of(a.input)
    nwords = len(toks(d["text"]))
    if nwords < 30:
        print(json.dumps({"input": a.input, "status": "not_scored",
                           "reason": f"only {nwords} words (min 30)"}))
        return 0
    R, ev = score(d)
    wpts = {k: round(WEIGHTS[k] * v / 5, 2) for k, v in R.items()}
    total = round(sum(wpts.values()), 2)
    res = {"input": a.input, "grade_content": total, "band": band(total), "weights": WEIGHTS,
           "ratings": R, "weighted_points": wpts, "evidence": ev,
           "fix_first": [{"dim": k, "cost": wpts[k], "action": FIX[k],
                          "signal": ev[k][0] if ev[k] else ""}
                         for k in sorted(WEIGHTS, key=lambda k: -wpts[k]) if wpts[k] > 0],
           "stats": {"words": len(toks(d['text'])), "links": len(d["links"]),
                     "headings": len(d["heads"]), "chrome_words_skipped": d.get("chrome_skipped", 0),
                     "sha256": hashlib.sha256(d["text"].encode()).hexdigest()[:16]},
           "method": "grade_content-v1 offline deterministic, no LLM, no web verification"}
    os.makedirs(a.out, exist_ok=True)
    jp, mp = os.path.join(a.out, slug + ".json"), os.path.join(a.out, slug + ".md")
    with open(jp, "w") as f: json.dump(_pub(res), f, indent=2)
    order = list(WEIGHTS)
    shown = [(i, k) for i, k in enumerate(order, 1) if R[k] > 0]
    L = [f"# Content score report: {a.input}",
         f"\n**Score {total}/100 — {band(total)}** (axis: Content, machine key `wass`)\n"]
    if shown:
        L += ["| # | Dimension | Wt | 0-5 | Pts |", "|---|---|---|---|---|"]
        for i, k in shown:
            L.append(f"| {i} | {k} | {WEIGHTS[k]} | {R[k]} | {wpts[k]} |")
        L.append(f"\n_{len(order) - len(shown)} of {len(order)} dimensions clean (0/5), omitted here; full ratings in the JSON._")
        L.append("\n## Evidence (flagged dimensions only)")
        for _, k in shown:
            L.append(f"\n### {k} ({R[k]}/5)")
            L += [f"- {e}" for e in ev[k]]
    else:
        L.append("\nAll 10 dimensions clean (0/5). No fixes needed.")
    L.append("\n## Fix first (worst first)")
    for k in sorted(order, key=lambda k: -wpts[k]):
        if wpts[k] > 0:
            L.append(f"\n### {k} (-{wpts[k]} pts)")
            L.append(f"- Do this: {FIX[k]}")
            if ev[k]:
                L.append(f"- Signal: {ev[k][0]}")
    L.append("\n_Content score = sum(Wi*Ri/5). Method: offline deterministic, no LLM calls._")
    with open(mp, "w") as f: f.write("\n".join(L) + "\n")
    print(json.dumps({"grade_content": total, "band": band(total), "json": jp, "md": mp}))
    if a.max_slop is not None and total > a.max_slop: return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
