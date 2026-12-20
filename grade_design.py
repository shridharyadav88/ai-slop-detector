#!/usr/bin/env python3
"""VASS v1 — deterministic visual/UI slop scorer. Static HTML+CSS analysis, stdlib only.

Usage: python3 grade_design.py INPUT [--out DIR]
  INPUT: local .html file or http(s) URL. Writes <slug>-visual.json + <slug>-visual.md.

Score = sum of triggered pattern weights, capped 0-100. Tiers: Clean 0-9 / Mild 10-27 / Heavy 28+.
Pattern IDs + weights are verbatim from slop-detect spec/patterns.md v2026.11 (MIT,
ravidsrk/slop-detect); review-status items ship at weight 0 (reported, no points).
Ours are marked [OURS] with conservative documented weights.
Copy-in-UI overlaps our generic_ai dim; geometry needing a real renderer is out of scope.
"""
import argparse, colorsys, json, math, os, re, sys, urllib.request
import urllib.parse
from html.parser import HTMLParser


_re_sub = re.compile('/\\*.*?\\*/', re.S)

VERSION = "vass-1"
TIERS = [(9, "Clean"), (27, "Mild"), (100, "Heavy")]
VOID = {"area","base","br","col","embed","hr","img","input","link","meta","param","source","track","wbr"}
INHERITED = {"font-family","color","text-align","line-height"}
NAMED = {"white":(255,255,255),"black":(0,0,0),"red":(255,0,0),"green":(0,128,0),"lime":(0,255,0),
"blue":(0,0,255),"yellow":(255,255,0),"amber":(255,191,0),"orange":(255,165,0),"purple":(128,0,128),
"violet":(238,130,238),"indigo":(75,0,130),"pink":(255,192,203),"grey":(128,128,128),"gray":(128,128,128),
"silver":(192,192,192),"maroon":(128,0,0),"olive":(128,128,0),"teal":(0,128,128),"navy":(0,0,128),
"beige":(245,245,220),"ivory":(255,255,240),"cream":(255,253,208),"transparent":None}
SLOP_FONTS = {"inter","geist","space grotesk","plus jakarta sans","dm sans","general sans","satoshi",
"cal sans","switzer","clash display","manrope","instrument serif"}
SLOP_FONTS_2026 = {"syne","fraunces","outfit","sora","playfair display","playfair","lora","dm serif",
"jetbrains mono","fira code"}
MONO_FONTS = {"jetbrains mono","fira code","geist mono","space mono","ibm plex mono","ui-monospace","monospace"}
CARD_RX = re.compile(r"card|feature|tile|panel|plan|price|testimon|bento|step", re.I)
EMOJI_RX = re.compile("[\U0001F300-\U0001FAFF\u2600-\u27BF\u2B00-\u2BFF\uFE0F]")
CTA_A, CTA_B = "get started", ("learn more", "learn more")
UI_SLOP_WORDS = ["delve","tapestry","furthermore","moreover","moreover,","seamless","seamlessly","unlock",
"supercharge","game-changer","game changer","revolutionary","cutting-edge","cutting edge","elevate",
"leverage","landscape","embark","i hope","let me know","certainly","as an ai"]
SCAFFOLD_RX = re.compile(r"Vite \+ React|Create Next App|Edit src/App|React App|Lovable|lovable\.dev|Made with (Lovable|v0|Bolt)", re.I)

class Node:
    __slots__ = ("tag","attrs","classes","id","parent","children","text")
    def __init__(self, tag, attrs, parent):
        self.tag = tag; self.attrs = attrs
        self.classes = set((attrs.get("class","")).split()); self.id = attrs.get("id","")
        self.parent = parent; self.children = []; self.text = []

class TreeBuilder(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True); self.root = Node("root",{},None); self.cur = self.root
    def handle_starttag(self, tag, attrs):
        a = {k.lower(): (v or "") for k,v in attrs}
        n = Node(tag.lower(), a, self.cur); self.cur.children.append(n)
        if tag.lower() not in VOID: self.cur = n
    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        if tag.lower() not in VOID and self.cur.tag == tag.lower(): self.cur = self.cur.parent
    def handle_endtag(self, tag):
        t = tag.lower(); n = self.cur
        while n is not None and n.tag != "root" and n.tag != t: n = n.parent
        if n is not None and n.tag == t: self.cur = n.parent
    def handle_data(self, data):
        if data.strip(): self.cur.text.append(data)

def walk(n):
    yield n
    for c in n.children: yield from walk(c)

def node_text(n):
    return " ".join(n.text)

def subtree_text(n):
    parts = list(n.text)
    for c in n.children: parts.append(subtree_text(c))
    return " ".join(p for p in parts if p)

# ---------- CSS ----------
def strip_comments(css): return _re_sub.sub(' ', css)

def extract_at_blocks(css, name):
    out = {}; idx = 0
    rx = re.compile(r"@" + name + r"\s+([\w-]+)\s*\{", re.I)
    while True:
        m = rx.search(css, idx)
        if not m: break
        depth, i, start = 1, m.end(), m.end()
        while i < len(css) and depth:
            if css[i] == "{": depth += 1
            elif css[i] == "}": depth -= 1
            i += 1
        out[m.group(1)] = css[start:i-1]; idx = i
    return out

def flatten_media(css):
    out, idx = [], 0
    rx = re.compile(r"@media[^{]*\{", re.I)
    while True:
        m = rx.search(css, idx)
        if not m: break
        out.append(css[idx:m.start()])
        depth, i, start = 1, m.end(), m.end()
        while i < len(css) and depth:
            if css[i] == "{": depth += 1
            elif css[i] == "}": depth -= 1
            i += 1
        out.append(css[start:i-1]); idx = i
    out.append(css[idx:]); return " ".join(out)

def parse_rules(css):
    css = flatten_media(strip_comments(css))
    css = re.sub(r"@keyframes[\s\S]*?\{(?:[^{}]|\{[^{}]*\})*\}", " ", css, flags=re.I)
    rules = []
    for chunk in css.split("}"):
        if "{" not in chunk: continue
        sel, decl = chunk.split("{", 1)
        props = {}
        for d in decl.split(";"):
            if ":" in d:
                k, v = d.split(":", 1); props[k.strip().lower()] = v.strip()
        if props:
            for s in sel.split(","):
                s = s.strip()
                if s and not s.startswith("@"): rules.append((s, props))
    return rules

def parse_inline(style):
    props = {}
    for d in (style or "").split(";"):
        if ":" in d:
            k, v = d.split(":", 1); props[k.strip().lower()] = v.strip()
    return props

SEL_RX = re.compile(r"([a-zA-Z][\w-]*)|(\.[\w-]+)|(#[\w-]+)|(\*)")

def match_simple(sel, node):
    sel = sel.strip()
    if not sel: return False
    base = re.split(r":{1,2}", sel)[0]
    if base in ("", "*"): pass
    else:
        for tok in SEL_RX.findall(base):
            tag, cls, ident, star = tok
            if tag and node.tag != tag.lower(): return False
            if cls and cls[1:].lower() not in {c.lower() for c in node.classes}: return False
            if ident and node.id != ident[1:]: return False
    return True

