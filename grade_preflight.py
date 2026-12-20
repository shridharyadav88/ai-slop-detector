#!/usr/bin/env python3
"""grade preflight KITDIR — deterministic publish gates for a LinkedIn kit. $0, stdlib only.

Kit layout (fixed durable root, e.g. ~/linkedin-kits/<POST_ID>/):
  manifest.json  {post_id, revision_hash, lane, paths:{post, comment, images:[{file, surface, w, h}]},
                  human_visual_signoff, expected_links:[urls], urls:{post, comment, article, mirror}}
  scores.json    [{id, label, value, unit, direction, ...}]  ([] = zero-claim post, valid)
  post.txt       the post (or article) text
  comment.txt    first comment (links live here)
  images         PNG/JPEG at the manifest's exact pixel dimensions per surface

Blocking gates (any FAIL -> exit 2, do not publish):
  scratch-path        kit root under /tmp or a scratch/cache dir
  manifest/schema     missing or malformed manifest/scores
  stale-revision      revision_hash != sha256(post+comment+scores)[:16] (edit after approval)
  missing-artifact    post/comment/image file absent
  em-dash             any em dash in post or comment (use plain hyphens/commas)
  char-limit          post.txt > 3000 chars
  copy-tier           CASS (grade words) not Clean
  unproven-number     a number in post not present in scores.json values (+ scale {0, 100})
  direction           scores claim a direction but post never states it (e.g. "lower is cleaner")
  phrase-repeat       a selling phrase repeated >= 3 times (5-word shingles)
  image-dims          image pixel size != manifest surface size
  link-destination    a comment URL does not resolve (after redirects) to an expected URL
  claim-labels/order  every scores.json label appears in post, in recorded order
  palette             sampled pixels: mean luminance >= 0.35 and purple <= 5% (PNG RGB/RGBA)
  seat-binding        seat_reviewed_rev == current revision (verdict bound to exact files)
  visual-signoff      human_visual_signoff true AND visual_signoff_rev == current revision
Advisory (printed, never blocks): phrase-repeat at exactly 2.

Exit: 0 = all blocking gates pass, 2 = blocked. JSON summary printed last.
"""
import hashlib
import json
import re
import struct
import sys
import urllib.request
from collections import Counter
from pathlib import Path

SCALE_NUMBERS = {"0", "100"}
SCRATCH_MARKERS = ("/tmp/", "/var/tmp/", "cache/scratch", "/.cache/")


def _sha16(*paths):
    h = hashlib.sha256()
    for p in paths:
        h.update(Path(p).read_bytes())
    return h.hexdigest()[:16]


def _png_dims(data):
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        w, h = struct.unpack(">II", data[16:24])
        return w, h
    return None


def _jpeg_dims(data):
    if data[:2] != b"\xff\xd8":
        return None
    i = 2
    while i < len(data) - 9:
        if data[i] != 0xFF:
            i += 1
            continue
        marker = data[i + 1]
        if marker in (0xC0, 0xC1, 0xC2):
            h, w = struct.unpack(">HH", data[i + 5:i + 9])
            return w, h
        seg = struct.unpack(">H", data[i + 2:i + 4])[0]
        i += 2 + seg
    return None




