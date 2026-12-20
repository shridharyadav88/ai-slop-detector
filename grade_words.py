#!/usr/bin/env python3
"""CASS v1 — deterministic copy-slop scorer. Pure prose analysis, stdlib only, zero tokens.

Usage: python3 grade_words.py INPUT [--out DIR]
  INPUT: local .md/.html/.txt file or http(s) URL. Writes <slug>-copy.json + <slug>-copy.md.

Score = sum of triggered pattern weights, capped 0-100. Tiers: Clean 0-7 / Mild 8-19 / Heavy 20+.
Pattern IDs + weights verbatim from slop-detect spec/copy-axis.md v2026.11 (MIT,
ravidsrk/slop-detect); review-status items ship at weight 0 (reported, no points).
Prose gates (verbatim): <150 words -> statistical unknown, artifacts run; 150-299 half
weight; >=300 full. em_dash + rule_of_three are co-occurrence gated (zeroed when no other
statistical pattern fires). sentence_uniformity reports stats only (never triggers, verbatim).
excess_vocab_log_odds not ported (needs corpus fixture) — listed, never scored.
"""
import argparse, json, math, os, re, sys, urllib.request
import functools
from collections import Counter
from html.parser import HTMLParser

VERSION = "cass-1"
TIERS = [(7, "Clean"), (19, "Mild"), (100, "Heavy")]

BUZZWORDS = ['delve','leverage','leveraging','seamless','seamlessly','robust','elevate','unlock',
'unlocking','empower','empowering','streamline','streamlined','harness','harnessing','foster',
'fostering','cutting-edge','game-changer','game-changing','revolutionize','revolutionary',
'transformative','innovative','holistic','synergy','paradigm','tapestry','realm','landscape',
'navigate','navigating','embark','bespoke','curated','meticulous','meticulously','unparalleled',
'unprecedented','supercharge','turbocharge','next-level','best-in-class','world-class',
'state-of-the-art','frictionless','effortless','effortlessly','comprehensive','ever-evolving',
'fast-paced','dynamic','pivotal','underscore','underscores','testament','beacon','plethora','myriad']
# Single-pass buzzword scan: one module-level alternation with lookarounds
# (equivalent to per-word (?:^|[^A-Za-z-])w(?:[^A-Za-z-]|$), non-consuming),
# longest-first; backtracking keeps counts identical to independent scans.
_BUZZ_RX = re.compile(r"(?<![A-Za-z-])(" +
    "|".join(sorted((re.escape(w) for w in BUZZWORDS), key=len, reverse=True)) +
    r")(?![A-Za-z-])", re.I)
_BUZZ_CANON = {w.lower(): w for w in BUZZWORDS}
_BUZZ_ORDER = {w: i for i, w in enumerate(BUZZWORDS)}
assert len(_BUZZ_CANON) == len(BUZZWORDS), "BUZZWORDS has case-colliding entries"
GPT4_ERA = {'delve','tapestry','testament','beacon','realm','embark','plethora','myriad','foster',
'fostering','underscore','underscores'}
ANTITHESIS_RX = [r"\bit['\u2019]?s not just\b", r"\bnot just (?:a|an|about)\b", r"\bisn['\u2019]?t just\b",
    r"\bnot only\b[^.?!]{1,80}\bbut also\b", r"\bmore than just\b",
    r"\bthis is(?:n['\u2019]?t)? (?:just )?about\b"]
BARE_RX = [r"\bit['\u2019]?s not\s+(?!just\b)[^,.?!]{2,40},\s*it['\u2019]?s\s+",
    r"\bno\s+[a-z][^,.?!]{1,25},\s*no\s+[a-z][^,.?!]{1,25},\s*just\s+",
    r"\bNo\s+[A-Za-z][^.?!]{1,25}\.\s+No\s+[A-Za-z][^.?!]{1,25}\."]
FILLER_RX = [r"\bin today['\u2019]?s (?:fast-paced|ever-evolving|digital|modern|competitive)\b",
    r"\bin the world of\b", r"\bin an era (?:of|where)\b", r"\bwhen it comes to\b",
    r"\bat the end of the day\b", r"\bin the realm of\b", r"\bin the ever-(?:evolving|changing|expanding)\b"]
CLOSER_RX = r"\b(?:in conclusion|in summary|to sum up|to summarize|all in all|when all is said and done)\b|\b(?:ultimately|in the end)(?=,)"
TRICOLON_RX = [r"\b([a-z]{4,15}),\s+([a-z]{4,15}),\s+and\s+([a-z]{4,15})\b",
    r"\b([a-z]{4,15}),\s+([a-z]{4,15}),\s+([a-z]{4,15})\.\s"]