def match_selector(sel, node):
    hover = ":hover" in sel
    core = sel.replace(":hover", "")
    parts = [p for p in re.split(r"\s*>\s*|\s+", core.strip()) if p]
    if not parts: return False, hover
    if not match_simple(parts[-1], node): return False, hover
    anc = node.parent
    for p in reversed(parts[:-1]):
        while anc is not None and anc.tag != "root" and not match_simple(p, anc): anc = anc.parent
        if anc is None or anc.tag == "root": return False, hover
        anc = anc.parent
    return True, hover

def specificity(sel):
    return sel.count("#")*100 + sel.count(".")*10 + len(SEL_RX.findall(re.split(r":{1,2}", sel)[0]))

class Sheet:
    def __init__(self, rules):
        self.rules = rules; self.memo = {}; self.varmap = {}
        for sel, props in rules:
            if re.search(r"(^|[\s,>])(:root|html|body|\*)($|[\s,>:.#\[])", sel):
                for k, v in props.items():
                    if k.startswith("--"): self.varmap[k] = v
    def _resolve_vars(self, value, depth=0):
        if not value or "var(" not in value or depth > 5: return value
        def sub(m):
            name = "--" + m.group(1)
            fb = m.group(2)
            rep = self.varmap.get(name, fb if fb is not None else "")
            return self._resolve_vars(rep, depth+1)
        return re.sub(r"var\(\s*--([\w-]+)\s*(?:,\s*(.*?))?\)", sub, value)
    def specified(self, node, prop):
        inl = parse_inline(node.attrs.get("style",""))
        if prop in inl: return self._resolve_vars(inl[prop])
        best, bw = None, -1
        for i,(sel,props) in enumerate(self.rules):
            if prop not in props: continue
            ok,_ = match_selector(sel, node)
            if ok:
                w = specificity(sel)*100000 + i
                if w >= bw: best, bw = props[prop], w
        return self._resolve_vars(best) if best else None
    def computed(self, node, prop):
        key = (id(node), prop)
        if key in self.memo: return self.memo[key]
        v = self.specified(node, prop)
        if v is None and prop in INHERITED and node.parent is not None and node.parent.tag != "root":
            v = self.computed(node.parent, prop)
        self.memo[key] = v; return v

# ---------- color ----------
def parse_color(s):
    if not s: return None
    s = s.strip().lower()
    if s in NAMED: return NAMED[s]
    m = re.match(r"#([0-9a-f]{3}|[0-9a-f]{6})\b", s)
    if m:
        h = m.group(1)
        if len(h) == 3: h = "".join(c*2 for c in h)
        return (int(h[0:2],16), int(h[2:4],16), int(h[4:6],16))
    m = re.match(r"rgba?\(([^)]+)\)", s)
    if m:
        p = [x.strip() for x in m.group(1).replace("/",",").split(",") if x.strip()]
        try:
            rgb = []
            for x in p[:3]:
                rgb.append(int(float(x[:-1])*255/100) if x.endswith("%") else int(float(x)))
            return tuple(max(0,min(255,v)) for v in rgb)
        except ValueError: return None
    m = re.match(r"hsla?\(([^)]+)\)", s)
    if m:
        try:
            p = [x.strip() for x in m.group(1).replace("/",",").split(",")]
            h = float(p[0].rstrip("deg")) % 360
            ss = float(p[1].rstrip("%"))/100 if len(p)>1 else 0
            ll = float(p[2].rstrip("%"))/100 if len(p)>2 else 0
            r,g,b = colorsys.hls_to_rgb(h/360, ll, ss)
            return (round(r*255), round(g*255), round(b*255))
        except (ValueError, IndexError): return None
    return None

def hue_deg(rgb):
    r,g,b = (c/255 for c in rgb)
    return colorsys.rgb_to_hls(r,g,b)[0]*360

def luminance(rgb):
    def f(c):
        c /= 255
        return c/12.92 if c <= 0.03928 else ((c+0.055)/1.055)**2.4
    r,g,b = (f(c) for c in rgb)
    return 0.2126*r + 0.7152*g + 0.0722*b

def contrast(a, b):
    la, lb = luminance(a), luminance(b)
    hi, lo = max(la,lb), min(la,lb)
    return (hi+0.05)/(lo+0.05)

def first_color(value):
    if not value: return None
    for tok in re.findall(r"#[0-9a-fA-F]{3,6}\b|rgba?\([^)]+\)|hsla?\([^)]+\)|\b[a-z]+\b", value):
        c = parse_color(tok)
        if c: return c
    return None

def font_stack(value):
    if not value: return []
    return [f.strip().strip("\"'").lower() for f in value.split(",") if f.strip()]

def resolve_px(value, node, sheet, root_px=16.0):
    if not value: return None
    v = value.strip().lower()
    try:
        if v.endswith("px"): return float(v[:-2])
        if v.endswith("pt"): return float(v[:-2])*1.333
        if v.endswith("rem"): return float(v[:-3])*root_px
        if v.endswith("em"):
            p = sheet.computed(node.parent, "font-size") if node.parent else None
            base = resolve_px(p, node.parent, sheet, root_px) if p else root_px
            return float(v[:-2])*(base or root_px)
        if v.endswith("%"):
            p = sheet.computed(node.parent, "font-size") if node.parent else None
            base = resolve_px(p, node.parent, sheet, root_px) if p else root_px
            return float(v[:-1])/100*(base or root_px)
        return float(v)
    except (ValueError, TypeError): return None

# ---------- input ----------
def fetch(url, cap=200000):
    # Sink-side scheme allowlist: only http(s) ever reaches urlopen, even if
    # a caller passes something unexpected. (Callers already gate; this is
    # the guarantee Bandit audits for.)
    if urllib.parse.urlsplit(url).scheme.lower() not in ("http", "https"):
        raise ValueError("fetch refuses non-http(s) URL")
    req = urllib.request.Request(url, headers={"User-Agent":"VASS/1 (static audit)"})
    with urllib.request.urlopen(req, timeout=15) as r:  # nosec B310
        return r.read(cap+1)[:cap].decode("utf-8", "replace")

def load_input(inp):
    base, sheets, skipped = None, [], 0
    if re.match(r"https?://", inp):
        raw = fetch(inp); base = inp
    else:
        with open(inp, encoding="utf-8", errors="replace") as f: raw = f.read()
        base = "file://" + os.path.abspath(os.path.dirname(inp)) + "/"
    tb = TreeBuilder(); tb.feed(raw)
    css_parts, links = [], []
    for n in walk(tb.root):
        if n.tag == "style":
            css_parts.append(subtree_text(n))
        if n.tag == "link" and "stylesheet" in n.attrs.get("rel", "").lower():
            links.append(n.attrs.get("href", ""))
    for href in links[:5]:
        try:
            u = urllib.parse.urljoin(base, href)
            if u.startswith("http"):
                sheets.append(fetch(u))
            elif u.startswith("file://"):
                p = urllib.parse.urlparse(u).path
                if os.path.isfile(p) and os.path.getsize(p) < 200000:
                    with open(p, encoding="utf-8", errors="replace") as f: sheets.append(f.read())
                else: skipped += 1
            else: skipped += 1
        except Exception: skipped += 1
    if len(links) > 5: skipped += len(links) - 5
    css_parts.extend(sheets)
    css_text = "\n".join(css_parts)
    return raw, base, css_text, skipped, len(links)

