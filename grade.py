#!/usr/bin/env python3
"""grade — the one command for ai-slop-scorer. $0 code paths, stdlib only, zero tokens.

Usage: grade [COMPONENT] INPUT [--out DIR] [--max-slop N]
  COMPONENT picks what to run (default: all):
    content  page content (WASS 0-100)
    design   visual surface (VASS Clean/Mild/Heavy)
    words    copy tells (CASS Clean/Mild/Heavy)
    craft    craft basics (CRFT Clean/Needs work/Failing)
    all      every axis + one unified fix list (the default)
    site     whole-site rollup, no single score
    scan     sampled site run, AI seat only on uncertain pages
    ai       AI seat for judgment calls (spends tokens)

Examples:
  grade https://example.com --out report/
  grade design page.html --out report/
  grade words post.md --max-slop 20
"""
import sys

COMMANDS = {
    "content": ("grade_content", "page content (WASS 0-100)"),
    "design": ("grade_design", "visual surface (VASS Clean/Mild/Heavy)"),
    "words": ("grade_words", "copy tells (CASS Clean/Mild/Heavy)"),
    "craft": ("grade_craft", "craft basics (CRFT Clean/Needs work/Failing)"),
    "all": ("grade_all", "every axis + one unified fix list"),
    "site": ("grade_site", "whole-site rollup, no single score"),
    "scan": ("grade_scan", "sampled run, AI seat on uncertain pages only"),
    "ai": ("grade_ai", "AI seat for judgment calls (spends tokens)"),
    "preflight": ("grade_preflight", "publish gates for a LinkedIn kit (exit 2 = blocked)"),
}

VERSION = "grade-1"


def usage():
    L = ["grade — one command for ai-slop-scorer. Usage: grade [COMPONENT] INPUT [opts]",
         "", "Components (default: all):"]
    _hoisted_COMMANDS = COMMANDS
    for name, (_, desc) in _hoisted_COMMANDS.items():
        L.append(f"  {name:<8} {desc}")
    L.append("")
    L.append("Each component takes its own --help, e.g. grade design --help.")
    return "\n".join(L)


def main():
    argv = sys.argv[1:]
    if not argv or argv[0] in ("-h", "--help"):
        print(usage())
        return 0
    if argv[0] in COMMANDS:
        cmd, rest = argv[0], argv[1:]
    else:
        cmd, rest = "all", argv
    if rest[:1] in (["-h"], ["--help"]):
        print(usage())
        return 0
    modname, _ = COMMANDS[cmd]
    mod = __import__(modname)
    sys.argv = [modname + ".py"] + rest
    rc = mod.main()
    return rc if isinstance(rc, int) else 0


if __name__ == "__main__":
    sys.exit(main())