WHETHER_RX = r"\bwhether you['\u2019]?re\b[^.?!]{1,80}\bor\b"
EMOJI_LEAD = "\u2705\u2728\u2734\u2733\u2b50\u26a1\U0001f680\U0001f525\U0001f4a1\U0001f389\U0001f44d\U0001f64c\U0001f4aa\U0001f6e0\U0001f449\U0001f9e0\U0001f539\U0001f4cc"
CHATBOT_RX = [r":?contentReference\s*\[\s*oaicite\s*:\s*\d+\s*\]\s*(?:\(\s*index\s*=\s*\d+\s*\))?",
    r"\boaicite\b", r"\boai_citation\s*:\s*\d+",
    r"\bcite(?:turn\d+(?:search|news|view|image|academia|product|finance|sports)\d+)+",
    r"\bturn\d+(?:search|news|view|image|academia|product|finance|sports)\d+\b",
    r"\{\s*\"attribution\"\s*:\s*\{\s*\"attributableIndex\"\s*:\s*\"[^\"]*\"\s*\}\s*\}",
    r"\[\s*cite\s*:\s*\d+(?:\s*,\s*\d+)*\s*\]", r"\[span_\d+\]\((?:start|end)_span\)",
    r"grok_render_citation_card_json|<grok-card\b",
    "\u3010\\d+:\\d+\u2020[^\u3011\n]{1,80}\u3011|\u3010\\d+\u2020L\\d+(?:-L?\\d+)?\u3011",
    r"\[(?:attached_file|web|page|image):\d+\]|ppl-ai-file-upload",
    r"(?:^|\n):::(?:writing|document|code_block|canvas)\s*\{[^}\n]{0,120}\}"]
REPLY_ERROR_RX = [r"\bas an ai(?: language model| assistant)?\b", r"\bas a large language model\b",
    r"\bi cannot fulfill this request\b", r"\bmy knowledge cutoff\b"]
REPLY_WARN_RX = [r"(?:^|\n)\s*(?:certainly|sure|of course|absolutely)!\s+here(?:'s| is)\b",
    r"\bi hope this helps!\s*(?:let me know|feel free)", r"\blet me know if you(?:'d| would) like me to\b",
    r"\bregenerate response\b", r"\bcontinue generating\b",
    r"(?:^|\n)\s*(?:chatgpt|claude|copilot) said:", r"(?:^|\n)\s*you said:"]
# Single-pass fusion for c_chatbot_reply_residue: one alternation pass
# derives err/warn counts and samples together (was 11 count passes +
# a rescan). Named groups are e0..e3 / w0..w6; the source patterns use
# only non-capturing inner groups, so lastgroup identifies the family.
_REPLY_COMBINED = re.compile("|".join(
    [f"(?P<e{i}>{p})" for i, p in enumerate(REPLY_ERROR_RX)]
    + [f"(?P<w{i}>{p})" for i, p in enumerate(REPLY_WARN_RX)]), re.I | re.S)
AI_SOURCES = {'chatgpt.com','perplexity.ai','perplexity','claude.ai','gemini.google.com',
    'copilot.microsoft.com','you.com','phind.com','poe.com','openai','copilot.com','grok.com'}
PLACEHOLDER_UNAMB_RX = [r"\[(?:Your|Insert|Add|Enter)\s[^\]\n]{1,40}\]",
    r"\[(?:Company|Product|Brand|Business|Client|Customer|Founder|Startup) Name\]",
    r"\((?:Add|Insert) [^)]{1,40} here\)", r"\b(?:INSERT|PASTE)_[A-Z0-9_]+\b"]
PLACEHOLDER_GEN_RX = [r"\b20\d\d-[Xx]{2}-[Xx]{2}\b", r"\{\{\s*[A-Za-z_][\w.]*\s*\}\}"]
ANNOUNCED_RX = r"\b(?:in this (?:post|article|guide|page|piece|section)\b[^.?!]{0,60}\b(?:we(?:'ll| will)|you(?:'ll| will)|let['\u2019]?s) (?:cover|explore|examine|walk through|break down|look at)|by the end of this (?:post|article|guide|page))\b"
SUMMARY_LEAD_RX = r"^\s*(?:in (?:conclusion|summary|short)|to (?:sum up|summarize|wrap up)|ultimately|at the end of the day|overall)\b"
PARTICIPIAL_RX = r",\s+(?:ensuring|enabling|empowering|unlocking|fostering|driving|delivering|creating|providing|allowing|making|helping|streamlining|transforming)\b[^.?!]{5,80}[.?!]"
CONTEXT_NEVER_RX = r"\bnever leave(?:s)? your (?:browser|device|machine)\b"
CONTEXT_BUILT_RX = r"\bbuilt with [a-z0-9.+-]+[^.?!\n]{0,40}\bwritten (?:in|from) [a-z0-9.+-]+"
TAGLINE_RX = r"(?:^|\n)\s*one [a-z]{3,15}\.\s+one [a-z]{3,15}\."
FUNCTION_WORDS = set("""a an the and or but if then else when while of at by for with about into
through during before after above below to from up down in out on off over under again further once
here there where why how all any both each few more most other some such no nor not only own same
so than too very can will just don should now is are was were be been being have has had having do
does did doing would could ought i me my we our you your he him his she her it its they them their
this that these those am as it its who whom which what whose whom how than too very can will just
don should now""".split())
NUMBER_WORDS = ['one','two','three','four','five','six','seven','eight','nine','ten']
FINITE_VERBS = set("""is are was were be been being have has had having do does did doing will
would can could should may might must shall built made make makes create creates created use uses
used help helps helped show shows showed find finds found get gets got say says said know learn
learns learned run runs ran ship ships shipped cut cuts launch launches drive drives reduce reduces
improve improves deliver delivers enable enables allow allows support supports provide provides
offer offers include includes seem seems become becomes stay stays keep keeps grow grows turn turns
start starts begin begins work works worked fail fails failed measure measures takes took need needs""".split())
LUCIDE_RX = re.compile(r"lucide|data-lucide", re.I)
NOUN_SUFFIX_RX = re.compile(r"\b[a-z]{5,}(?:tion|ment|ance|ence|ity|sion)\b", re.I)

