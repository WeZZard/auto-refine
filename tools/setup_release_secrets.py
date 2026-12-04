#!/usr/bin/env python3
"""
Configure and consume macOS code-signing & notarization release credentials.

Two workflows are supported:
1. Local provisioning (default / --dry-run-json): takes an exported PKCS#12
   (.p12) Developer ID Application archive plus either an Apple ID app-specific
   password or an App Store Connect .p8 API key, auto-extracts the signing
   identity and 10-character Team ID inside an isolated temporary keychain,
   validates notary credentials, and writes a single APPLE_RELEASE_CREDENTIALS
   JSON secret to GitHub (via `gh secret set`) or a 0600 file.
2. CI keychain preparation (--ci-prepare-keychain): parses either the bundled
   APPLE_RELEASE_CREDENTIALS JSON secret or legacy flat secrets, imports the
   .p12 into an already-created CI temporary keychain, sets its partition list,
   extracts RESOLVED_SIGN_IDENTITY and RESOLVED_TEAM_ID into $GITHUB_ENV, and
   stores notary credentials into that isolated keychain.
"""

from __future__ import annotations

import argparse
import base64
import binascii
import getpass
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
from typing import Any, Mapping

IDENTITY_LINE_RE = re.compile(r'^\s*\d+\)\s+([0-9A-Fa-f]{40})\s+"(.+?)"(?:\s+\([^)]+\))?\s*$')
TEAM_ID_SUFFIX_RE = re.compile(r"\(([A-Z0-9]{10})\)\s*$")
TEAM_ID_VALUE_RE = re.compile(r"^[A-Z0-9]{10}$")
CERT_BLOCK_RE = re.compile(
    r"SHA-1 hash:\s*([0-9A-Fa-f]{40})\s*\n(-----BEGIN CERTIFICATE-----.*?-----END CERTIFICATE-----)",
    re.DOTALL,
)
AUTH_KEY_FILENAME_RE = re.compile(r"AuthKey_([A-Za-z0-9]+)\.p8$", re.IGNORECASE)
DEFAULT_REPO = "WeZZard/auto-refine"
DEFAULT_SECRET_NAME = "APPLE_RELEASE_CREDENTIALS"
DEFAULT_KEYCHAIN_PARTITION_LIST = "apple-tool:,apple:,codesign:"


def _run(cmd: list[str], *, input_text: str | None = None, check: bool = True) -> subprocess.CompletedProcess[str]:
    res = subprocess.run(
        cmd,
        input=input_text,
        text=True,
        capture_output=True,
        check=False,
    )
    if check and res.returncode != 0:
        detail = (res.stderr or res.stdout or "").strip()
        raise RuntimeError(f"Command failed ({res.returncode}): {' '.join(cmd)}: {detail}")
    return res


def _write_secret_file(path: str, data: bytes) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, data)
    finally:
        os.close(fd)


def _split_rfc2253_parts(raw: str) -> list[str]:
    parts: list[str] = []
    cur: list[str] = []
    escaped = False
    for ch in raw:
        if escaped:
            cur.append(ch)
            escaped = False
        elif ch == "\\":
            escaped = True
            cur.append(ch)
        elif ch == ",":
            parts.append("".join(cur).strip())
            cur = []
        else:
            cur.append(ch)
    if cur:
        parts.append("".join(cur).strip())
    return parts


def _unescape_rfc2253_value(val: str) -> str:
    out: list[str] = []
    i = 0
    while i < len(val):
        if val[i] == "\\" and i + 1 < len(val):
            out.append(val[i + 1])
            i += 2
        else:
            out.append(val[i])
            i += 1
    return "".join(out)


def _parse_rfc2253_subject(subject_line: str) -> dict[str, str]:
    text = subject_line.strip()
    if text.startswith("subject="):
        text = text[len("subject="):].strip()
    attrs: dict[str, str] = {}
    for rdn in _split_rfc2253_parts(text):
        if "=" not in rdn:
            continue
        k, v = rdn.split("=", 1)
        key = k.strip().upper()
        if key not in attrs:
            attrs[key] = _unescape_rfc2253_value(v.strip())
    return attrs


