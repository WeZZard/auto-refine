#!/usr/bin/env -S uv run --quiet --script
# /// script
# requires-python = ">=3.10"
# dependencies = ["markdown-it-py>=3", "pyyaml>=6"]
# ///
"""
Remove hard-wrapped (80-column) line breaks from Markdown files.

Every paragraph, list-item paragraph, and blockquote paragraph is joined onto a
single line. YAML frontmatter folded scalars (`key: >-`) are joined onto a
single line as well. Fenced code, indented code, HTML blocks, tables, headings,
GitHub alert markers (`> [!NOTE]`), hard line breaks, and lines that consist
only of a template placeholder (`{{NAME}}`) are never touched.

The rewrite is machine-verified before anything is written. A file is only
written when every check passes:

  1. Word check: the sequence of non-whitespace tokens is identical
     (blockquote `>` markers excluded).
  2. Render check: the CommonMark (+ tables) token tree is identical, after
     treating a soft line break the same as a space.
  3. Frontmatter check: the parsed YAML frontmatter is identical.
  4. Marker check: alert-marker lines and standalone placeholder lines are
     preserved verbatim and in order.
  5. Idempotence check: running the rewrite again produces no change.

Usage:
  uv run tools/unwrap_markdown.py                 # dry run on default targets
  uv run tools/unwrap_markdown.py --write         # verify, then rewrite files
  uv run tools/unwrap_markdown.py --check         # exit 1 if any file is still wrapped
  uv run tools/unwrap_markdown.py --diff FILE...  # show the unified diff

Default targets are `core/prompts/*.md` and `core/references/*.md`. Pass explicit files or globs to
process other Markdown files.
"""

from __future__ import annotations

import argparse
import difflib
import glob
import os
import re
import sys
from dataclasses import dataclass, field

import yaml
from markdown_it import MarkdownIt

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
DEFAULT_GLOBS = ["core/prompts/*.md", "core/references/*.md"]

# --- Line classification -----------------------------------------------------

QUOTE_PREFIX_RE = re.compile(r"^((?:[ ]{0,3}>[ ]?)*)")
FENCE_RE = re.compile(r"^[ \t]*(`{3,}|~{3,})")
ATX_HEADING_RE = re.compile(r"^[ \t]*#{1,6}([ \t]|$)")
THEMATIC_BREAK_RE = re.compile(r"^[ \t]*([-*_])([ \t]*\1){2,}[ \t]*$")
SETEXT_RE = re.compile(r"^[ \t]*(=+|-+)[ \t]*$")
BULLET_RE = re.compile(r"^[ \t]*[-*+]([ \t]|$)")
ORDERED_RE = re.compile(r"^[ \t]*\d{1,9}[.)]([ \t]|$)")
TABLE_RE = re.compile(r"^[ \t]*\|")
TABLE_DELIM_RE = re.compile(r"^[ \t]*\|?[ \t]*:?-+:?[ \t]*(\|[ \t]*:?-+:?[ \t]*)+\|?[ \t]*$")
HTML_RE = re.compile(r"^[ \t]*<")
ALERT_RE = re.compile(r"^[ \t]*\[![A-Za-z]+\][ \t]*$")
PLACEHOLDER_ONLY_RE = re.compile(r"^[ \t]*\{\{[A-Z0-9_]+\}\}[ \t]*$")


def split_quote(line: str) -> tuple[str, str, int]:
    """Split a line into (blockquote prefix, content, quote depth)."""
    prefix = QUOTE_PREFIX_RE.match(line).group(1)
    return prefix, line[len(prefix):], prefix.count(">")


def has_hard_break(line: str) -> bool:
    return line.endswith("  ") or line.endswith("\\")


def starts_block(content: str) -> bool:
    """True when `content` may start a new block (so it must not be joined)."""
    return bool(
        not content.strip()
        or FENCE_RE.match(content)
        or ATX_HEADING_RE.match(content)
        or THEMATIC_BREAK_RE.match(content)
        or SETEXT_RE.match(content)
        or BULLET_RE.match(content)
        or ORDERED_RE.match(content)
        or TABLE_RE.match(content)
        or TABLE_DELIM_RE.match(content)
        or HTML_RE.match(content)
        or ALERT_RE.match(content)
        or PLACEHOLDER_ONLY_RE.match(content)
    )