def inline_bg_translucent(n, sheet):
    bg = sheet.specified(n, "background") or sheet.specified(n, "background-color") or ""
    m = re.search(r"rgba?\(([^)]+)\)", bg, re.I)
    if not m: return False
    parts = [p.strip() for p in re.split(r"[,/]", m.group(1))]
    if len(parts) < 4: return False
    a = parts[3]
    try:
        av = float(a.rstrip("%")) / (100 if "%" in a else 1)
        return 0 <= av <= 0.8
    except ValueError: return False

def build_ctx(raw, base, css_text):
    tb = TreeBuilder(); tb.feed(raw)
    root = tb.root
    rules = parse_rules(css_text)
    sheet = Sheet(rules)
    for _tb in extract_at_blocks(strip_comments(css_text), "theme").values():
        for _d in _tb.split(";"):
            if ":" in _d:
                _k, _v = _d.split(":", 1)
                if _k.strip().startswith("--"): sheet.varmap.setdefault(_k.strip(), _v.strip())
    keyframes = extract_at_blocks(strip_comments(css_text), "keyframes")
    nodes = list(walk(root))
    texts = [(n, subtree_text(n)) for n in nodes if n.tag not in ("script", "style")]
    full_text = " ".join(t for _, t in texts)
    title = ""
    for n in nodes:
        if n.tag == "title": title = subtree_text(n).strip()
    h1s = [n for n in nodes if n.tag == "h1"]
    h23 = [n for n in nodes if n.tag in ("h2", "h3")]
    details = [n for n in nodes if n.tag == "details"]
    cards = [n for n in nodes if n.tag in ("div","section","article","li","a") and CARD_RX.search(" ".join(n.classes) + " " + n.attrs.get("class",""))]
    avatars = [n for n in nodes if n.tag in ("div","span") and re.search(r"avatar|testimonial", " ".join(n.classes)+" "+n.attrs.get("class",""), re.I)]
    font_chars, slop_chars = 0, 0
    for n in nodes:
        t = "".join(n.text).strip()
        if not t: continue
        fam = (sheet.computed(n, "font-family") or "").lower()
        stack = font_stack(fam)
        font_chars += len(t)
        if stack and (stack[0] in SLOP_FONTS or stack[0].split()[0] in {"inter","geist"}):
            slop_chars += len(t)
    return {"root":root,"nodes":nodes,"texts":texts,"full_text":full_text,"css":css_text,
        "rules":rules,"sheet":sheet,"keyframes":keyframes,"title":title,"h1s":h1s,"h23":h23,
        "details":details,"cards":cards,"avatars":avatars,
        "font_share":(slop_chars/font_chars if font_chars else 0)}

def _sizes(ctx):
    out = []
    for n in ctx["nodes"]:
        if "".join(n.text).strip():
            px = resolve_px(ctx["sheet"].computed(n, "font-size"), n, ctx["sheet"])
            if px and 8 <= px <= 199: out.append(round(px,1))
    return out

def tracked(t, ls):
    if not ls.endswith("em"): return False
    try: return float(ls[:-2]) >= 0.06
    except ValueError: return False

def d_slop_fonts(ctx):
    if ctx["font_share"] >= 0.60:
        return True, [f"{ctx['font_share']*100:.0f}% of visible text in AI-default stack (primary-family static proxy)"]
    for h in ctx["h1s"]:
        stack = font_stack((ctx["sheet"].computed(h,"font-family") or "").lower())
        if stack and stack[0] in SLOP_FONTS:
            return True, ["hero H1 primary family: " + stack[0]]
    return False, []

def d_slop_fonts_2026(ctx):
    hits = [n for n in ctx["nodes"] if "".join(n.text).strip() and any(
        f in (ctx["sheet"].computed(n,"font-family") or "").lower() for f in SLOP_FONTS_2026)]
    return (bool(hits), [f"{len(hits)} nodes in 2026-default stack (review, 0 pts)"] if hits else [])

def d_purple_accent(ctx):
    ev = []
    for n in ctx["nodes"]:
        if n.tag not in ("a","button"): continue
        bg = ctx["sheet"].computed(n,"background") or ctx["sheet"].computed(n,"background-color") or ""
        if "gradient" in bg: continue
        c = first_color(bg)
        if c and 268 <= hue_deg(c) <= 312:
            ev.append(f"<{n.tag}> CTA purple bg {bg[:50]}")
    co = any(PAT_FN[k](ctx)[0] for k in PAT_FN if k not in ("purple_accent","slop_fonts"))
    if ev and co: return True, ev[:3]
    return False, []

def d_gradient_text(ctx):
    if "background-clip" in ctx["css"] and "text" in ctx["css"] and "gradient" in ctx["css"]:
        n = len(re.findall(r"background-clip\s*:\s*text", ctx["css"]))
        if n: return True, [f"{n}x background-clip:text with gradient"]
    return False, []

def d_gradient_backgrounds(ctx):
    gs = re.findall(r"(?:repeating-)?(?:linear|radial|conic)-gradient\(", ctx["css"])
    secs = [n for n in ctx["nodes"] if n.tag == "section"]
    if len(gs) >= 3 and len(secs) >= 2:
        return True, [f"{len(gs)} gradient declarations across {len(secs)} sections (static proxy for area rule)"]
    return False, []

def _stripe_hit(ctx, min_px, allow_bottom):
    ev = []
    for n in ctx["cards"]:
        st = parse_inline(n.attrs.get("style",""))
        props = dict(ctx["sheet"].specified(n, p) or "" for p in ())
        sides = {}
        for side in ("top","left","bottom" if allow_bottom else None):
            if side is None: continue
            v = st.get(f"border-{side}", "") + " " + (ctx["sheet"].specified(n, f"border-{side}") or "")
            m = re.search(r"(\d+)px", v)
            if m and int(m.group(1)) >= min_px and first_color(v):
                sides[side] = v.strip()[:60]
        if sides:
            role = n.attrs.get("role","")
            if role in ("alert","note","status"): continue
            ev.append(f"<{n.tag}>.{'.'.join(sorted(n.classes)[:2])} stripe {sides}")
    return ev

def d_accent_stripe(ctx):
    ev = _stripe_hit(ctx, 3, False)
    return (True, ev[:3]) if len(ev) >= 2 else (False, [])

def d_accent_stripe_2026(ctx):
    ev = _stripe_hit(ctx, 2, True)
    return (bool(ev), (ev[:3] or []) + ["(review, 0 pts)"] if ev else [])

def d_glassmorphism(ctx):
    ev = [f"<{n.tag}>.{'.'.join(sorted(n.classes)[:2])}" for n in ctx["nodes"]
          if "blur" in (ctx["sheet"].computed(n,"backdrop-filter") or "")
          and inline_bg_translucent(n, ctx["sheet"])]
    return (True, ev[:3]) if len(ev) >= 2 else (False, [])