def _inspect_cert_subjects_by_sha1(keychain_path: str) -> dict[str, dict[str, str]]:
    res = _run(["security", "find-certificate", "-a", "-Z", "-p", keychain_path], check=False)
    if res.returncode != 0:
        return {}
    by_sha1: dict[str, dict[str, str]] = {}
    for match in CERT_BLOCK_RE.finditer(res.stdout):
        sha1 = match.group(1).upper()
        pem = match.group(2)
        subj_res = _run(
            ["/usr/bin/openssl", "x509", "-noout", "-subject", "-nameopt", "RFC2253"],
            input_text=pem + "\n",
            check=False,
        )
        if subj_res.returncode == 0:
            by_sha1[sha1] = _parse_rfc2253_subject(subj_res.stdout)
    return by_sha1


def inspect_keychain_signing_identity(
    keychain_path: str,
    identity_override: str = "",
    team_id_override: str = "",
) -> dict[str, str]:
    """Extract Developer ID Application signing identity and Team ID from a keychain."""
    res = _run(["security", "find-identity", keychain_path])
    identities: list[tuple[str, str]] = []
    seen_sha1: set[str] = set()
    for line in res.stdout.splitlines():
        m = IDENTITY_LINE_RE.match(line)
        if not m:
            continue
        sha1 = m.group(1).upper()
        cn = m.group(2).strip()
        if sha1 not in seen_sha1:
            seen_sha1.add(sha1)
            identities.append((sha1, cn))

    if not identities:
        raise ValueError(
            "No signing identities (certificate with matching private key) found in PKCS#12 archive."
        )

    subjects = _inspect_cert_subjects_by_sha1(keychain_path)
    override_clean = identity_override.strip()
    selected: tuple[str, str] | None = None
    if override_clean:
        override_upper = override_clean.upper()
        for sha1, cn in identities:
            if cn == override_clean or sha1 == override_upper:
                selected = (sha1, cn)
                break
        if selected is None:
            found = [cn for _, cn in identities]
            raise ValueError(
                f"Requested signing identity {override_clean!r} not found in keychain (found: {found})."
            )
    else:
        for sha1, cn in identities:
            subj_cn = (subjects.get(sha1) or {}).get("CN", cn)
            if subj_cn.startswith("Developer ID Application:") or cn.startswith("Developer ID Application:"):
                selected = (sha1, subj_cn or cn)
                break
        if selected is None:
            found = [cn for _, cn in identities]
            raise ValueError(
                f"No 'Developer ID Application:' signing identity found in PKCS#12 archive (found: {found})."
            )

    sha1, resolved_cn = selected
    attrs = subjects.get(sha1) or {}
    if not override_clean and attrs.get("CN"):
        resolved_cn = attrs["CN"]

    team_id = team_id_override.strip() or attrs.get("OU", "").strip()
    if not team_id:
        suffix_match = TEAM_ID_SUFFIX_RE.search(resolved_cn)
        if suffix_match:
            team_id = suffix_match.group(1)

    if not TEAM_ID_VALUE_RE.fullmatch(team_id):
        raise ValueError(
            f"Could not extract a valid 10-character Apple Team ID from certificate {resolved_cn!r} (got {team_id!r})."
        )

    return {
        "sign_identity": resolved_cn,
        "team_id": team_id,
        "sha1": sha1,
    }


def _create_isolated_temp_keychain(tmp_dir: str) -> tuple[str, str]:
    kc_path = os.path.join(tmp_dir, "ar-isolated.keychain-db")
    kc_pass = secrets.token_hex(20)
    _run(["security", "create-keychain", "-p", kc_pass, kc_path])
    _run(["security", "unlock-keychain", "-p", kc_pass, kc_path])
    return kc_path, kc_pass


def _delete_isolated_temp_keychain(kc_path: str | None) -> None:
    if kc_path and os.path.exists(kc_path):
        _run(["security", "delete-keychain", kc_path], check=False)