class BlockParser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.headings, self.paras, self.items, self.links = [], [], [], []
        self.buf, self.href, self.in_block = [], "", None
        self.loose = []
    def _flush(self):
        t = " ".join(" ".join(self.buf).split())
        if t:
            if self.in_block == "h": self.headings.append(t)
            elif self.in_block == "li": self.items.append(t)
            elif self.in_block == "a": self.links.append({"text": t, "href": self.href})
            elif self.in_block == "p": self.paras.append(t)
        self.buf, self.in_block, self.href = [], None, ""
    def _flush_loose(self):
        t = " ".join(" ".join(self.loose).split())
        if len(t) >= 40: self.paras.append(t)
        self.loose = []
    def handle_starttag(self, tag, attrs):
        if tag in ("h1","h2","h3"): self._flush(); self._flush_loose(); self.in_block = "h"
        elif tag == "li": self._flush(); self._flush_loose(); self.in_block = "li"
        elif tag == "a":
            self._flush(); self.in_block = "a"; self.href = dict(attrs).get("href","")
        elif tag == "p": self._flush(); self._flush_loose(); self.in_block = "p"
        elif tag in ("br","hr","div","section","tr","td","table","font"): self._flush(); self._flush_loose()
    def handle_endtag(self, tag):
        if tag in ("h1","h2","h3","li","a","p"): self._flush()
        elif tag in ("div","section","td","table","font"): self._flush_loose()
    def handle_data(self, data):
        if not data.strip(): return
        if self.in_block: self.buf.append(data)
        else: self.loose.append(data)

def strip_md(s):
    s = re.sub(r"(?m)^#{1,6}\s+", "", s)
    s = re.sub(r"\*\*|__|`{1,3}", "", s)
    s = re.sub(r"\[([^\]]+)\]\((?:https?://[^)]+|[^)]+)\)", r"\1", s)
    s = re.sub(r"(?m)^>\s?", "", s)
    s = re.sub(r"(?m)^\s*(?:---|___|\*\*\*)\s*$", "", s)
    return s

def extract_text(raw):
    is_html = "<html" in raw[:500].lower() or "</p>" in raw or "<h1" in raw
    if not is_html:
        paras = [strip_md(p).strip() for p in re.split(r"\n\s*\n", raw) if p.strip()]
        paras = [p for p in paras if p]
        heads = [strip_md(l).strip("# ").strip() for l in raw.splitlines() if re.match(r"#{1,3}\s+\S", l)]
        text = "\n\n".join(heads + paras)
        return {"text": text, "headings": heads, "paras": paras, "items": [], "links": [],
                "hrefs": [], "raw_html": ""}
    p = BlockParser(); p.feed(raw)
    p._flush(); p._flush_loose()
    text = "\n\n".join(p.headings + p.paras + p.items)
    return {"text": text, "headings": p.headings, "paras": p.paras, "items": p.items,
            "links": p.links, "hrefs": [l["href"] for l in p.links], "raw_html": raw}

def per1000(n, wc): return n/(wc/1000) if wc else 0.0
@functools.lru_cache(maxsize=512)
def _compiled(pattern, flags):
    return re.compile(pattern, flags)
def count_matches(s, rx):
    rx = rx if isinstance(rx, re.Pattern) else _compiled(rx, re.I | re.S)
    return len(rx.findall(s))
def uniq_samples(s, rx, k=3):
    rx = rx if isinstance(rx, re.Pattern) else _compiled(rx, re.I | re.S)
    out = []
    for m in rx.finditer(s):
        frag = (m.group(0) or "").strip()[:90]
        if frag and frag not in out: out.append(frag)
        if len(out) >= k: break
    return out