def d_colored_glows(ctx):
    ev = []
    for n in ctx["nodes"]:
        bs = ctx["sheet"].computed(n,"box-shadow") or ""
        if not bs or bs.strip() in ("none",""): continue
        px = [int(x) for x in re.findall(r"(\d+)px", bs)]
        c = first_color(bs)
        if c and px and max(px) >= 24 and max(abs(c[0]-c[1]),abs(c[1]-c[2]),abs(c[0]-c[2])) > 40:
            ev.append(f"<{n.tag}> glow {bs[:60]}")
    return (True, ev[:3]) if ev else (False, [])

def d_centered_hero(ctx):
    for h in ctx["h1s"]:
        ta = (ctx["sheet"].computed(h,"text-align") or "").lower()
        px = resolve_px(ctx["sheet"].computed(h,"font-size"), h, ctx["sheet"])
        fam = (ctx["sheet"].computed(h,"font-family") or "").lower()
        if ta == "center" and px and px >= 28 and any(f in fam for f in SLOP_FONTS):
            return True, [f"H1 centered {px:.0f}px in slop stack"]
    return False, []

def d_hero_eyebrow_pill(ctx):
    ev = []
    for n in ctx["nodes"]:
        cls = " ".join(n.classes) + " " + n.attrs.get("class","")
        if not re.search(r"pill|badge", cls, re.I): continue
        t = subtree_text(n)
        if len(t) > 120: continue
        if re.search(r"new\b|beta|launch|introduc|announc|v\d|\bAI\b|\U0001F320|\u2728|\U0001F680", t):
            ev.append(f"pill '{t[:60]}'")
    return (True, ev[:3]) if ev else (False, [])

def d_eyebrow_label(ctx):
    heads = [h for h in ctx["h23"] if len(subtree_text(h)) < 200]
    n = 0
    for h in heads:
        sibs = h.parent.children if h.parent else []
        try: i = sibs.index(h)
        except ValueError: continue
        for s in sibs[max(0,i-2):i]:
            if s.tag in ("span","div","p","small"):
                t = subtree_text(s)
                ls = ctx["sheet"].computed(s,"letter-spacing") or ""
                if len(t) < 60 and (t.isupper() or tracked(t, ls)):
                    n += 1; break
    if heads and n/max(1,len(heads)) >= 0.6:
        return True, [f"{n}/{len(heads)} headings with eyebrow (review, 0 pts)"]
    return False, []

def d_perma_dark(ctx):
    bg = None
    for n in ctx["nodes"]:
        if n.tag in ("body","html"):
            v = ctx["sheet"].computed(n,"background") or ctx["sheet"].computed(n,"background-color") or ""
            c = first_color(v)
            if c: bg = c; break
    if not bg or luminance(bg) > 0.18: return False, []
    greys = 0; ps = [n for n in ctx["nodes"] if n.tag == "p" and len("".join(n.text)) >= 20]
    for p in ps[:50]:
        c = first_color(ctx["sheet"].computed(p,"color") or "")
        if c and 0.10 <= luminance(c) <= 0.45: greys += 1
    if len(ps) >= 5 and greys/max(1,len(ps)) >= 0.30:
        return True, [f"dark surface + {greys}/{len(ps)} mid-grey paragraphs"]
    return False, []

def d_icon_card_grid(ctx):
    for parent in ctx["nodes"]:
        kids = [c for c in parent.children if c in ctx["cards"]]
        if len(kids) >= 3:
            ok = 0
            for k in kids:
                flat = list(walk(k))
                if any(c.tag in ("svg","img") for c in flat[1:6]):
                    ok += 1
            if ok >= 3: return True, [f"{ok} sibling cards with top icons"]
    return False, []

def d_numbered_steps(ctx):
    for parent in ctx["nodes"]:
        kids = [c for c in parent.children if c.tag in ("div","li","section")]
        if len(kids) >= 3:
            heads = [subtree_text(k)[:20] for k in kids[:5]]
            if re.match(r"\s*1\b", heads[0] or "") and re.match(r"\s*2\b", heads[1] or "") and re.match(r"\s*3\b", heads[2] or ""):
                return True, ["1-2-3 step siblings: " + " | ".join(heads[:3])]
            if all(re.match(r"(?i)\s*step\s*[123]\b", h or "") for h in heads[:3]):
                return True, ["Step 1-2-3 siblings"]
    return False, []

def d_stat_banner(ctx):
    pat = re.compile(r"\d[\d,.]*\s*(?:k\+|M\+|B\+|\+|%|\bx\b)")
    for n in ctx["nodes"]:
        if n.tag in ("div","section"):
            t = subtree_text(n)
            if len(t) > 600: continue
            if len(pat.findall(t)) >= 3:
                return True, ["stat cluster: " + t[:90]]
    return False, []

def d_faq_accordion(ctx):
    if len(ctx["details"]) >= 3: return True, [f"{len(ctx['details'])} <details> accordions"]
    if re.search(r"(?i)frequently asked|FAQ", ctx["full_text"]) and ctx["details"]:
        return True, ["FAQ heading + details"]
    return False, []

def d_gradient_letter_avatars(ctx):
    ev = []
    for n in ctx["avatars"]:
        inner = "".join(n.text).strip()
        if not (1 <= len(inner) <= 3 and inner.isalpha()): continue
        if any(c.tag == "img" for c in walk(n)): continue
        bg = ctx["sheet"].computed(n,"background") or ctx["sheet"].computed(n,"background-color") or ""
        br = ctx["sheet"].computed(n,"border-radius") or ""
        if ("gradient" in bg or first_color(bg)) and ("50%" in br or "999" in br or "circle" in (n.attrs.get("class",""))):
            ev.append(f"initials '{inner}'")
    return (True, ev[:3]) if len(ev) >= 2 else (False, [])

def d_bento_grid(ctx):
    if re.search(r"bento", ctx["css"], re.I):
        return True, ["named bento grid in markup/CSS"]
    for n in ctx["nodes"]:
        if (ctx["sheet"].computed(n,"display") or "") == "grid":
            cols = ctx["sheet"].computed(n,"grid-template-columns") or ""
            if len(cols.split()) >= 2:
                kids = [c for c in n.children if c.tag == "div"]
                if len(kids) >= 5:
                    spans = {ctx["sheet"].computed(k,"grid-column") or "" for k in kids}
                    rnd = sum(1 for k in kids if (resolve_px(ctx["sheet"].computed(k,"border-radius"), k, ctx["sheet"]) or 0) >= 12)
                    if len(spans) >= 2 and rnd >= 4:
                        return True, [f"grid {len(kids)} children, {len(spans)} spans, {rnd} rounded"]
    return False, []

def d_aurora(ctx):
    blobs = 0
    for n in ctx["nodes"]:
        bg = ctx["sheet"].computed(n,"background") or ctx["sheet"].computed(n,"background-image") or ""
        bl = ctx["sheet"].computed(n,"filter") or ""
        if re.search(r"radial-gradient|conic-gradient", bg) and ("blur" in bl or "blur" in (n.attrs.get("style",""))):
            blobs += 1
    if blobs >= 2: return True, [f"{blobs} blurred gradient blobs"]
    return False, []

def d_ai_sparkle_badges(ctx):
    if re.search(r"(?i)sparkles[-_]?(icon|svg)|lucide-sparkles", ctx["css"] + ctx["full_text"]):
        return True, ["sparkles icon reference"]
    m = re.search(r".{0,40}(?:\u2728|\U0001F320|sparkle).{0,40}", ctx["full_text"], re.I)
    if m and len(subtree_text(ctx["root"])) > 0:
        return True, ["sparkle tell: ..." + m.group(0)[:80]]
    return False, []