def inspect_p12_in_isolated_keychain(
    p12_bytes: bytes,
    passphrase: str = "",
    identity_override: str = "",
    team_id_override: str = "",
) -> dict[str, str]:
    """Import a .p12 into an isolated temporary keychain and extract identity + Team ID."""
    if not p12_bytes:
        raise ValueError("PKCS#12 archive is empty.")
    with tempfile.TemporaryDirectory() as tmp_dir:
        p12_path = os.path.join(tmp_dir, "cert.p12")
        _write_secret_file(p12_path, p12_bytes)
        kc_path, _ = _create_isolated_temp_keychain(tmp_dir)
        try:
            _run(
                [
                    "security",
                    "import",
                    p12_path,
                    "-k",
                    kc_path,
                    "-P",
                    passphrase,
                    "-T",
                    "/usr/bin/codesign",
                    "-T",
                    "/usr/bin/security",
                ]
            )
            return inspect_keychain_signing_identity(
                kc_path,
                identity_override=identity_override,
                team_id_override=team_id_override,
            )
        finally:
            _delete_isolated_temp_keychain(kc_path)


def _decode_base64_bytes(raw_b64: str, label: str) -> bytes:
    compact = "".join(raw_b64.split())
    if not compact:
        raise ValueError(f"Empty base64 payload for {label}.")
    try:
        return base64.b64decode(compact, validate=True)
    except binascii.Error as exc:
        raise ValueError(f"Invalid base64 payload for {label}: {exc}") from exc


def _normalize_p8_key_text(raw_value: str) -> str:
    stripped = raw_value.strip()
    if not stripped:
        raise ValueError("App Store Connect .p8 private key is empty.")
    if "-----BEGIN PRIVATE KEY-----" in stripped:
        return stripped + ("\n" if not stripped.endswith("\n") else "")
    decoded = _decode_base64_bytes(stripped, "ASC_API_KEY_P8").decode("utf-8")
    if "-----BEGIN PRIVATE KEY-----" not in decoded:
        raise ValueError("Decoded .p8 payload does not contain a PEM private key block.")
    return decoded + ("\n" if not decoded.endswith("\n") else "")