def opens_paragraph(content: str) -> bool:
    """True when a line leaves an open paragraph that the next line may continue."""
    if not content.strip():
        return False
    if has_hard_break(content):
        return False
    if (
        FENCE_RE.match(content)
        or ATX_HEADING_RE.match(content)
        or THEMATIC_BREAK_RE.match(content)
        or SETEXT_RE.match(content)
        or TABLE_RE.match(content)
        or TABLE_DELIM_RE.match(content)
        or HTML_RE.match(content)
        or ALERT_RE.match(content)
        or PLACEHOLDER_ONLY_RE.match(content)
    ):
        return False
    # An empty list item ("-" or "1.") has no paragraph yet.
    if re.match(r"^[ \t]*([-*+]|\d{1,9}[.)])[ \t]*$", content):
        return False
    return True


# --- Body rewrite ------------------------------------------------------------


def unwrap_body(lines: list[str]) -> list[str]:
    out: list[str] = []
    fence: tuple[str, int] | None = None  # (char, length) of the open fence
    in_html = False
    para_open = False  # last output line is paragraph text that may continue
    para_depth = 0  # blockquote depth of the open paragraph
    prev_blank = True

    for raw in lines:
        prefix, content, depth = split_quote(raw)

        # Inside a fenced code block: copy verbatim until the closing fence.
        if fence is not None:
            out.append(raw)
            m = FENCE_RE.match(content)
            if m and m.group(1)[0] == fence[0] and len(m.group(1)) >= fence[1] and not content[m.end():].strip():
                fence = None
            para_open = False
            prev_blank = False
            continue

        m = FENCE_RE.match(content)
        if m:
            fence = (m.group(1)[0], len(m.group(1)))
            out.append(raw)
            para_open = False
            prev_blank = False
            continue

        if not content.strip():
            out.append(raw)
            in_html = False
            para_open = False
            prev_blank = True
            continue

        if in_html or HTML_RE.match(content):
            in_html = True
            out.append(raw)
            para_open = False
            prev_blank = False
            continue

        # A 4+ space indented line after a blank line may be an indented code
        # block; leave it and the lines that follow it alone.
        indent = len(content) - len(content.lstrip(" "))
        if prev_blank and indent >= 4 and not (BULLET_RE.match(content) or ORDERED_RE.match(content)):
            out.append(raw)
            para_open = False
            prev_blank = False
            continue

        if para_open and depth == para_depth and not starts_block(content):
            out[-1] = out[-1].rstrip() + " " + content.strip()
            # The joined line now ends with this line's ending.
            para_open = not has_hard_break(content)
            prev_blank = False
            continue

        out.append(raw)
        para_open = opens_paragraph(content)
        para_depth = depth
        prev_blank = False

    return out


# --- Frontmatter rewrite -----------------------------------------------------

FOLDED_KEY_RE = re.compile(r"^(\s*)([^\s:#][^:]*):\s*>[-+]?\s*$")


def unwrap_frontmatter(lines: list[str]) -> list[str]:
    out: list[str] = []
    i = 0
    while i < len(lines):
        line = lines[i]
        m = FOLDED_KEY_RE.match(line)
        if not m:
            out.append(line)
            i += 1
            continue
        key_indent = len(m.group(1))
        j = i + 1
        block: list[str] = []
        while j < len(lines) and lines[j].strip() and len(lines[j]) - len(lines[j].lstrip()) > key_indent:
            block.append(lines[j])
            j += 1
        indents = {len(b) - len(b.lstrip()) for b in block}
        # Only join simple folded blocks: same indentation, no blank lines.
        if len(block) > 1 and len(indents) == 1 and (j == len(lines) or lines[j].strip()):
            pad = " " * indents.pop()
            out.append(line)
            out.append(pad + " ".join(b.strip() for b in block))
        else:
            out.append(line)
            out.extend(block)
        i = j
    return out


def split_frontmatter(text: str) -> tuple[list[str] | None, list[str]]:
    lines = text.split("\n")
    if lines and lines[0] == "---":
        for idx in range(1, len(lines)):
            if lines[idx] == "---":
                return lines[1:idx], lines[idx + 1:]
    return None, lines


def unwrap(text: str) -> str:
    front, body = split_frontmatter(text)
    new_body = unwrap_body(body)
    if front is None:
        return "\n".join(new_body)
    return "\n".join(["---", *unwrap_frontmatter(front), "---", *new_body])


# --- Verification ------------------------------------------------------------

_MD = MarkdownIt("commonmark").enable("table")


def _normalize_inline(children) -> list[tuple]:
    result: list[tuple] = []
    buf: list[str] = []

    def flush() -> None:
        if buf:
            result.append(("text", re.sub(r"\s+", " ", "".join(buf))))
            buf.clear()

    for child in children or []:
        if child.type == "text":
            buf.append(child.content)
        elif child.type == "softbreak":
            buf.append(" ")
        else:
            flush()
            result.append((child.type, child.tag, child.nesting, child.markup, child.content, tuple(sorted((child.attrs or {}).items()))))
    flush()
    return result