def analyze_invisibles(raw):
    no_url = re.sub(r"https?://\S+", " ", raw)
    no_flag = re.sub("\U0001f3f4[\U000e0020-\U000e007e]+\U000e007f", "", no_url)
    tag = sum(1 for ch in no_flag if 0xE0000 <= ord(ch) <= 0xE007F)
    math_alnum = sum(1 for ch in no_url if 0x1D400 <= ord(ch) <= 0x1D7FF)
    chars = list(no_flag)
    is_letter = lambda c: bool(c and re.match(r"[^\W\d_]", c, re.U))
    is_emoji = lambda c: bool(c and re.match("[\U0001f300-\U0001faff\u2600-\u27bf\ufe0e\ufe0f\u20e3]", c or ""))
    is_zwnj = lambda c: bool(c and re.match(r"[\u0900-\u097f\u0980-\u09ff\u0600-\u06ff]", c or ""))
    in_word = 0
    for i, ch in enumerate(chars):
        cp = ord(ch); prev = chars[i-1] if i else ""; nxt = chars[i+1] if i+1 < len(chars) else ""
        if cp in (0x200B, 0x2060, 0xFEFF):
            if is_letter(prev) and is_letter(nxt): in_word += 1
        elif cp == 0x200D:
            if not is_emoji(prev) and not is_emoji(nxt) and is_letter(prev) and is_letter(nxt): in_word += 1
        elif cp == 0x200C:
            if not is_zwnj(prev) and not is_zwnj(nxt) and is_letter(prev) and is_letter(nxt): in_word += 1
    return {"tag": tag, "math_alnum": math_alnum, "in_word": in_word}

def c_buzzword_density(C):
    hits = Counter(_BUZZ_CANON[m.group(1).lower()] for m in _BUZZ_RX.finditer(C["text"]))
    total = sum(hits.values())
    top = sorted(hits, key=lambda w: (-hits[w], _BUZZ_ORDER[w]))[:6]
    dens = round(per1000(total, C["wc"]), 1)
    if len(hits) >= 4 or (total >= 3 and dens >= 6):
        return True, [f"{len(hits)} distinct, {total} hits, {dens}/1k: " + ", ".join(f"{w}x{hits[w]}" for w in top)]
    return False, []

def c_em_dash_overload(C):
    em = C["text"].count("\u2014")
    en = len(re.findall(r"\s\u2013\s", C["text"]))
    dens = round(per1000(em, C["wc"]), 1)
    if (em >= 4 and dens >= 7) or (em >= 8 and C["wc"] >= 300):
        return True, [f"{em} em-dashes, {dens}/1k"]
    return False, []

def c_antithesis_construction(C):
    total, samples = 0, []
    for rx in ANTITHESIS_RX:
        crx = _compiled(rx, re.I | re.S)
        found = [m.group(0) for m in crx.finditer(C["text"])]
        total += len(found)
        m = []
        for f in found:
            frag = (f or "").strip()[:90]
            if frag and frag not in m: m.append(frag)
            if len(m) >= 2: break
        samples += [s for s in m if s not in samples][:4]
    if total >= 2: return True, samples[:4]
    return False, []

def c_bare_antithesis(C):
    total, samples = 0, []
    for rx in BARE_RX:
        found = [m.group(0) for m in _compiled(rx, re.I | re.S).finditer(C["text"])]
        total += len(found)
        u = []
        for f in found:
            frag = (f or "").strip()[:90]
            if frag and frag not in u: u.append(frag)
            if len(u) >= 2: break
        samples += u
    if total >= 2: return True, samples[:4] + ["(review, 0 pts)"]
    return False, []

def c_filler_openers(C):
    for rx in FILLER_RX:
        s = uniq_samples(C["text"], rx, 1)
        if s: return True, s[:1]
    return False, []

def c_formulaic_closers(C):
    target = "\n\n".join((C["paras"][-2:] if len(C["paras"]) >= 3 else [C["text"]]))
    s = uniq_samples(target, CLOSER_RX, 3)
    if s: return True, s
    return False, []

def c_rule_of_three(C):
    n = sum(count_matches(C["text"], rx) for rx in TRICOLON_RX)
    dens = round(per1000(n, C["wc"] or 100), 1)
    if n >= 3 and dens >= 5:
        return True, [f"{n} tricolons, {dens}/1k"] + uniq_samples(C["text"], TRICOLON_RX[0], 2)
    return False, []

def c_whether_youre(C):
    s = uniq_samples(C["text"], WHETHER_RX, 2)
    if s: return True, s
    return False, []

def c_emoji_bullet_headers(C):
    lead = re.compile(r"^\s*[" + EMOJI_LEAD + r"]", re.U)
    lines = C["headings"] + C["paras"]
    hits = [l[:40] for l in lines if lead.match(l)]
    if len(hits) >= 3: return True, hits[:3]
    return False, []

def c_emoji_heading_ratio(C):
    lead = re.compile(r"^\s*[" + EMOJI_LEAD + r"]", re.U)
    items = C["headings"] + C["items"]
    n = sum(1 for h in items if lead.match(h))
    if items and len(items) >= 6 and n/len(items) >= 0.3:
        return True, [f"{n}/{len(items)} emoji-led (review, 0 pts)"]
    return False, []

def c_hidden_tag_characters(C):
    n = analyze_invisibles(C["raw_html"] or C["text"])["tag"]
    if n >= 1: return True, [f"{n} Unicode tag chars (review, 0 pts)"]
    return False, []