def parse_release_credentials_env(environ: Mapping[str, str]) -> dict[str, Any]:
    """Parse either bundled APPLE_RELEASE_CREDENTIALS JSON or flat env secrets."""
    bundle_raw = (environ.get(DEFAULT_SECRET_NAME) or "").strip()
    if bundle_raw:
        try:
            payload = json.loads(bundle_raw)
        except json.JSONDecodeError as exc:
            raise ValueError(f"{DEFAULT_SECRET_NAME} is not valid JSON: {exc}") from exc
        if not isinstance(payload, dict):
            raise ValueError(f"{DEFAULT_SECRET_NAME} must decode to a JSON object.")
        p12_b64 = str(payload.get("p12_base64") or "").strip()
        if not p12_b64:
            raise ValueError(f"{DEFAULT_SECRET_NAME}.p12_base64 is required.")
        p12_bytes = _decode_base64_bytes(p12_b64, f"{DEFAULT_SECRET_NAME}.p12_base64")
        p12_password = str(payload.get("p12_password") or "")
        identity_override = str(payload.get("sign_identity") or "").strip()
        team_id_override = str(payload.get("team_id") or "").strip()

        notary = payload.get("notary")
        if not isinstance(notary, dict):
            raise ValueError(f"{DEFAULT_SECRET_NAME}.notary must be an object.")
        mode = str(notary.get("mode") or "").strip()
        if mode == "apple_id":
            apple_id = str(notary.get("apple_id") or "").strip()
            app_password = str(notary.get("app_password") or "").strip()
            if not apple_id or not app_password:
                raise ValueError("apple_id notary credentials require notary.apple_id and notary.app_password.")
            notary_cfg = {
                "mode": "apple_id",
                "apple_id": apple_id,
                "app_password": app_password,
            }
        elif mode == "api_key":
            key_p8 = _normalize_p8_key_text(str(notary.get("key_p8") or ""))
            key_id = str(notary.get("key_id") or "").strip()
            issuer_id = str(notary.get("issuer_id") or "").strip()
            if not key_id:
                raise ValueError("api_key notary credentials require notary.key_id.")
            notary_cfg = {
                "mode": "api_key",
                "key_p8": key_p8,
                "key_id": key_id,
                "issuer_id": issuer_id,
            }
        else:
            raise ValueError(f"Unsupported {DEFAULT_SECRET_NAME}.notary.mode: {mode!r}")

        return {
            "source": "bundle",
            "p12_bytes": p12_bytes,
            "p12_password": p12_password,
            "identity_override": identity_override,
            "team_id_override": team_id_override,
            "notary": notary_cfg,
        }

    # Flat environment fallback
    p12_flat = (environ.get("MACOS_SIGN_CERT_P12") or "").strip()
    if not p12_flat:
        raise ValueError(
            f"Missing release signing secret: set {DEFAULT_SECRET_NAME} (recommended) or MACOS_SIGN_CERT_P12."
        )
    p12_bytes = _decode_base64_bytes(p12_flat, "MACOS_SIGN_CERT_P12")
    p12_password = str(environ.get("MACOS_SIGN_CERT_PASSWORD") or "")
    identity_override = (environ.get("MACOS_SIGN_IDENTITY") or "").strip()
    team_id_override = (environ.get("APPLE_NOTARY_TEAM_ID") or "").strip()

    asc_key_p8_raw = (environ.get("ASC_API_KEY_P8") or "").strip()
    asc_key_id = (environ.get("ASC_API_KEY_ID") or "").strip()
    asc_issuer_id = (environ.get("ASC_API_ISSUER_ID") or "").strip()
    apple_id = (environ.get("APPLE_NOTARY_APPLE_ID") or "").strip()
    app_password = (environ.get("APPLE_NOTARY_APP_PASSWORD") or "").strip()

    if asc_key_p8_raw or asc_key_id:
        if not (asc_key_p8_raw and asc_key_id):
            raise ValueError("Flat App Store Connect notary credentials require both ASC_API_KEY_P8 and ASC_API_KEY_ID.")
        notary_cfg = {
            "mode": "api_key",
            "key_p8": _normalize_p8_key_text(asc_key_p8_raw),
            "key_id": asc_key_id,
            "issuer_id": asc_issuer_id,
        }
    elif apple_id or app_password:
        if not (apple_id and app_password):
            raise ValueError(
                "Flat Apple ID notary credentials require both APPLE_NOTARY_APPLE_ID and APPLE_NOTARY_APP_PASSWORD."
            )
        notary_cfg = {
            "mode": "apple_id",
            "apple_id": apple_id,
            "app_password": app_password,
        }
    else:
        raise ValueError(
            f"Missing notarization credentials: set {DEFAULT_SECRET_NAME}, "
            "APPLE_NOTARY_APPLE_ID + APPLE_NOTARY_APP_PASSWORD, or ASC_API_KEY_P8 + ASC_API_KEY_ID."
        )

    return {
        "source": "flat",
        "p12_bytes": p12_bytes,
        "p12_password": p12_password,
        "identity_override": identity_override,
        "team_id_override": team_id_override,
        "notary": notary_cfg,
    }


def _store_notary_credentials(
    keychain_path: str,
    notary_profile: str,
    notary_cfg: Mapping[str, Any],
    *,
    team_id: str,
    validate: bool,
) -> None:
    flag = "--validate" if validate else "--no-validate"
    mode = str(notary_cfg["mode"])
    with tempfile.TemporaryDirectory() as tmp_dir:
        cmd = [
            "xcrun",
            "notarytool",
            "store-credentials",
            notary_profile,
            "--keychain",
            keychain_path,
            flag,
        ]
        stdin_payload: str | None = None
        if mode == "apple_id":
            cmd.extend(
                [
                    "--apple-id",
                    str(notary_cfg["apple_id"]),
                    "--team-id",
                    team_id,
                    "--password",
                    str(notary_cfg["app_password"]),
                ]
            )
        elif mode == "api_key":
            p8_path = os.path.join(tmp_dir, f"AuthKey_{notary_cfg['key_id']}.p8")
            _write_secret_file(p8_path, str(notary_cfg["key_p8"]).encode("utf-8"))
            cmd.extend(["--key", p8_path, "--key-id", str(notary_cfg["key_id"])])
            issuer_id = str(notary_cfg.get("issuer_id") or "").strip()
            if issuer_id:
                cmd.extend(["--issuer", issuer_id])
            else:
                stdin_payload = "\n"
        else:
            raise ValueError(f"Unsupported notary mode: {mode!r}")
        _run(cmd, input_text=stdin_payload)