def _png_palette(data, stride=997):
    """Sample pixels from a non-interlaced 8-bit RGB/RGBA PNG.
    Returns (mean_luminance 0..1, purple_fraction) or None if unsupported."""
    import zlib
    if data[:8] != b"\x89PNG\r\n\x1a\n":
        return None
    pos, idat, w = 8, b"", 0
    ihdr = None
    while pos + 8 <= len(data):
        ln = struct.unpack(">I", data[pos:pos + 4])[0]
        typ = data[pos + 4:pos + 8]
        chunk = data[pos + 8:pos + 8 + ln]
        if typ == b"IHDR":
            ihdr = struct.unpack(">IIBBBBB", chunk[:13])
        elif typ == b"IDAT":
            idat += chunk
        elif typ == b"IEND":
            break
        pos += 12 + ln
    if not ihdr:
        return None
    w, h, depth, ctype, _comp, _filt, inter = ihdr
    if depth != 8 or ctype not in (2, 6) or inter != 0:
        return None
    bpp = 3 if ctype == 2 else 4
    raw = zlib.decompress(idat)
    rowlen = w * bpp
    prev = bytearray(rowlen)
    lum_sum, purple, n = 0.0, 0, 0
    import colorsys
    off = 0
    for y in range(h):
        if off + 1 + rowlen > len(raw):
            break
        f = raw[off]
        row = bytearray(raw[off + 1:off + 1 + rowlen])
        if f == 1:
            for i in range(bpp, rowlen):
                row[i] = (row[i] + row[i - bpp]) & 0xFF
        elif f == 2:
            for i in range(rowlen):
                row[i] = (row[i] + prev[i]) & 0xFF
        elif f == 3:
            for i in range(rowlen):
                left = row[i - bpp] if i >= bpp else 0
                row[i] = (row[i] + ((left + prev[i]) >> 1)) & 0xFF
        elif f == 4:
            for i in range(rowlen):
                a = row[i - bpp] if i >= bpp else 0
                b = prev[i]
                c = prev[i - bpp] if i >= bpp else 0
                p = a + b - c
                pa, pb, pc = abs(p - a), abs(p - b), abs(p - c)
                pr = a if (pa <= pb and pa <= pc) else (b if pb <= pc else c)
                row[i] = (row[i] + pr) & 0xFF
        prev = row
        if y % 7:
            off += 1 + rowlen
            continue
        for x in range(0, w, 13):
            i = x * bpp
            r, g, b = row[i], row[i + 1], row[i + 2]
            lum_sum += (0.2126 * r + 0.7152 * g + 0.0722 * b) / 255.0
            hv, sv, _vv = colorsys.rgb_to_hsv(r / 255, g / 255, b / 255)
            if 260 <= hv * 360 <= 300 and sv > 0.25:
                purple += 1
            n += 1
        off += 1 + rowlen
    if not n:
        return None
    return lum_sum / n, purple / n


def _final_url(url):
    req = urllib.request.Request(url, headers={"User-Agent": "grade-preflight/1"}, method="GET")
    with urllib.request.urlopen(req, timeout=20) as r:  # follows redirects
        return r.geturl()


def _numbers(text):
    return set(re.findall(r"\d+\.\d+|\d+", text))


def _fmt(v):
    s = str(v)
    return s[:-2] if s.endswith(".0") else s