def c_invisible_characters(C):
    n = analyze_invisibles(C["raw_html"] or C["text"])["in_word"]
    if n >= 2: return True, [f"{n} in-word invisibles (review, 0 pts)"]
    return False, []

def c_fake_bold_math_alnum(C):
    n = analyze_invisibles(C["raw_html"] or C["text"])["math_alnum"]
    if n >= 4: return True, [f"{n} math-alphanumeric chars as fake bold/italic"]
    return False, []

def c_chatbot_markup_leak(C):
    total, samples = 0, []
    for rx in CHATBOT_RX:
        for m in re.compile(rx, re.I | re.S).finditer(C["text"]):
            total += 1
            if len(samples) < 5: samples.append(m.group(0)[:80])
    if total >= 1: return True, samples + ["(review, 0 pts)"]
    return False, []

def c_chatbot_reply_residue(C):
    err = warn = 0; samples = []
    for m in _REPLY_COMBINED.finditer(C["text"]):
        if (m.lastgroup or "w")[0] == "e": err += 1
        else: warn += 1
        if len(samples) < 4:
            frag = (m.group(0) or "").strip()[:90]
            if frag and frag not in samples: samples.append(frag)
    if err + warn >= 1:
        return True, samples + ["(review, 0 pts)"]
    return False, []

def c_ai_referral_utm_links(C):
    hits = []
    for href in C["hrefs"]:
        low = href.lower()
        if "utm_source=" in low or "referrer=" in low:
            if any(s in low for s in AI_SOURCES): hits.append(href[:120])
    if hits: return True, hits[:5] + ["(review, 0 pts)"]
    return False, []

def c_unfilled_placeholders(C):
    un = sum(count_matches(C["text"], rx) for rx in PLACEHOLDER_UNAMB_RX)
    gen = sum(count_matches(C["text"], rx) for rx in PLACEHOLDER_GEN_RX)
    if un >= 1 or gen >= 2:
        return True, uniq_samples(C["text"], "|".join(f"(?:{r})" for r in PLACEHOLDER_UNAMB_RX + PLACEHOLDER_GEN_RX), 4) + ["(review, 0 pts)"]
    return False, []

def c_leaked_markdown(C):
    if not C.get("raw_html"):
        return False, ["n/a: markdown source, formatting expected"]
    b = count_matches(C["text"], r"\*\*(?=\S)([^*\n]{1,80}?)(?<=\S)\*\*") + \
        count_matches(C["text"], r"(?:^|\s)__(?=[A-Za-z0-9])([^_\n]{1,80}?)(?<=\S)__(?=\s|[.,!?;:]|$)")
    h = count_matches(C["text"], r"(?:^|\n)\s*#{1,6}\s+[A-Za-z0-9][^\n]{1,80}")
    links = count_matches(C["text"], r"\[([^\]\n]{1,80})\]\((https?://[^\s)]+)\)")
    hrs = count_matches(C["text"], r"(?:^|\n)\s*(?:---|___)(?:\n|$)")
    kinds = sum(x > 0 for x in (b, h, links, hrs))
    if (b + h + links + hrs) >= 2 or kinds >= 2:
        return True, [f"bold/italic:{b} headings:{h} links:{links} rules:{hrs} (review, 0 pts)"]
    return False, []

def c_structural_fake_social_proof(C):
    raw = C["raw_html"] or ""
    ph = re.findall(r"(?:i\.pravatar\.cc|api\.dicebear\.com|randomuser\.me/api/portraits|ui-avatars\.com)[^\s\"']{0,60}", raw, re.I)
    avatars = re.findall(r'src="([^"]+)"', raw)
    av_like = [a for a in avatars if re.search(r"avatar|testimonial|user|profile", a, re.I)]
    dup = len(av_like) - len(set(av_like)) if len(av_like) >= 2 else 0
    unattributed = 0
    for m in re.finditer(r"<blockquote>(.*?)</blockquote>", raw, re.S | re.I):
        seg = raw[m.end():m.end()+400]
        if not re.search(r"(CEO|Founder|CTO|Manager|Director|VP|Head of|@\w+|https?://)", seg):
            unattributed += 1
    if ph or dup >= 1 or unattributed >= 2:
        return True, (ph[:4] if ph else [f"{dup} dup avatars, {unattributed} unattributed"] ) + ["(review, 0 pts)"]
    return False, []

def c_announced_structure(C):
    opening = "\n\n".join(C["paras"][:2]) if C["paras"] else C["text"][:800]
    s = uniq_samples(opening, ANNOUNCED_RX, 2)
    if s: return True, s + ["(review, 0 pts)"]
    return False, []

def _content_words(s):
    return set(w for w in re.findall(r"[a-z]{4,}", s.lower()) if w not in FUNCTION_WORDS)