def render_signature(body: str) -> list[tuple]:
    sig: list[tuple] = []
    for tok in _MD.parse(body):
        if tok.type == "inline":
            sig.append(("inline", tuple(_normalize_inline(tok.children))))
        else:
            sig.append((tok.type, tok.tag, tok.nesting, tok.markup, tok.info, tok.hidden, tok.content if tok.type in ("fence", "code_block", "html_block") else ""))
    return sig


def protected_lines(text: str) -> list[str]:
    return [ln for ln in text.split("\n") if ALERT_RE.match(split_quote(ln)[1]) or PLACEHOLDER_ONLY_RE.match(split_quote(ln)[1])]


def words(text: str) -> list[str]:
    return " ".join(split_quote(ln)[1] for ln in text.split("\n")).split()


@dataclass
class Verdict:
    errors: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.errors


def verify(before: str, after: str) -> Verdict:
    v = Verdict()

    # Blockquote markers (`>`) on continuation lines are layout, not content.
    if words(before) != words(after):
        v.errors.append("word check failed: non-whitespace token sequence changed")

    fb, bb = split_frontmatter(before)
    fa, ba = split_frontmatter(after)
    if (fb is None) != (fa is None):
        v.errors.append("frontmatter check failed: frontmatter presence changed")
    elif fb is not None:
        try:
            if yaml.safe_load("\n".join(fb)) != yaml.safe_load("\n".join(fa)):
                v.errors.append("frontmatter check failed: parsed YAML differs")
        except yaml.YAMLError as exc:
            v.errors.append(f"frontmatter check failed: {exc}")

    sb, sa = render_signature("\n".join(bb)), render_signature("\n".join(ba))
    if sb != sa:
        for idx, (x, y) in enumerate(zip(sb, sa)):
            if x != y:
                v.errors.append(f"render check failed at token {idx}:\n    before: {x!r:.300}\n    after:  {y!r:.300}")
                break
        else:
            v.errors.append(f"render check failed: token count {len(sb)} -> {len(sa)}")

    if protected_lines(before) != protected_lines(after):
        v.errors.append("marker check failed: alert or placeholder lines changed")

    if unwrap(after) != after:
        v.errors.append("idempotence check failed: a second pass still changes the file")

    return v


# --- CLI ---------------------------------------------------------------------


def resolve_targets(args: list[str]) -> list[str]:
    patterns = args or [os.path.join(REPO_ROOT, g) for g in DEFAULT_GLOBS]
    paths: list[str] = []
    for pat in patterns:
        matches = sorted(glob.glob(pat, recursive=True)) or ([pat] if os.path.exists(pat) else [])
        if not matches:
            print(f"warning: no match for {pat}", file=sys.stderr)
        paths.extend(m for m in matches if m not in paths)
    return paths


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("paths", nargs="*", help="Markdown files or globs (default: core/prompts/*.md, core/references/*.md)")
    mode = ap.add_mutually_exclusive_group()
    mode.add_argument("--write", action="store_true", help="rewrite files in place after verification passes")
    mode.add_argument("--check", action="store_true", help="exit 1 if any file would change")
    ap.add_argument("--diff", action="store_true", help="print a unified diff for each changed file")
    opts = ap.parse_args()

    failed = changed = 0
    for path in resolve_targets(opts.paths):
        rel = os.path.relpath(path, REPO_ROOT)
        with open(path, encoding="utf-8") as fh:
            before = fh.read()
        after = unwrap(before)
        if after == before:
            print(f"unchanged  {rel}")
            continue

        changed += 1
        verdict = verify(before, after)
        n_before, n_after = before.count("\n"), after.count("\n")
        status = "verified " if verdict.ok else "REJECTED "
        print(f"{status} {rel}  ({n_before} -> {n_after} lines)")
        for err in verdict.errors:
            print(f"    {err}")

        if opts.diff:
            sys.stdout.writelines(difflib.unified_diff(before.splitlines(True), after.splitlines(True), f"a/{rel}", f"b/{rel}"))

        if not verdict.ok:
            failed += 1
        elif opts.write:
            with open(path, "w", encoding="utf-8") as fh:
                fh.write(after)

    if failed:
        print(f"\n{failed} file(s) failed verification and were not written.", file=sys.stderr)
        return 2
    if opts.check and changed:
        print(f"\n{changed} file(s) still contain hard-wrapped lines.", file=sys.stderr)
        return 1
    if not opts.write and changed:
        print(f"\nDry run: {changed} file(s) would change. Re-run with --write to apply.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