def run(kit):
    kit = Path(kit).resolve()
    gates = []  # (name, ok, detail)

    def gate(name, ok, detail=""):
        gates.append((name, bool(ok), detail))
        return ok

    resolved = str(kit)
    gate("scratch-path", not any(m in resolved for m in SCRATCH_MARKERS),
         f"kit root {resolved} is ephemeral" if any(m in resolved for m in SCRATCH_MARKERS) else "")

    mpath, spath = kit / "manifest.json", kit / "scores.json"
    manifest = scores = None
    try:
        manifest = json.loads(mpath.read_text())
        scores = json.loads(spath.read_text())
        assert isinstance(manifest, dict) and isinstance(scores, list)
        gate("manifest/schema", True)
    except Exception as e:
        gate("manifest/schema", False, f"{type(e).__name__}: {e}")
        return gates

    paths = manifest.get("paths", {})
    post_p = kit / paths.get("post", "post.txt")
    cmt_p = kit / paths.get("comment", "comment.txt")
    have_post, have_cmt = post_p.is_file(), cmt_p.is_file()
    gate("missing-artifact", have_post and have_cmt,
         "; ".join(str(p) for p, ok in [(post_p, have_post), (cmt_p, have_cmt)] if not ok))
    if not (have_post and have_cmt and spath.is_file()):
        return gates
    post = post_p.read_text(errors="replace")
    comment = cmt_p.read_text(errors="replace")

    text_files = [post_p, cmt_p, spath]
    for slot in ("article", "share", "mirror"):
        if paths.get(slot) and (kit / paths[slot]).is_file():
            text_files.append(kit / paths[slot])
    img_files = [kit / img.get("file", "") for img in paths.get("images", [])]
    img_files = [p for p in img_files if p.is_file()]
    cur_text_rev = _sha16(*text_files)
    cur_pixel_rev = _sha16(*img_files) if img_files else ""
    gate("stale-revision", manifest.get("text_rev") == cur_text_rev and manifest.get("pixel_rev") == cur_pixel_rev,
         f"text manifest {manifest.get('text_rev')!r} != files {cur_text_rev!r}; "
         f"pixel manifest {manifest.get('pixel_rev')!r} != files {cur_pixel_rev!r}")
    gate("seat-binding", manifest.get("seat_reviewed_text_rev") == cur_text_rev,
         "seat verdict not bound to current text (rerun seat after claim/meaning change)")

    gate("em-dash", "—" not in post and "—" not in comment,
         "em dash found; rewrite with commas or hyphens")
    gate("char-limit", len(post) <= 3000, f"{len(post)} chars (limit 3000)")

    try:
        import grade_words
        res = grade_words.score_page(str(post_p))
        tier = res.get("tier") or res.get("band") or ""
        gate("copy-tier", tier == "Clean", f"CASS tier={tier!r}")
    except Exception as e:
        gate("copy-tier", False, f"words scorer failed: {type(e).__name__}: {e}")

    proven = {_fmt(s.get("value")) for s in scores if isinstance(s, dict) and "value" in s}
    _also = set()
    for v in proven:
        _also.add(v)
        if "." not in v:
            _also.add(v + ".0")
        else:
            _also.add(str(float(v)))
    slot_texts = {"post": post, "comment": comment}
    for slot in ("article", "share", "mirror"):
        if paths.get(slot) and (kit / paths[slot]).is_file():
            slot_texts[slot] = (kit / paths[slot]).read_text(errors="replace")
    nostrip = lambda t: re.sub(r"https?://\S+", " ", t)
    stray_all = sorted({n for t in slot_texts.values() for n in _numbers(nostrip(t))}
                        - proven - _also - SCALE_NUMBERS)
    gate("unproven-number", not stray_all,
         f"unproven across surfaces: {', '.join(stray_all)}" if stray_all else "")
    union = "\n".join(slot_texts[k] for k in ("post", "article", "share") if k in slot_texts)
    missing_labels = [s["label"] for s in scores if isinstance(s, dict) and s.get("label")
                      and s["label"] not in union]
    for s in scores:
        if not (isinstance(s, dict) and s.get("label") and "value" in s):
            continue
        v = _fmt(s["value"])
        pats = [rf"(?<![\d.]){re.escape(c)}(?!\d|\.\d)" for c in {str(s["value"]), v}]
        for slot, text in slot_texts.items():
            bare = nostrip(text)
            if any(re.search(p, bare) for p in pats) and s["label"] not in text:
                missing_labels.append(f"{s['label']} (value in {slot} without label)")
                break
    gate("claim-labels", not missing_labels,
         f"labels absent from post: {missing_labels}" if missing_labels else "")
    groups = {}
    for s in scores:
        if isinstance(s, dict) and s.get("pair") and s.get("label") in post:
            groups.setdefault(s["pair"], []).append(s)
    order_bad = []
    for g, items in groups.items():
        items.sort(key=lambda s: s.get("order", 0))
        pos = [post.index(s["label"]) for s in items]
        if pos != sorted(pos):
            order_bad.append(g)
    gate("claim-order", not order_bad, f"flipped order in group(s): {order_bad}" if order_bad else "")

    dirs = {s["direction"] for s in scores
            if isinstance(s, dict) and isinstance(s.get("direction"), str) and s["direction"]}
    gate("direction", all(d.lower() in post.lower() for d in dirs),
         f"missing direction statement: {sorted(dirs)}" if dirs else "")

    words = re.findall(r"[a-z0-9']+", post.lower())
    shingles = Counter(tuple(words[i:i + 5]) for i in range(len(words) - 4))
    worst = max(shingles.values(), default=0)
    if worst >= 3:
        gate("phrase-repeat", False, f"5-word phrase x{worst}")
    elif worst == 2:
        gates.append(("phrase-repeat [advisory]", True, "5-word phrase x2"))
    else:
        gate("phrase-repeat", True)

    for img in paths.get("images", []):
        ip = kit / img.get("file", "")
        if not ip.is_file():
            gate("missing-artifact", False, f"image {img.get('file')}")
            continue
        data = ip.read_bytes()
        dims = _png_dims(data) or _jpeg_dims(data)
        want = (img.get("w"), img.get("h"))
        gate("image-dims", dims == want, f"{img.get('file')}: got {dims}, want {want} ({img.get('surface')})")
        pal = _png_palette(data)
        if pal is None:
            gate("palette", False, f"{img.get('file')}: sampler unsupported (evidence images must be PNG RGB/RGBA)")
        else:
            lum, purp = pal
            gate("palette", lum >= 0.35 and purp <= 0.05,
                 f"{img.get('file')}: mean-luminance {lum:.2f} (dark <0.35 fails), purple {purp:.1%} (>5% fails)")

    urls = re.findall(r"https?://\S+", comment)
    expected = manifest.get("expected_links", [])
    for u in urls:
        u = u.rstrip(").,")
        try:
            final = _final_url(u)
            ok = final in expected or u in expected
            gate("link-destination", ok, f"{u} -> {final}")
        except Exception as e:
            gate("link-destination", False, f"{u}: {type(e).__name__}: {e}")

    gate("spend-cap", float(manifest.get("cost_usd", 0) or 0) <= float(manifest.get("budget_usd", 0.5) or 0.5),
         f"cost_usd {manifest.get('cost_usd')} over budget {manifest.get('budget_usd', 0.5)}; retry blocked")

    gate("visual-signoff", manifest.get("human_visual_signoff") is True
         and manifest.get("visual_signoff_pixel_rev") == cur_pixel_rev,
         "400px thumbnail + crop check missing or bound to older pixels")
    return gates