def c_restated_thesis_closer(C):
    if len(C["paras"]) < 2: return False, []
    opening = C["headings"][0] if C["headings"] else C["paras"][0]
    closing = C["paras"][-1]
    starts = bool(re.match(SUMMARY_LEAD_RX, closing, re.I))
    o, c = _content_words(opening), _content_words(closing)
    inter = len(o & c); denom = max(1, min(len(o), len(c)))
    overlap = round(inter/denom, 2) if o and c else 0
    if starts and overlap >= 0.5 and len(o) >= 3:
        return True, [f"overlap {overlap} + summary lead (review, 0 pts)"]
    return False, []

def c_context_leak_copy(C):
    n1 = count_matches(C["text"], CONTEXT_NEVER_RX)
    n2 = count_matches(C["text"], CONTEXT_BUILT_RX)
    n3 = count_matches(C["text"], r"\bno\s+[a-z][^,.?!]{1,25},\s*no\s+[a-z][^,.?!]{1,25},\s*just\s+")
    n4 = count_matches(C["text"], TAGLINE_RX)
    if n1 + n2 + n3 + n4 >= 1:
        return True, [f"never-leaves:{n1} built/written:{n2} no-x-no-y:{n3} tagline:{n4} (review, 0 pts)"]
    return False, []

def c_trailing_participial_clauses(C):
    n = count_matches(C["text"], PARTICIPIAL_RX)
    if n >= 3 and C["wc"] >= 300:
        return True, [f"{n} trailing -ing clauses"] + uniq_samples(C["text"], PARTICIPIAL_RX, 2)
    return False, []

def c_sentence_length_uniformity(C):
    src = " ".join(C["paras"]) if C["paras"] else C["text"]
    cleaned = re.sub(r"\b(?:Mr|Mrs|Ms|Dr|Prof|Sr|Jr|vs|etc|e\.g|i\.e|Inc|Ltd|Co)\.", "_", src, flags=re.I)
    lens = [len(s.split()) for s in re.split(r"[.!?]+(?:\s+|$)", cleaned) if len(s.split()) >= 3]
    if len(lens) < 15: return False, ["<15 sentences — stats only"]
    mean = sum(lens)/len(lens)
    sd = math.sqrt(sum((x-mean)**2 for x in lens)/len(lens))
    cv = round(sd/mean, 3) if mean else 0
    return False, [f"n={len(lens)} mean={mean:.1f} cv={cv} (stats only, never triggers)"]

def c_numbers_as_words(C):
    ev = []
    for h in C["headings"]:
        if re.search(r"\b(one|two|three|four|five|six|seven|eight|nine|ten)\b", h, re.I) and \
           re.search(r"step|number|reason|way|tip|rule|phase|stage|part", h, re.I):
            ev.append(h[:80])
    for b in C["links"]:
        if re.search(r"\b(one|two|three)\b", b["text"], re.I): ev.append("link: " + b["text"][:60])
    if ev: return True, ev[:3] + ["[OURS]"]
    return False, []

def c_noun_stack_titles(C):
    for h in C["headings"]:
        ws = re.findall(r"[A-Za-z']+", h)
        if len(ws) >= 6 and not any(w.lower() in FINITE_VERBS for w in ws):
            nouns = len(NOUN_SUFFIX_RX.findall(h))
            if nouns >= 2: return True, [h[:90] + " [OURS]"]
    return False, []

def c_lucide_default_icons(C):
    raw = C["raw_html"] or ""
    if LUCIDE_RX.search(raw):
        return True, ["lucide reference in markup [OURS]"]
    return False, []

PATTERNS = [
    ("buzzword_density",7,"AI buzzword density",c_buzzword_density,True),
    ("em_dash_overload",2,"Em-dash overload (co-occurrence gated)",c_em_dash_overload,True),
    ("antithesis_construction",6,"Not-just-X antithesis",c_antithesis_construction,True),
    ("bare_antithesis",0,"Bare antithesis (review)",c_bare_antithesis,True),
    ("filler_openers",5,"Generic filler openers",c_filler_openers,True),
    ("formulaic_closers",4,"Essay-style closers",c_formulaic_closers,True),
    ("rule_of_three",4,"Rule-of-three tricolons (co-occurrence gated)",c_rule_of_three,True),
    ("whether_youre",3,"Whether-you're-or construction",c_whether_youre,True),
    ("emoji_bullet_headers",3,"Emoji-prefixed bullets/headers",c_emoji_bullet_headers,True),
    ("emoji_heading_ratio",0,"Emoji heading ratio (review)",c_emoji_heading_ratio,True),
    ("hidden_tag_characters",0,"Hidden tag chars (review)",c_hidden_tag_characters,False),
    ("invisible_characters",0,"Invisible chars (review)",c_invisible_characters,False),
    ("fake_bold_math_alnum",4,"Fake-bold math alphanumerics",c_fake_bold_math_alnum,False),
    ("chatbot_markup_leak",0,"Chatbot markup leak (review)",c_chatbot_markup_leak,False),
    ("chatbot_reply_residue",0,"Chatbot reply residue (review)",c_chatbot_reply_residue,False),
    ("ai_referral_utm_links",0,"AI referral UTM (review)",c_ai_referral_utm_links,False),
    ("unfilled_placeholders",0,"Unfilled placeholders (review)",c_unfilled_placeholders,False),
    ("leaked_markdown",0,"Leaked markdown (review)",c_leaked_markdown,False),
    ("structural_fake_social_proof",0,"Fake social proof (review)",c_structural_fake_social_proof,False),
    ("announced_structure",0,"Announced structure (review)",c_announced_structure,True),
    ("restated_thesis_closer",0,"Restated thesis (review)",c_restated_thesis_closer,True),
    ("context_leak_copy",0,"Context leak (review)",c_context_leak_copy,True),
    ("trailing_participial_clauses",0,"Trailing participials (review)",c_trailing_participial_clauses,True),
    ("sentence_length_uniformity",0,"Sentence uniformity (stats only)",c_sentence_length_uniformity,True),
    ("numbers_as_words",2,"Numbers as words [OURS]",c_numbers_as_words,True),
    ("noun_stack_titles",2,"Noun-stack headlines [OURS]",c_noun_stack_titles,True),
    ("lucide_default_icons",2,"Lucide-default icons [OURS]",c_lucide_default_icons,False),
]
PAT_FN = {pid: fn for pid, _, _, fn, _ in PATTERNS}
STATISTICAL = {pid for pid, _, _, _, st in PATTERNS if st}
COOCCURRENCE_GATED = {"em_dash_overload", "rule_of_three"}