def d_cream_default_bg(ctx):
    for n in ctx["nodes"]:
        if n.tag in ("body","html"):
            v = ctx["sheet"].computed(n,"background") or ctx["sheet"].computed(n,"background-color") or ""
            c = first_color(v)
            if c and min(c) >= 209 and c[0] >= c[1] >= c[2] and 6 <= (c[0]-c[2]) <= 48:
                return True, [f"warm off-white surface rgb{c}"]
    return False, []

def d_low_contrast(ctx):
    bg_rgb = None
    for n in ctx["nodes"]:
        if n.tag in ("body","html"):
            v = ctx["sheet"].computed(n,"background") or ctx["sheet"].computed(n,"background-color") or ""
            c = first_color(v)
            if c: bg_rgb = c; break
    if not bg_rgb: return False, []
    if not (luminance(bg_rgb) >= 0.6 or luminance(bg_rgb) <= 0.18): return False, []
    fails, total = 0, 0
    for n in ctx["nodes"]:
        if n.tag not in ("p","li","span","div","a") or len("".join(n.text)) < 20: continue
        px = resolve_px(ctx["sheet"].computed(n,"font-size"), n, ctx["sheet"])
        if px and px >= 24: continue
        c = first_color(ctx["sheet"].computed(n,"color") or "")
        if not c: continue
        total += 1
        if contrast(c, bg_rgb) < 4.5: fails += 1
    if fails >= 4 and total and fails/total >= 0.25:
        return True, [f"{fails}/{total} body blocks below WCAG AA 4.5:1 (vs nearest opaque ancestor bg)"]
    return False, []

def d_crushed_tracking(ctx):
    for n in ctx["nodes"]:
        if not "".join(n.text).strip(): continue
        px = resolve_px(ctx["sheet"].computed(n,"font-size"), n, ctx["sheet"])
        if not px or px < 28: continue
        ls = (ctx["sheet"].computed(n,"letter-spacing") or "").strip()
        if ls.endswith("em"):
            try:
                if float(ls[:-2]) <= -0.05:
                    return True, [f"<{n.tag}> {px:.0f}px tracking {ls}"]
            except ValueError: pass
    return False, []

def d_oversized_hero_h1(ctx):
    for h in ctx["h1s"]:
        px = resolve_px(ctx["sheet"].computed(h,"font-size"), h, ctx["sheet"])
        if px and px >= 72 and len(subtree_text(h)) >= 40:
            return True, [f"H1 {px:.0f}px, {len(subtree_text(h))} chars"]
    return False, []

def d_nested_cards(ctx):
    n = 0
    for c in ctx["cards"]:
        a = c.parent
        while a is not None and a.tag != "root":
            if a in ctx["cards"]: n += 1; break
            a = a.parent
    if n >= 3: return True, [f"{n} cards nested in card ancestors"]
    return False, []

def d_flat_type_hierarchy(ctx):
    sz = sorted(set(_sizes(ctx)))
    if len(sz) >= 3 and max(sz)/min(sz) < 2.0:
        return True, [f"sizes {sz[:8]} ratio {max(sz)/min(sz):.2f}"]
    return False, []

def d_scaffold_defaults(ctx):
    if SCAFFOLD_RX.search(ctx["title"] + " " + ctx["full_text"][:2000]):
        m = SCAFFOLD_RX.search(ctx["title"] + " " + ctx["full_text"][:2000])
        return True, ["scaffold default: " + (m.group(0)[:60] if m else "")]
    return False, []

def d_hero_accent_word(ctx):
    for h in ctx["h1s"]:
        for c in h.children:
            if c.tag in ("span","em","i") and "".join(c.text).strip():
                words = "".join(c.text).split()
                if 1 <= len(words) <= 3:
                    st = c.attrs.get("style","") + str(ctx["sheet"].specified(c,"color") or "") + str(ctx["sheet"].specified(c,"font-style") or "")
                    if first_color(st) or "italic" in st or "gradient" in (ctx["sheet"].specified(c,"background") or ""):
                        return True, [f"H1 accent span '{' '.join(words)}' (review, 0 pts)"]
    return False, []

def d_template_chrome_2026(ctx):
    feats = []
    if "backdrop-filter" in ctx["css"] and re.search(r"border-radius:\s*(999|50%)", ctx["css"]):
        feats.append("floating glass nav")
    if len(ctx["avatars"]) >= 3: feats.append("avatar stack")
    plans = [c for c in ctx["cards"] if re.search(r"(?i)plan|pricing|popular", " ".join(c.classes)+subtree_text(c)[:200])]
    if len(plans) >= 3: feats.append("3-tier pricing")
    if len(feats) >= 2: return True, [", ".join(feats) + " (review, 0 pts)"]
    return False, []

def d_uniform_radius_shadow(ctx):
    sigs = {}
    for c in ctx["cards"]:
        r = ctx["sheet"].computed(c,"border-radius") or ""
        b = ctx["sheet"].computed(c,"box-shadow") or ""
        if r.strip() not in ("","0","0px") and b.strip() not in ("","none"):
            sigs[(r.strip(),b.strip()[:40])] = sigs.get((r.strip(),b.strip()[:40]),0)+1
    for sig,cnt in sigs.items():
        if cnt >= 6: return True, [f"{cnt}x identical radius+shadow (review, 0 pts)"]
    return False, []

def d_editorial_cream_kit(ctx):
    cream,_ = d_cream_default_bg(ctx)
    serif_h1 = any("serif" in (ctx["sheet"].computed(h,"font-family") or "").lower() or
                   (ctx["sheet"].computed(h,"font-family") or "").lower() in ("georgia","playfair display","fraunces","lora","dm serif")
                   for h in ctx["h1s"])
    warm = re.search(r"#(b45309|d97706|c2410c|ea580c|a16207|92400e)|terracotta", ctx["css"], re.I)
    if cream and serif_h1 and warm: return True, ["cream + serif H1 + warm accent (review, 0 pts)"]
    return False, []

STAGES = [("hero",["hero","welcome","introducing"]),
    ("logos",["trusted by","backed by","our customers","logo"]),
    ("features",["feature","everything you need","why choose","benefits"]),
    ("steps",["how it works","getting started","step 1","3 steps"]),
    ("testimonials",["testimonial","loved by","what our","reviews","customers say"]),
    ("pricing",["pricing","plans","per month","most popular"]),
    ("faq",["faq","frequently asked"]),
    ("cta",["get started","start free","try free","join now","sign up"])]

def classify_sections(ctx):
    heads = []
    for n in ctx["nodes"]:
        if n.tag in ("section","div","footer","main") and n.parent is not None and n.parent.tag in ("body","root","main"):
            t = (subtree_text(n)[:400]).lower()
            if len(t) < 30: continue
            for i,(name,keys) in enumerate(STAGES):
                if any(k in t for k in keys):
                    heads.append((i,name)); break
    seen = []
    for i,name in heads:
        if not seen or seen[-1] != name: seen.append(name)
    order = [nm for nm, _ in STAGES]
    return seen, [order.index(s) for s in seen if s in order]