def prepare_ci_keychain(
    keychain_path: str,
    keychain_password: str,
    notary_profile: str,
    environ: Mapping[str, str],
    validate_notary: bool = False,
) -> dict[str, str]:
    """Import .p12, resolve identity + Team ID, and store notary profile into keychain_path."""
    parsed = parse_release_credentials_env(environ)
    with tempfile.TemporaryDirectory() as tmp_dir:
        p12_path = os.path.join(tmp_dir, "signing-cert.p12")
        _write_secret_file(p12_path, parsed["p12_bytes"])
        _run(
            [
                "security",
                "import",
                p12_path,
                "-k",
                keychain_path,
                "-P",
                parsed["p12_password"],
                "-T",
                "/usr/bin/codesign",
                "-T",
                "/usr/bin/security",
            ]
        )
    _run(
        [
            "security",
            "set-key-partition-list",
            "-S",
            DEFAULT_KEYCHAIN_PARTITION_LIST,
            "-s",
            "-k",
            keychain_password,
            keychain_path,
        ]
    )
    resolved = inspect_keychain_signing_identity(
        keychain_path,
        identity_override=parsed["identity_override"],
        team_id_override=parsed["team_id_override"],
    )
    _store_notary_credentials(
        keychain_path=keychain_path,
        notary_profile=notary_profile,
        notary_cfg=parsed["notary"],
        team_id=resolved["team_id"],
        validate=validate_notary,
    )
    return {
        "sign_identity": resolved["sign_identity"],
        "team_id": resolved["team_id"],
        "sha1": resolved["sha1"],
        "notary_mode": str(parsed["notary"]["mode"]),
    }


def build_bundle_payload(
    *,
    p12_bytes: bytes,
    p12_password: str = "",
    notary_mode: str,
    apple_id: str = "",
    app_password: str = "",
    key_p8: str = "",
    key_id: str = "",
    issuer_id: str = "",
    sign_identity: str = "",
    team_id: str = "",
) -> dict[str, Any]:
    """Construct validated APPLE_RELEASE_CREDENTIALS JSON bundle payload."""
    if not p12_bytes:
        raise ValueError("p12_bytes must not be empty.")
    payload: dict[str, Any] = {
        "version": 1,
        "p12_base64": base64.b64encode(p12_bytes).decode("ascii"),
    }
    if p12_password:
        payload["p12_password"] = p12_password
    if sign_identity.strip():
        payload["sign_identity"] = sign_identity.strip()
    if team_id.strip():
        payload["team_id"] = team_id.strip()

    if notary_mode == "apple_id":
        if not apple_id.strip() or not app_password.strip():
            raise ValueError("apple_id mode requires non-empty apple_id and app_password.")
        payload["notary"] = {
            "mode": "apple_id",
            "apple_id": apple_id.strip(),
            "app_password": app_password.strip(),
        }
    elif notary_mode == "api_key":
        if not key_id.strip():
            raise ValueError("api_key mode requires non-empty key_id.")
        notary_obj: dict[str, str] = {
            "mode": "api_key",
            "key_id": key_id.strip(),
            "key_p8": _normalize_p8_key_text(key_p8),
        }
        if issuer_id.strip():
            notary_obj["issuer_id"] = issuer_id.strip()
        payload["notary"] = notary_obj
    else:
        raise ValueError(f"Unsupported notary_mode: {notary_mode!r}")

    return payload


def _infer_key_id_from_path(p8_path: str) -> str:
    match = AUTH_KEY_FILENAME_RE.search(os.path.basename(p8_path))
    return match.group(1) if match else ""


def _prompt_non_empty(prompt_text: str, *, secret: bool = False) -> str:
    while True:
        val = (getpass.getpass(prompt_text) if secret else input(prompt_text)).strip()
        if val:
            return val
        print("Value cannot be empty. Please try again.", file=sys.stderr)