FIX = {
    "buzzword_density": "Swap each flagged buzzword for the concrete noun or number it hides.",
    "em_dash_overload": "Replace 4 of 5 em-dashes with periods or commas; keep one per page max.",
    "antithesis_construction": "Say what it IS directly; delete the 'not just X' frame.",
    "filler_openers": "Delete the opener; start with the fact.",
    "formulaic_closers": "End with the next action, not a summary of the essay.",
    "rule_of_three": "Keep one tricolon per page; turn the rest into plain sentences.",
    "whether_youre": "Address one reader; cut the whether/or span.",
    "emoji_bullet_headers": "Replace list emojis with real bullets or numbered steps.",
    "fake_bold_math_alnum": "Use real <strong> markup; delete the Unicode fake-bold.",
    "numbers_as_words": "Write digits: '3 steps', not 'three steps'.",
    "noun_stack_titles": "Rewrite the headline as verb + outcome for one reader.",
    "lucide_default_icons": "Swap the default icon set for one with a point of view.",
}

def tier_of(score):
    for edge, name in TIERS:
        if score <= edge: return name
    return TIERS[-1][1]

def load_input(inp):
    # Same sink-side rule as grade_content/grade_design: http(s) to urlopen,
    # anything else with a scheme is refused, scheme-less paths are files.
    from urllib.parse import urlsplit
    scheme = urlsplit(inp).scheme.lower()
    if scheme and scheme not in ("http", "https"):
        raise ValueError(f"refusing non-http(s) URL scheme: {scheme}")
    if scheme in ("http", "https"):
        req = urllib.request.Request(inp, headers={"User-Agent": "CASS/1 (static audit)"})
        with urllib.request.urlopen(req, timeout=15) as r:  # nosec B310
            return r.read(500000).decode("utf-8", "replace")
    with open(inp, encoding="utf-8", errors="replace") as f: return f.read()

def _pub(res):
    # JSON shows issues only: clean (0) and unscorable ("unknown") entries
    # are omitted from ratings/evidence. Nothing else changes.
    r = dict(res)
    ratings = r.get("ratings", {})
    r["ratings"] = {k: v for k, v in ratings.items() if v not in (0, "unknown")}
    ev = r.get("evidence", {})
    r["evidence"] = {k: v for k, v in ev.items() if k in r["ratings"]}
    return r


def score_page(inp):
    raw = load_input(inp)
    X = extract_text(raw)
    wc = len(re.findall(r"[A-Za-z']+", X["text"]))
    if wc < 30:
        return {"input": inp, "status": "not_scored", "reason": f"only {wc} words", "cass": None}
    C = dict(X, wc=wc)
    ratings, evidence = {}, {}
    stat_hits = set()
    for pid, wt, _name, _fn, st in PATTERNS:
        try: hit, ev = PAT_FN[pid](C)
        except Exception as e: hit, ev = False, [f"check error (counted as miss): {e}"]
        if st and wc < 150:
            evidence[pid] = ["statistical, gated: <150 words (unknown)"]
            ratings[pid] = "unknown"
        elif st and wc < 300:
            ratings[pid] = 1 if hit else 0
            if hit or ev:
                evidence[pid] = ev[:3] + (["(half weight: 150-299 words)"] if hit else [])
                if hit: stat_hits.add(pid)
        else:
            ratings[pid] = 1 if hit else 0
            if hit or ev:
                evidence[pid] = ev[:3]
                if hit:
                    if st: stat_hits.add(pid)
    other_stat = any(p in stat_hits for p in stat_hits if p not in COOCCURRENCE_GATED)
    points = 0.0
    for pid, wt, _name, _fn, st in PATTERNS:
        if ratings.get(pid) != 1 or wt == 0: continue
        w = wt * 0.5 if (st and wc < 300) else wt
        if pid in COOCCURRENCE_GATED and not other_stat: w = 0
        points += w
    score = max(0, min(100, round(points)))
    return {"input": inp, "status": "scored", "cass": score, "tier": tier_of(score),
        "method": "pure prose analysis, stdlib only; weights verbatim slop-detect copy-axis v2026.11 except [OURS]",
        "credits": "pattern table + weights: ravidsrk/slop-detect (MIT); OURS: 3 added checks",
        "ratings": ratings, "evidence": evidence,
        "stats": {"words": wc, "paras": len(X["paras"]), "headings": len(X["headings"]),
                  "prose_confidence": "high" if wc >= 300 else ("low" if wc >= 150 else "thin")}}