def d_template_page_order(ctx):
    seen, idx = classify_sections(ctx)
    if len(idx) >= 5 and all(idx[i] < idx[i+1] for i in range(len(idx)-1)):
        return True, ["canonical order: " + " > ".join(seen) + " (review, 0 pts)"]
    return False, []

def d_pulsing_status_badge(ctx):
    for name,body in ctx["keyframes"].items():
        if re.search(r"puls|ping", name, re.I) and "scale" in body:
            for n in ctx["nodes"]:
                cls = " ".join(n.classes)
                if re.search(r"badge|pill|status", cls, re.I) and len(subtree_text(n)) < 80:
                    return True, [f"pulsing badge anim:{name} (review, 0 pts)"]
    return False, []

def d_display_mono_heading(ctx):
    for h in ctx["h1s"] + [x for x in ctx["h23"] if x.tag == "h2"][:3]:
        px = resolve_px(ctx["sheet"].computed(h,"font-size"), h, ctx["sheet"])
        fam = (ctx["sheet"].computed(h,"font-family") or "").lower()
        if px and px >= 28 and any(m in fam for m in MONO_FONTS):
            return True, [f"mono display heading {px:.0f}px (review, 0 pts)"]
    return False, []

def d_chip_rainbow(ctx):
    hues = set()
    for n in ctx["nodes"]:
        cls = " ".join(n.classes)
        if re.search(r"chip|badge|pill|tag", cls, re.I) and len(subtree_text(n)) < 40:
            v = ctx["sheet"].computed(n,"background") or ctx["sheet"].computed(n,"background-color") or ctx["sheet"].computed(n,"color") or ""
            c = first_color(v)
            if c: hues.add(round(hue_deg(c)/25))
    if len(hues) >= 4: return True, [f"{len(hues)} hue bands (review, 0 pts)"]
    return False, []

def d_fake_macos_terminal(ctx):
    rows = {}
    for n in ctx["nodes"]:
        br = ctx["sheet"].computed(n,"border-radius") or ""
        w = resolve_px(ctx["sheet"].computed(n,"width"), n, ctx["sheet"])
        c = first_color(ctx["sheet"].computed(n,"background") or ctx["sheet"].computed(n,"background-color") or "")
        if "50%" in br and w and 4 <= w <= 18 and c:
            rows.setdefault(id(n.parent), []).append(c)
    for cols in rows.values():
        if len(cols) >= 3:
            hs = sorted(hue_deg(c) for c in cols[:3])
            if hs[0] < 30 < hs[1] < 90 < hs[2]:
                return True, ["macOS traffic-light dots (review, 0 pts)"]
    return False, []

def d_fake_logo_bar(ctx):
    m = re.search(r"(?i)trusted by|backed by|powering teams at", ctx["full_text"])
    if m:
        svgs = [n for n in ctx["nodes"] if n.tag == "svg"]
        if len(svgs) >= 4: return True, [f"logo strip + {len(svgs)} svg logos (review, 0 pts)"]
        seg = ctx["full_text"][m.start():m.start()+400]
        if len(re.findall(r"[A-Z][a-zA-Z]+(?:\s+[A-Z][a-zA-Z]+){0,2}", seg)) >= 4:
            return True, ["logo strip text logos (review, 0 pts)"]
    return False, []

def d_infinite_marquee(ctx):
    for name,body in ctx["keyframes"].items():
        if "translateX" in body and ("-50%" in body or "-100%" in body):
            return True, [f"marquee keyframes:{name} (review, 0 pts)"]
    if re.search(r"(?i)marquee|ticker", ctx["css"]) and "overflow" in ctx["css"]:
        return True, ["marquee/ticker track (review, 0 pts)"]
    return False, []

def d_fade_up_monoculture(ctx):
    if len(re.findall(r"(?i)fade[-_ ]?up", ctx["css"])) >= 6:
        return True, ["fade-up monoculture (review, 0 pts)"]
    n = 0
    for _sel,props in ctx["rules"]:
        tr = props.get("transition","") + props.get("animation","")
        if "translateY" in props.get("transform","") and "opacity" in tr: n += 1
    if n >= 6: return True, [f"{n} identical fade-up transitions (review, 0 pts)"]
    return False, []

def d_cursor_spotlight(ctx):
    if re.search(r"--(mouse|spotlight)-[xy]", ctx["css"]) and "radial-gradient" in ctx["css"]:
        return True, ["cursor spotlight vars (review, 0 pts)"]
    return False, []

def d_uniform_card_hover(ctx):
    hov = {}
    for sel,props in ctx["rules"]:
        if ":hover" in sel and ("transform" in props or "transition" in props):
            key = (props.get("transform",""), props.get("transition","")[:40])
            hov[key] = hov.get(key,0)+1
    if any(v >= 4 for v in hov.values()):
        return True, ["uniform card hover rules (review, 0 pts)"]
    return False, []

def d_section_template_repetition(ctx):
    tops = [n for n in ctx["nodes"] if n.tag == "section" and n.parent is not None and n.parent.tag in ("body","root","main")]
    if len(tops) >= 3:
        sigs = [tuple(c.tag for c in t.children if c.tag != "script") for t in tops]
        run = 1
        for i in range(1,len(sigs)):
            run = run+1 if sigs[i] and sigs[i] == sigs[i-1] else 1
            if run >= 3: return True, ["3+ identical section signatures (review, 0 pts)"]
    return False, []

def d_unthemed_browser(ctx):
    dark = False
    for n in ctx["nodes"]:
        if n.tag in ("body","html"):
            v = ctx["sheet"].computed(n,"background") or ctx["sheet"].computed(n,"background-color") or ""
            c = first_color(v)
            if c and luminance(c) <= 0.18: dark = True
    if dark and "color-scheme" not in ctx["css"]:
        return True, ["dark page, no color-scheme (review, 0 pts)"]
    return False, []

def d_tailwind_default_kit(ctx):
    kit = 0
    if re.search(r"cdn\.tailwindcss\.com|tailwindcss", ctx["full_text"][:5000] + ctx["css"][:1000], re.I):
        kit += 5
    utils = re.findall(r"\b(?:rounded-xl|bg-card|border-border|text-muted-foreground|shadow-sm|ring-1|backdrop-blur|px-6|py-24|max-w-7xl|mx-auto|grid-cols-3|gap-8|text-4xl|font-semibold|leading-tight)\b", ctx["full_text"])
    kit += len(set(utils))
    if kit >= 10: return True, [f"default-kit markers ({kit}) [OURS]"]
    return False, []

def d_generic_cta_duo(ctx):
    t = ctx["full_text"].lower()
    if CTA_A in t and any(b in t for b in CTA_B):
        return True, ["'Get started' + 'Learn more' CTA pair [OURS]"]
    return False, []

def d_emoji_ui_icons(ctx):
    n = 0; ev = []
    for node, t in ctx["texts"]:
        if node.tag in ("a","button","nav","h1","h2","h3","span") and EMOJI_RX.search(t):
            n += len(EMOJI_RX.findall(t)); ev.append(t[:50])
    if n >= 3: return True, [f"{n} emoji in UI chrome [OURS]"] + ev[:2]
    return False, []

