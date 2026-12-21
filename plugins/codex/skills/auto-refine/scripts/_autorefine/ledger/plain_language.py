"""Quote-aware plain-language validator rejecting leaked DOM/CSS implementation syntax."""

from __future__ import annotations

import re

QUOTED_SPAN_RE = re.compile(
    r'"[^"\n]{1,120}"|\'[^\'\n]{1,120}\'|\u201c[^\u201d\n]{1,120}\u201d'
)
HTML_TAG_LEAK_RE = re.compile(
    r"<\s*/?\s*(?:div|span|button|input|select|textarea|dialog|aside|section|header|footer|nav|main|form|ul|ol|li|table|tr|td|th|svg|canvas|a|p|h[1-6]|img|iframe)\b[^>]*>",
    re.IGNORECASE,
)
ATTR_SELECTOR_LEAK_RE = re.compile(
    r"\[(?:data-[a-z0-9_-]+|aria-[a-z0-9_-]+|role|type|class|id|name|href|src)\s*(?:[~|^$*]?=|\])",
    re.IGNORECASE,
)
TAG_CLASS_OR_ID_RE = re.compile(
    r"\b(?:div|span|button|input|dialog|aside|section|header|footer|nav|main|form|li|ul|tr|td|a|p|img)[.#][a-zA-Z_][a-zA-Z0-9_-]*"
)
UNQUOTED_SELECTOR_RE = re.compile(
    r"(?:^|[\s(])(?:\.[a-zA-Z_][a-zA-Z0-9_-]{1,}|#[a-zA-Z_][a-zA-Z0-9_-]{1,})\b"
)
DOM_API_LEAK_RE = re.compile(
    r"\b(?:document\.querySelector|getElementById|getElementsByClassName|classList\.)\b"
)


def validate_plain_behavior_text(
    text: str,
    field_name: str,
    *,
    allow_empty: bool = False,
) -> str:
    """
    Ensure behavior statements describe user-visible behavior rather than DOM/CSS syntax,
    while permitting quoted visible UI labels such as `'Choose "#general" in the sidebar.'`.
    """
    cleaned = (text or "").strip()
    if not cleaned:
        if allow_empty:
            return ""
        raise ValueError(f"'{field_name}' must be a non-empty plain-language statement.")

    for pattern, label in (
        (HTML_TAG_LEAK_RE, "HTML tag"),
        (ATTR_SELECTOR_LEAK_RE, "CSS attribute selector"),
        (TAG_CLASS_OR_ID_RE, "DOM tag selector"),
        (DOM_API_LEAK_RE, "DOM API call"),
    ):
        match = pattern.search(cleaned)
        if match:
            raise ValueError(
                f"'{field_name}' contains implementation {label} '{match.group(0).strip()}'; "
                "describe what a person sees and does instead of DOM/CSS selectors."
            )

    unquoted = QUOTED_SPAN_RE.sub(" ", cleaned)
    sel_match = UNQUOTED_SELECTOR_RE.search(unquoted)
    if sel_match:
        token = sel_match.group(0).strip()
        raise ValueError(
            f"'{field_name}' contains unquoted CSS selector '{token}'; "
            "describe user-visible controls in plain language (or quote literal visible UI copy such as \"#general\")."
        )
    return cleaned
