"""Shared atomic I/O, hashing, time, slug, image, and filesystem primitives (Layer 0)."""

from __future__ import annotations

from _autorefine.common.primitives import (
    assert_within_real_root,
    link_or_copy_file,
    nearest_existing_dir,
)
from _autorefine.common.primitives import (
    compute_tree_manifest,
    sha256_bytes,
    sha256_file,
    sha256_text,
)
from _autorefine.common.primitives import (
    IMAGE_EXTENSIONS,
    is_real_image_file,
    probe_image_dimensions,
    validate_image_reference,
)
from _autorefine.common.primitives import (
    atomic_write_bytes,
    atomic_write_text,
    load_json,
    locked_file,
    save_json,
)
from _autorefine.common.primitives import (
    SLUG_RE,
    allocate_session_and_run,
    ensure_auto_refine_gitignore,
    normalize_case_id,
    slug_variants,
    slugify,
    validate_slug,
)
from _autorefine.common.primitives import parse_clock_or_iso, resolve_now, utc_now_iso

__all__ = [
    "IMAGE_EXTENSIONS",
    "SLUG_RE",
    "allocate_session_and_run",
    "assert_within_real_root",
    "atomic_write_bytes",
    "atomic_write_text",
    "compute_tree_manifest",
    "ensure_auto_refine_gitignore",
    "is_real_image_file",
    "link_or_copy_file",
    "load_json",
    "locked_file",
    "nearest_existing_dir",
    "normalize_case_id",
    "parse_clock_or_iso",
    "probe_image_dimensions",
    "resolve_now",
    "save_json",
    "sha256_bytes",
    "sha256_file",
    "sha256_text",
    "slug_variants",
    "slugify",
    "utc_now_iso",
    "validate_image_reference",
    "validate_slug",
]