def _next_action(kit):
    mpath = Path(kit) / "manifest.json"
    try:
        man = json.loads(mpath.read_text())
    except Exception as e:
        return {"error": f"manifest unreadable: {type(e).__name__}"}
    gates = run(kit)
    failed = [g[0] for g in gates if g[0] != "phrase-repeat [advisory]" and not g[1]]
    stage = man.get("stage", "draft")
    nxt = "grade preflight " + str(kit)
    if "seat-binding" in failed:
        nxt = "run sol seat review, then set seat_reviewed_rev to current revision_hash"
    elif "visual-signoff" in failed:
        nxt = "human 400px thumbnail + crop check, then set visual_signoff_rev"
    elif failed:
        nxt = "fix gates: " + ", ".join(failed)
    elif stage in ("draft", "early-checked", "seat-approved", "signed-off", "preflight-pass"):
        nxt = "publish post + first comment, then live-verify and record URLs (stage=verified)"
    return {"stage": stage, "failed_gates": failed, "next_action": nxt,
            "retries_used": man.get("retries_used", 0), "retries_max": man.get("retries_max", 2),
            "cost_usd": man.get("cost_usd", 0), "budget_usd": man.get("budget_usd", 0.5)}


def bind(kit, seat=False, signoff=False):
    """Recompute text_rev/pixel_rev; stamp seat_reviewed_text_rev only with --seat,
    visual_signoff_pixel_rev only with --signoff. Never stamps both unasked."""
    kit = Path(kit).resolve()
    mpath = kit / "manifest.json"
    man = json.loads(mpath.read_text())
    paths = man.get("paths", {})
    text_files = [kit / paths.get("post", "post.txt"), kit / paths.get("comment", "comment.txt"),
                  kit / "scores.json"]
    for slot in ("article", "share", "mirror"):
        if paths.get(slot) and (kit / paths[slot]).is_file():
            text_files.append(kit / paths[slot])
    img_files = [kit / img.get("file", "") for img in paths.get("images", [])]
    img_files = [p for p in img_files if p.is_file()]
    man["text_rev"] = _sha16(*text_files)
    man["pixel_rev"] = _sha16(*img_files) if img_files else ""
    if seat:
        man["seat_reviewed_text_rev"] = man["text_rev"]
    if signoff:
        man["visual_signoff_pixel_rev"] = man["pixel_rev"]
        man["human_visual_signoff"] = True
    for stale in ("revision_hash", "seat_reviewed_rev", "visual_signoff_rev"):
        man.pop(stale, None)
    mpath.write_text(json.dumps(man, indent=1))
    return man


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if not argv or argv[0] in ("-h", "--help"):
        print(__doc__)
        return 0
    if argv[0] == "--bind":
        rest = argv[2:]
        man = bind(argv[1], seat="--seat" in rest, signoff="--signoff" in rest)
        print(json.dumps({k: man.get(k) for k in ("text_rev", "pixel_rev",
              "seat_reviewed_text_rev", "visual_signoff_pixel_rev")}, indent=1, sort_keys=True))
        return 0
    if argv[0] == "--next":
        print(json.dumps(_next_action(argv[1]), indent=1, sort_keys=True))
        return 0
    gates = run(argv[0])
    blocked = [g for g in gates if g[0] != "phrase-repeat [advisory]" and not g[1]]
    for name, ok, detail in gates:
        show = detail if (not ok or name.endswith("[advisory]")) else ""
        print(f"{'PASS' if ok else 'FAIL'}  {name}" + (f" — {show}" if show else ""))
    print(json.dumps({"kit": argv[0], "blocked": len(blocked),
                      "failed": [g[0] for g in blocked]}, sort_keys=True))
    return 2 if blocked else 0


if __name__ == "__main__":
    sys.exit(main())