def d_ui_copy_slop(ctx):
    ev = []
    for node, t in ctx["texts"]:
        if node.tag in ("a","button","label","small") and 3 < len(t) < 200:
            low = t.lower()
            if any(w in low for w in UI_SLOP_WORDS):
                ev.append(f"<{node.tag}> '{t[:70]}'")
    if len(ev) >= 2: return True, ev[:3] + ["[OURS]"]
    return False, []

def d_template_page_order_ours(ctx):
    seen, idx = classify_sections(ctx)
    if len(idx) >= 5 and all(idx[i] < idx[i+1] for i in range(len(idx)-1)):
        return True, ["canonical order: " + " > ".join(seen) + " [OURS]"]
    return False, []

def d_unthemed_dark_ours(ctx):
    dark = False
    for n in ctx["nodes"]:
        if n.tag in ("body","html"):
            v = ctx["sheet"].computed(n,"background") or ctx["sheet"].computed(n,"background-color") or ""
            c = first_color(v)
            if c and luminance(c) <= 0.18: dark = True
    if dark and "color-scheme" not in ctx["css"]:
        return True, ["dark page, no color-scheme [OURS]"]
    return False, []

PATTERNS = [
    ("slop_fonts",8,"AI-default font stack",d_slop_fonts),
    ("purple_accent",4,"VibeCode purple CTA",d_purple_accent),
    ("gradient_text",6,"Hero gradient text",d_gradient_text),
    ("gradient_backgrounds",4,"Gradient-heavy backgrounds",d_gradient_backgrounds),
    ("accent_stripe",6,"Colored card edge stripe",d_accent_stripe),
    ("glassmorphism",4,"Glassmorphism blur layers",d_glassmorphism),
    ("colored_glows",4,"Big colored box-shadow glows",d_colored_glows),
    ("centered_hero",4,"Centered hero in generic sans",d_centered_hero),
    ("hero_eyebrow_pill",5,"Eyebrow pill above hero",d_hero_eyebrow_pill),
    ("perma_dark_mode",4,"Perma dark + grey body",d_perma_dark),
    ("icon_card_grid",4,"Identical icon-topped cards",d_icon_card_grid),
    ("numbered_steps",3,"1-2-3 step sequence",d_numbered_steps),
    ("stat_banner",3,"Big-number stat banner",d_stat_banner),
    ("faq_accordion",2,"FAQ accordion",d_faq_accordion),
    ("gradient_letter_avatars",5,"Gradient-letter avatars",d_gradient_letter_avatars),
    ("bento_grid",4,"Bento-grid wall",d_bento_grid),
    ("aurora_mesh_gradient",5,"Aurora/mesh gradient blobs",d_aurora),
    ("ai_sparkle_badges",3,"AI sparkle badges",d_ai_sparkle_badges),
    ("cream_default_bg",7,"Cream default background",d_cream_default_bg),
    ("low_contrast_text",7,"Washed-out body text",d_low_contrast),
    ("crushed_tracking",5,"Crushed display tracking",d_crushed_tracking),
    ("oversized_hero_h1",4,"Oversized hero H1",d_oversized_hero_h1),
    ("nested_cards",4,"Cards nested in cards",d_nested_cards),
    ("flat_type_hierarchy",3,"Flat type hierarchy",d_flat_type_hierarchy),
    ("slop_fonts_2026",0,"2026 font stack (review)",d_slop_fonts_2026),
    ("accent_stripe_2026",0,"2px/bottom stripe (review)",d_accent_stripe_2026),
    ("eyebrow_label",0,"Eyebrow labels (review)",d_eyebrow_label),
    ("scaffold_defaults_unedited",0,"Scaffold defaults (review)",d_scaffold_defaults),
    ("hero_accent_word",0,"Hero accent word (review)",d_hero_accent_word),
    ("template_chrome_2026",0,"2026 template chrome (review)",d_template_chrome_2026),
    ("uniform_radius_shadow",0,"Uniform radius+shadow (review)",d_uniform_radius_shadow),
    ("editorial_cream_kit",0,"Editorial cream kit (review)",d_editorial_cream_kit),
    ("template_page_order",0,"Canonical section order (review)",d_template_page_order),
    ("pulsing_status_badge",0,"Pulsing status badge (review)",d_pulsing_status_badge),
    ("display_mono_heading",0,"Mono display heading (review)",d_display_mono_heading),
    ("chip_rainbow",0,"Chip rainbow (review)",d_chip_rainbow),
    ("fake_macos_terminal",0,"Fake macOS chrome (review)",d_fake_macos_terminal),
    ("fake_logo_bar",0,"Trusted-by logo strip (review)",d_fake_logo_bar),
    ("infinite_marquee_ticker",0,"Marquee ticker (review)",d_infinite_marquee),
    ("fade_up_monoculture",0,"Fade-up monoculture (review)",d_fade_up_monoculture),
    ("cursor_spotlight_gradient",0,"Cursor spotlight (review)",d_cursor_spotlight),
    ("uniform_card_hover",0,"Uniform card hover (review)",d_uniform_card_hover),
    ("section_template_repetition",0,"Repeated section templates (review)",d_section_template_repetition),
    ("unthemed_browser_surfaces",0,"Unthemed dark surfaces (review)",d_unthemed_browser),
    ("tailwind_default_kit",4,"Tailwind default kit [OURS]",d_tailwind_default_kit),
    ("generic_cta_duo",2,"Get-started/Learn-more pair [OURS]",d_generic_cta_duo),
    ("emoji_ui_icons",2,"Emoji as UI icons [OURS]",d_emoji_ui_icons),
    ("ui_copy_slop",4,"Buzzword microcopy [OURS]",d_ui_copy_slop),
    ("template_page_order_ours",4,"Canonical order, scored [OURS]",d_template_page_order_ours),
    ("unthemed_dark_ours",2,"Dark + no color-scheme [OURS]",d_unthemed_dark_ours),
]
PAT_FN = {pid: fn for pid, _, _, fn in PATTERNS}