def slug(inp):
    s = re.sub(r"^https?://", "", inp).lower()
    return (re.sub(r"[^a-z0-9]+", "-", s).strip("-") or "page")[:60]

def main():
    ap = argparse.ArgumentParser(description="CASS v1 copy slop scorer")
    ap.add_argument("input"); ap.add_argument("--out", default=".")
    ap.add_argument("--max-slop", type=float, default=None,
                    help="CI gate: exit 2 when the score exceeds N (slop direction: higher = worse)")
    a = ap.parse_args()
    try: res = score_page(a.input)
    except FileNotFoundError:
        res = {"input": a.input, "status": "not_scored", "reason": "file not found", "cass": None}
    except IsADirectoryError:
        res = {"input": a.input, "status": "not_scored", "reason": "is a directory, not a file", "cass": None}
    except Exception as e:
        res = {"input": a.input, "status": "not_scored", "reason": f"{type(e).__name__}: {e}", "cass": None}
    os.makedirs(a.out, exist_ok=True)
    jp = os.path.join(a.out, slug(a.input) + "-copy.json")
    with open(jp, "w") as f: json.dump(_pub(res), f, indent=2)
    if res.get("status") != "scored":
        mp = os.path.join(a.out, slug(a.input) + "-copy.md")
        with open(mp, "w") as f: f.write(f"# CASS: {a.input}\n\n**{res['status']}** — {res.get('reason','')}\n")
        print(json.dumps({"status": res["status"], "reason": res.get("reason")}))
        return
    rows = [(pid, wt, name) for pid, wt, name, _, _ in PATTERNS if res["ratings"].get(pid) == 1]
    rows.sort(key=lambda r: -r[1])
    L = [f"# Copy {res['cass']}/100 — {res['tier']} ({a.input})",
         "_(axis: Copy, machine key `cass`)_", "",
         f"*{res['method']}*",
         f"Words: {res['stats']['words']} | paras: {res['stats']['paras']} | headings: {res['stats']['headings']} | confidence: {res['stats']['prose_confidence']}", "",
         "## Fix first (worst first)"]
    for pid, wt, name in rows:
        if wt == 0: continue
        wc = res["stats"]["words"]
        stat_hits = {p for p, _, _, _, st in PATTERNS if st and res["ratings"].get(p) == 1}
        other_stat = any(p not in COOCCURRENCE_GATED for p in stat_hits)
        eff = wt * 0.5 if wc < 300 else wt
        if pid in COOCCURRENCE_GATED and not other_stat: eff = 0
        tag = f"+{eff:g}" + (" (half weight)" if eff != wt and not (pid in COOCCURRENCE_GATED and not other_stat) else "") + (" (gated to 0: no co-occurring hit)" if pid in COOCCURRENCE_GATED and not other_stat else "")
        L.append(f"- **{name}** ({tag}): {FIX.get(pid,'')} Evidence: " + "; ".join(res["evidence"].get(pid, [])))
    L += ["", "## Review-status hits (0 pts, watch list)"]
    rev = [(pid, name) for pid, wt, name in rows if wt == 0]
    L += [f"- {name}: " + "; ".join(res["evidence"].get(pid, [])) for pid, name in rev] or ["- none"]
    L += ["", "## Coverage notes",
        "- Prose gates verbatim: <150 words statistical unknown; 150-299 half weight; >=300 full.",
        "- em_dash + rule_of_three are co-occurrence gated (decaying): zeroed with no other statistical hit.",
        "- sentence_uniformity reports stats only, never triggers (verbatim).",
        "- excess_vocab_log_odds not ported (needs corpus fixture). unicode_artifacts retired upstream (skipped)."]
    with open(os.path.join(a.out, slug(a.input) + "-copy.md"), "w") as f: f.write("\n".join(L) + "\n")
    print(json.dumps({"cass": res["cass"], "tier": res["tier"], "json": jp}))
    if a.max_slop is not None and (res.get("cass") or 0) > a.max_slop: return 2
    return 0

if __name__ == "__main__":
    import sys; sys.exit(main())