def _run_local_provisioning(args: argparse.Namespace) -> int:
    interactive = sys.stdin.isatty()
    p12_path_raw = (args.p12 or "").strip()
    if not p12_path_raw:
        if not interactive:
            raise ValueError("--p12 is required in non-interactive mode.")
        p12_path_raw = _prompt_non_empty("Path to exported Developer ID Application .p12 file: ")
    p12_path = os.path.abspath(os.path.expanduser(p12_path_raw))
    if not os.path.isfile(p12_path):
        raise FileNotFoundError(f".p12 file not found: {p12_path}")
    with open(p12_path, "rb") as fh:
        p12_bytes = fh.read()

    if args.p12_password is not None:
        p12_password = args.p12_password
    elif interactive:
        p12_password = getpass.getpass("Passphrase for .p12 file (press Enter if exported with empty passphrase): ")
    else:
        p12_password = ""

    cert_info = inspect_p12_in_isolated_keychain(p12_bytes, passphrase=p12_password)
    print(f"Verified signing identity: {cert_info['sign_identity']}")
    print(f"Auto-extracted Team ID:   {cert_info['team_id']}")

    notary_mode = args.notary_mode
    if not notary_mode:
        if interactive:
            print("\nSelect Apple notarization authentication method:")
            print("  1) Apple ID + App-Specific Password (easiest for personal Developer ID)")
            print("  2) App Store Connect API Key (.p8)")
            choice = input("Choice [1/2] (default 1): ").strip() or "1"
            notary_mode = "api_key" if choice == "2" else "apple_id"
        elif args.asc_key_p8:
            notary_mode = "api_key"
        else:
            notary_mode = "apple_id"

    apple_id = (args.apple_id or "").strip()
    app_password = args.app_password or ""
    key_p8_text = ""
    key_id = (args.asc_key_id or "").strip()
    issuer_id = (args.asc_issuer_id or "").strip()

    if notary_mode == "apple_id":
        if not apple_id:
            if not interactive:
                raise ValueError("--apple-id is required for apple_id notary mode.")
            apple_id = _prompt_non_empty("Apple ID email for notarization: ")
        if not app_password:
            if not interactive:
                raise ValueError("--app-password is required for apple_id notary mode.")
            app_password = _prompt_non_empty("App-Specific Password (xxxx-xxxx-xxxx-xxxx): ", secret=True)
    else:
        p8_path_raw = (args.asc_key_p8 or "").strip()
        if not p8_path_raw:
            if not interactive:
                raise ValueError("--asc-key-p8 is required for api_key notary mode.")
            p8_path_raw = _prompt_non_empty("Path to App Store Connect AuthKey_*.p8 file: ")
        p8_path = os.path.abspath(os.path.expanduser(p8_path_raw))
        if not os.path.isfile(p8_path):
            raise FileNotFoundError(f".p8 key file not found: {p8_path}")
        with open(p8_path, "r", encoding="utf-8") as fh:
            key_p8_text = fh.read()
        if not key_id:
            key_id = _infer_key_id_from_path(p8_path)
        if not key_id:
            if not interactive:
                raise ValueError("--asc-key-id could not be inferred from filename and was not provided.")
            key_id = _prompt_non_empty("App Store Connect Key ID: ")
        if not issuer_id and interactive:
            issuer_id = input("App Store Connect Issuer ID UUID (press Enter to omit for Individual keys): ").strip()

    payload = build_bundle_payload(
        p12_bytes=p12_bytes,
        p12_password=p12_password,
        notary_mode=notary_mode,
        apple_id=apple_id,
        app_password=app_password,
        key_p8=key_p8_text,
        key_id=key_id,
        issuer_id=issuer_id,
    )
    payload_json = json.dumps(payload, separators=(",", ":"), sort_keys=True)

    # Verify both .p12 and notary credentials in an isolated temporary keychain before uploading/saving.
    with tempfile.TemporaryDirectory() as tmp_dir:
        kc_path, kc_pass = _create_isolated_temp_keychain(tmp_dir)
        try:
            prepare_ci_keychain(
                keychain_path=kc_path,
                keychain_password=kc_pass,
                notary_profile=f"ar-local-verify-{os.getpid()}",
                environ={DEFAULT_SECRET_NAME: payload_json},
                validate_notary=not args.skip_online_validate,
            )
        finally:
            _delete_isolated_temp_keychain(kc_path)

    if args.dry_run_json:
        out_path = os.path.abspath(os.path.expanduser(args.dry_run_json))
        parent = os.path.dirname(out_path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        _write_secret_file(out_path, (payload_json + "\n").encode("utf-8"))
        print(f"Wrote 0600 dry-run release secret bundle to {out_path}")
        return 0

    if not shutil.which("gh"):
        raise RuntimeError("GitHub CLI ('gh') is required to upload repository secrets.")
    _run(
        ["gh", "secret", "set", args.secret_name, "-R", args.repo],
        input_text=payload_json,
    )
    print(f"Uploaded single bundled secret {args.secret_name} to {args.repo}.")
    return 0


def _append_github_env(github_env_path: str, resolved: Mapping[str, str]) -> None:
    lines = [
        f"RESOLVED_SIGN_IDENTITY={resolved['sign_identity']}\n",
        f"RESOLVED_TEAM_ID={resolved['team_id']}\n",
    ]
    with open(github_env_path, "a", encoding="utf-8") as fh:
        fh.writelines(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Provision or load simplified macOS release signing & notarization credentials."
    )
    parser.add_argument(
        "--ci-prepare-keychain",
        default=None,
        help="CI mode: import release secret into an already-created temporary keychain path.",
    )
    parser.add_argument(
        "--keychain-password-env",
        default="KEYCHAIN_PASS",
        help="Environment variable name holding the CI temporary keychain password.",
    )
    parser.add_argument(
        "--notary-profile",
        default="ar-notary-ci",
        help="Notary profile name stored in the CI temporary keychain.",
    )
    parser.add_argument(
        "--github-env",
        default=None,
        help="Optional $GITHUB_ENV file path to write RESOLVED_SIGN_IDENTITY and RESOLVED_TEAM_ID.",
    )
    parser.add_argument(
        "--validate-notary",
        action="store_true",
        help="Validate notary credentials online during --ci-prepare-keychain.",
    )
    parser.add_argument("--p12", default=None, help="Path to exported Developer ID Application .p12 archive.")
    parser.add_argument(
        "--p12-password",
        default=None,
        help="Optional .p12 passphrase (defaults to empty string if omitted in non-interactive mode).",
    )
    parser.add_argument(
        "--notary-mode",
        choices=["apple_id", "api_key"],
        default=None,
        help="Notary authentication mode (apple_id or api_key).",
    )
    parser.add_argument("--apple-id", default=None, help="Apple ID email for apple_id notary mode.")
    parser.add_argument("--app-password", default=None, help="App-Specific Password for apple_id notary mode.")
    parser.add_argument("--asc-key-p8", default=None, help="Path to App Store Connect AuthKey_*.p8 file.")
    parser.add_argument(
        "--asc-key-id",
        default=None,
        help="App Store Connect Key ID (auto-inferred from AuthKey_<ID>.p8 filename when omitted).",
    )
    parser.add_argument("--asc-issuer-id", default="", help="Optional App Store Connect Issuer ID UUID.")
    parser.add_argument("-R", "--repo", default=DEFAULT_REPO, help=f"GitHub repository (default: {DEFAULT_REPO}).")
    parser.add_argument(
        "--secret-name",
        default=DEFAULT_SECRET_NAME,
        help=f"GitHub secret name (default: {DEFAULT_SECRET_NAME}).",
    )
    parser.add_argument(
        "--skip-online-validate",
        action="store_true",
        help="Skip online Apple notary server check during local bundle verification.",
    )
    parser.add_argument(
        "--dry-run-json",
        default=None,
        help="Write the bundled secret JSON (0600) to a file instead of uploading via gh secret set.",
    )
    args = parser.parse_args(argv)

    if args.ci_prepare_keychain:
        kc_pass = os.environ.get(args.keychain_password_env)
        if kc_pass is None:
            raise ValueError(f"Missing keychain password environment variable: {args.keychain_password_env}")
        resolved = prepare_ci_keychain(
            keychain_path=args.ci_prepare_keychain,
            keychain_password=kc_pass,
            notary_profile=args.notary_profile,
            environ=os.environ,
            validate_notary=args.validate_notary,
        )
        if args.github_env:
            _append_github_env(args.github_env, resolved)
        summary = {k: v for k, v in resolved.items()}
        print(json.dumps(summary, indent=2))
        return 0

    return _run_local_provisioning(args)


if __name__ == "__main__":
    raise SystemExit(main())