FIX = {
    "slop_fonts": "Set a named type system (2 families max) in AGENTS.md; ban Inter/Geist/Roboto defaults.",
    "purple_accent": "Recolor primary CTAs to the brand hue; reserve violet for one deliberate moment or drop it.",
    "gradient_text": "Set the hero in one solid ink color; earn emphasis with size and layout, not clip-text.",
    "gradient_backgrounds": "Flatten section backgrounds to 1-2 solids; one gradient max, below the fold.",
    "accent_stripe": "Remove decorative edge stripes; keep colored edges for status (error/warning/action) only.",
    "glassmorphism": "Replace glass nav/cards with solid surfaces; keep blur for one overlay max.",
    "colored_glows": "Delete colored box-shadow glows; use a neutral shadow scale.",
    "centered_hero": "Left-align the hero, cut headline to <40 chars, set it in the brand face.",
    "hero_eyebrow_pill": "Kill the pill or keep one real status; badges work only when rare.",
    "perma_dark_mode": "Ship a light default or raise body text to real contrast.",
    "icon_card_grid": "Break the identical-cards row: vary layout, use real screenshots, cut one card.",
    "numbered_steps": "Rewrite steps as outcomes with verbs, not Step 1/2/3 labels.",
    "stat_banner": "Keep 1-2 stats that matter, with source and date; delete the vanity row.",
    "faq_accordion": "Fold real answers into the page; keep FAQ only for genuine objections.",
    "gradient_letter_avatars": "Use real photos, initials on solid brand color, or drop the avatars.",
    "bento_grid": "One bento moment per site max; elsewhere use a single-column or editorial layout.",
    "aurora_mesh_gradient": "Remove the blurred blobs; one flat hero background.",
    "ai_sparkle_badges": "Delete sparkle emoji/icons; name the feature in words.",
    "cream_default_bg": "Pick white or a deliberate tint — cream reads as the 2026 default now.",
    "low_contrast_text": "Raise body contrast to 4.5:1 minimum; test both themes.",
    "crushed_tracking": "Reset display tracking to >= -0.02em.",
    "oversized_hero_h1": "Cap H1 under 72px and say it in half the words.",
    "nested_cards": "Flatten to one card level; group with spacing and headings instead.",
    "flat_type_hierarchy": "Rebuild the scale so H1/body ratio >= 2 (e.g. 40/16).",
    "tailwind_default_kit": "Override the defaults: custom radius, shadow, and color tokens in the theme file.",
    "generic_cta_duo": "Rewrite CTAs as specific outcomes ('See pricing', 'Read the docs').",
    "emoji_ui_icons": "Replace emoji with the product icon set; one set, one size, one color.",
    "ui_copy_slop": "Rewrite flagged microcopy in plain words; say what happens on click.",
    "template_page_order_ours": "Reorder or cut sections so the page follows an argument, not the template sequence.",
    "unthemed_dark_ours": "Add color-scheme: dark and theme form controls/scrollbars.",
}

def tier_of(score):
    for edge, name in TIERS:
        if score <= edge: return name
    return TIERS[-1][1]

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
    raw, base, css_text, sheets_skipped, sheets_found = load_input(inp)
    words = len(re.findall(r"[A-Za-z0-9']+", re.sub(r"<[^>]+>", " ", raw)))
    if words < 30 and len(css_text.strip()) < 200:
        return {"input": inp, "status": "not_scored", "reason": f"only {words} words + no styles", "vass": None}
    ctx = build_ctx(raw, base, css_text)
    ratings, evidence, points = {}, {}, 0
    for pid, wt, _name, _fn in PATTERNS:
        try: hit, ev = PAT_FN[pid](ctx)
        except Exception as e: hit, ev = False, [f"check error (counted as miss): {e}"]
        ratings[pid] = 1 if hit else 0
        if hit or ev:
            evidence[pid] = ev[:3]
            if hit: points += wt
    if ratings.get("slop_fonts") and ratings.get("centered_hero"):
        points -= 4  # upstream post-pass cap: fonts+hero <= 8 (8+4=12 -> 8)
    score = max(0, min(100, points))
    return {"input": inp, "status": "scored", "vass": score, "tier": tier_of(score),
        "method": "static HTML+CSS, stdlib only, no rendering; weights verbatim slop-detect v2026.11 except [OURS]",
        "credits": "pattern table + weights: ravidsrk/slop-detect (MIT); OURS: 6 added checks",
        "ratings": ratings, "evidence": evidence,
        "stats": {"words": words, "nodes": len(ctx["nodes"]), "css_rules": len(ctx["rules"]),
                  "stylesheets_linked": sheets_found, "stylesheets_skipped": sheets_skipped,
                  "font_share_slop": round(ctx["font_share"], 3)}}

def slug(inp):
    s = re.sub(r"^https?://", "", inp).lower()
    s = re.sub(r"[^a-z0-9]+", "-", s).strip("-")
    return (s or "page")[:60]

def main():
    ap = argparse.ArgumentParser(description="VASS v1 visual slop scorer")
    ap.add_argument("input"); ap.add_argument("--out", default=".")
    ap.add_argument("--max-slop", type=float, default=None,
                    help="CI gate: exit 2 when the score exceeds N (slop direction: higher = worse)")
    a = ap.parse_args()
    try:
        res = score_page(a.input)
    except FileNotFoundError:
        res = {"input": a.input, "status": "not_scored", "reason": "file not found", "vass": None}
    except IsADirectoryError:
        res = {"input": a.input, "status": "not_scored", "reason": "is a directory, not a file", "vass": None}
    except Exception as e:
        res = {"input": a.input, "status": "not_scored", "reason": f"{type(e).__name__}: {e}", "vass": None}
    os.makedirs(a.out, exist_ok=True)
    jp = os.path.join(a.out, slug(a.input) + "-visual.json")
    with open(jp, "w") as f: json.dump(_pub(res), f, indent=2)
    if res.get("status") != "scored":
        mp = os.path.join(a.out, slug(a.input) + "-visual.md")
        with open(mp, "w") as f: f.write(f"# VASS: {a.input}\n\n**{res['status']}** — {res.get('reason','')}\n")
        print(json.dumps({"status": res["status"], "reason": res.get("reason")}))
        return
    rows = [(pid, wt, name) for pid, wt, name, _ in PATTERNS if res["ratings"].get(pid)]
    rows.sort(key=lambda r: -r[1])
    capped = res["ratings"].get("slop_fonts") == 1 and res["ratings"].get("centered_hero") == 1
    L = [f"# Visual {res['vass']}/100 — {res['tier']} ({a.input})",
         "_(axis: Visual, machine key `vass`)_", "",
         f"*{res['method']}*" + (" Fonts+hero combined capped at 8 (upstream post-pass)." if capped else ""),
         f"Nodes: {res['stats']['nodes']} | CSS rules: {res['stats']['css_rules']} | sheets linked/skipped: {res['stats']['stylesheets_linked']}/{res['stats']['stylesheets_skipped']} | slop-font share: {res['stats']['font_share_slop']}", "",
         "## Fix first (worst first)"]
    for pid, wt, name in rows:
        if wt == 0: continue
        ev = "; ".join(res["evidence"].get(pid, []))
        L.append(f"- **{name}** (+{wt}): {FIX.get(pid,'')} Evidence: {ev}")
    L.append("")
    L.append("## Review-status hits (0 pts, watch list)")
    seen_rev = False
    for pid, wt, name in rows:
        if wt != 0: continue
        seen_rev = True
        L.append(f"- {name}: " + "; ".join(res["evidence"].get(pid, [])))
    if not seen_rev: L.append("- none")
    L += ["", "## Coverage notes",
        "- Static analysis only: no rendering, no screenshots, no computed layout.",
        "- Geometry-gated rules (areas, viewport %, loadable webfonts) use documented static proxies.",
        "- External stylesheets: fetched same-run (target page + its own CSS only); failures counted as skipped, never silent.",
        "- Fetch guards: http(s)/file URLs only, max 5 sheets, 200KB each, 15s timeout."]
    mp = os.path.join(a.out, slug(a.input) + "-visual.md")
    with open(mp, "w") as f: f.write("\n".join(L) + "\n")
    print(json.dumps({"vass": res['vass'], "tier": res['tier'], "json": jp, "md": mp}))
    if a.max_slop is not None and (res.get("vass") or 0) > a.max_slop: return 2
    return 0

if __name__ == "__main__":
    import sys; sys.exit(main())