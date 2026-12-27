#!/usr/bin/env python3
"""Deterministic local protocol lint, Gmail JSON verification, and atomic ledger CLI.

Hard safety boundary:
- Local file I/O and deterministic validation ONLY.
- Zero network calls, zero subprocess/gmail invocations, zero outbound send/draft/closure decisions.
- Outputs structured JSON to stdout. Exit codes: 0 = ok, 2 = validation failure, 1 = CLI/I/O error, 3 = ledger busy.
"""

from __future__ import annotations

import argparse
import base64
import binascii
from contextlib import ExitStack, contextmanager
import csv
from datetime import datetime, timezone
import errno
import hashlib
import io
import json
import math
import os
import re
import stat
from statistics import median
import sys
import tempfile
from email.headerregistry import HeaderRegistry
from pathlib import Path
from typing import Any, Iterator

try:
    import fcntl
except ImportError:  # pragma: no cover - non-POSIX platforms
    fcntl = None  # type: ignore[assignment]

PROTOCOL_VERSION = "agent-dispatch/v1"
LEDGER_SCHEMA_VERSION = "antigravity-ledger-v1"
ACCEPTED_RECEIPT_SCHEMA_VERSION = "accepted-receipt-v1"

REQUIRED_HEADER_KEYS = (
    "protocol",
    "kind",
    "task_slug",
    "request_id",
    "in_reply_to",
    "from",
    "to",
    "mode",
    "reply_policy",
)
REQUIRED_HEADER_SET = set(REQUIRED_HEADER_KEYS)
KNOWN_AGENTS = {"codex", "dot", "gemini_app", "antigravity", "grok", "duet"}
ARCHIVE_REVIEWER_ROLES = ("codex", "dot", "gemini", "grok")
ARCHIVE_REVIEWER_ROLE_SET = set(ARCHIVE_REVIEWER_ROLES)

REVIEW_BINDING_PREFIX = "Review-Binding-v1"
REVIEW_BINDING_KEYS = (
    "review_id",
    "phase",
    "round",
    "target",
    "proposal_sha256",
    "required_reviewers",
)

RE_HEADER_LINE = re.compile(r"^([a-z_]+): ([^\r\n]+)$")
RE_EMBEDDED_CTRL_FIELD = re.compile(
    r"\s+(?:protocol|kind|task_slug|request_id|in_reply_to|from|to|mode|reply_policy):"
)
RE_SLUG = re.compile(r"^[a-z0-9_]{1,48}$")
RE_REQ_ID = re.compile(r"^[a-z0-9_]{1,64}$")
RE_NONCE_SUFFIX = re.compile(r"_[0-9a-f]{6}$")
RE_AGENT_ID = re.compile(r"^[a-z0-9_]{1,32}$")
RE_VERDICT_LINE = re.compile(r"^review_verdict: (approved|changes_requested)$")
RE_SHA256 = re.compile(r"^[0-9a-f]{64}$")
RE_REVIEW_ID = re.compile(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}-[a-z0-9][a-z0-9_-]{0,63}-[a-f0-9]{4}$")
RE_PHASE = re.compile(r"^(?:proposal|impl|final|batch[1-9][0-9]*(?:-final)?|combined-final)$")
RE_GIT_TARGET = re.compile(r"^(?:[a-f0-9]{40}|[a-f0-9]{64})$")
RE_GROUP_ID = re.compile(r"^[A-Za-z0-9._:-]{1,64}$")
RE_POLL_ID = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")
RE_INTERNAL_DATE_MS = re.compile(r"^[0-9]{1,16}$")
RE_B64URL = re.compile(r"^[A-Za-z0-9_-]*={0,2}$")
RE_ABS_HOME = re.compile(r"(?<![A-Za-z0-9_])(/Users/[^/\s]+/|/home/[^/\s]+/|[A-Za-z]:\\Users\\[^\\\s]+\\)")
RE_DUP_CTRL_HDR = re.compile(
    r"^(protocol|kind|task_slug|request_id|in_reply_to|from|to|mode|reply_policy):\s",
    re.MULTILINE,
)
RE_FENCED_CODE = re.compile(r"(?m)^\s*```")
RE_ATX_HEADING = re.compile(r"(?m)^#{1,6}\s+")
RE_BOLD_MD = re.compile(r"\*\*[^*\n]+\*\*")

DEFAULT_EFFECT_STAGES = {
    "local_write_state": "pending",
    "selftest_state": "pending",
    "remote_sync_state": "not_applicable",
    "confirm_card_state": "not_applicable",
    "next_round_sent_state": "not_applicable",
    "listener_cleanup_state": "not_mounted",
    "closure_notice_state": "not_applicable",
}

HEADER_REGISTRY = HeaderRegistry()


class UnsafePathError(Exception):
    """Raised when a path fails symlink, ownership, or permission checks."""


def emit(payload: dict[str, Any], exit_code: int) -> None:
    json.dump(payload, sys.stdout, indent=2, sort_keys=True, ensure_ascii=False)
    sys.stdout.write("\n")
    sys.exit(exit_code)


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def canonical_json_sha256(obj: Any) -> str:
    return sha256_text(json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False))


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_utc_iso(value: Any) -> str | None:
    if not isinstance(value, str) or not value.strip():
        return None
    raw = value.strip()
    if raw.endswith("Z"):
        raw_dt = raw[:-1] + "+00:00"
    else:
        raw_dt = raw
    try:
        dt = datetime.fromisoformat(raw_dt)
        if dt.tzinfo is None:
            return None
        return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
    except (ValueError, OverflowError):
        return None


def valid_epoch_ms(raw: Any) -> int | None:
    # Bound both JSON number and string inputs to representable UTC timestamps.
    return raw if type(raw) is int and 0 <= raw <= 253402300799999 else None


def parse_internal_date_ms(msg: dict[str, Any]) -> int | None:
    raw = msg.get("internalDate")
    if isinstance(raw, str) and RE_INTERNAL_DATE_MS.fullmatch(raw.strip()):
        raw = int(raw.strip())
    return valid_epoch_ms(raw)


def _is_allowed_system_alias(prefix: Path, st: os.stat_result) -> bool:
    if not stat.S_ISLNK(st.st_mode) or st.st_uid != 0:
        return False
    p_str = str(prefix)
    if p_str not in {"/tmp", "/var"}:
        return False
    return os.path.realpath(p_str) in {"/private/tmp", "/private/var"}


def _check_trusted_ancestors(real_dir: Path, uid: int) -> None:
    for anc in reversed(real_dir.parents):
        try:
            st = os.lstat(anc)
        except OSError as exc:
            raise UnsafePathError(f"cannot stat ancestor {anc}: {exc}") from exc
        if not stat.S_ISDIR(st.st_mode):
            raise UnsafePathError(f"ancestor is not a directory: {anc}")
        if st.st_uid not in {uid, 0}:
            raise UnsafePathError(f"untrusted owner on ancestor {anc}: uid={st.st_uid}")
        if (st.st_mode & 0o022) != 0:
            if not (st.st_uid == 0 and (st.st_mode & stat.S_ISVTX) != 0):
                raise UnsafePathError(f"unsafe writable ancestor {anc}: mode={oct(st.st_mode & 0o7777)}")


def check_safe_dir_path(
    raw_path: str | Path,
    *,
    require_0700: bool,
    create: bool = False,
) -> Path:
    raw_str = str(raw_path)
    if not raw_str or "\x00" in raw_str:
        raise UnsafePathError("empty or NUL directory path")
    p = Path(raw_str)
    if ".." in p.parts:
        raise UnsafePathError(f"parent traversal '..' rejected in path: {raw_str!r}")
    if not p.is_absolute():
        p = Path(os.path.realpath(os.getcwd())) / p
    uid = os.getuid()

    parts = p.parts
    cur = Path(parts[0])
    for idx in range(1, len(parts)):
        part = parts[idx]
        if part in {"", "."}:
            continue
        cur = cur / part
        is_last = idx == len(parts) - 1
        try:
            st = os.lstat(cur)
        except FileNotFoundError:
            if is_last and create:
                try:
                    os.mkdir(cur, 0o700)
                except FileExistsError:
                    pass
                st = os.lstat(cur)
            else:
                raise UnsafePathError(f"directory does not exist: {cur}")
        except OSError as exc:
            raise UnsafePathError(f"cannot stat directory component {cur}: {exc}") from exc

        if stat.S_ISLNK(st.st_mode):
            if is_last or not _is_allowed_system_alias(cur, st):
                raise UnsafePathError(f"symlink rejected in directory path: {cur}")
            continue
        if not stat.S_ISDIR(st.st_mode):
            raise UnsafePathError(f"non-directory component in path: {cur}")
        if not is_last:
            if st.st_uid not in {uid, 0}:
                raise UnsafePathError(f"untrusted owner on parent {cur}: uid={st.st_uid}")
            if (st.st_mode & 0o022) != 0:
                if not (st.st_uid == 0 and (st.st_mode & stat.S_ISVTX) != 0):
                    raise UnsafePathError(f"unsafe writable parent {cur}: mode={oct(st.st_mode & 0o7777)}")

    real = Path(os.path.realpath(str(cur)))
    _check_trusted_ancestors(real, uid)
    st_final = os.lstat(real)
    if not stat.S_ISDIR(st_final.st_mode):
        raise UnsafePathError(f"target is not a directory: {real}")
    if st_final.st_uid != uid:
        raise UnsafePathError(f"directory owner mismatch on {real}: uid={st_final.st_uid} != {uid}")
    mode = st_final.st_mode & 0o7777
    if require_0700:
        if mode != 0o700:
            raise UnsafePathError(f"private directory {real} must be mode 0700, got {oct(mode)}")
    else:
        if (mode & 0o022) != 0:
            raise UnsafePathError(f"directory {real} must not be group/other writable, got {oct(mode)}")
    return real


def check_safe_existing_file(path: Path, *, require_0600: bool = False) -> os.stat_result:
    uid = os.getuid()
    try:
        st = os.lstat(path)
    except OSError as exc:
        raise UnsafePathError(f"cannot stat file {path}: {exc}") from exc
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        raise UnsafePathError(f"file must be a regular non-symlink file: {path}")
    if st.st_uid != uid:
        raise UnsafePathError(f"file owner mismatch on {path}: uid={st.st_uid} != {uid}")
    if st.st_nlink != 1:
        raise UnsafePathError(f"file must have nlink == 1: {path} (nlink={st.st_nlink})")
    if st.st_mode & 0o022:
        raise UnsafePathError(f"file must not be group/other writable: {path}")
    if require_0600 and (st.st_mode & 0o7777) != 0o600:
        raise UnsafePathError(f"file {path} must be mode 0600, got {oct(st.st_mode & 0o7777)}")
    return st


def read_safe_bytes(path: str | Path, *, require_0600: bool = False, max_bytes: int = 16 * 1024 * 1024) -> bytes:
    raw_str = str(path)
    if not raw_str or "\x00" in raw_str:
        raise UnsafePathError("empty or NUL file path")
    p = Path(raw_str)
    if not p.name or p.name in {".", ".."}:
        raise UnsafePathError(f"invalid file name in path: {raw_str!r}")
    parent_real = check_safe_dir_path(p.parent, require_0700=False, create=False)
    target = parent_real / p.name
    before = check_safe_existing_file(target, require_0600=require_0600)
    if before.st_size > max_bytes:
        raise UnsafePathError(f"file exceeds max size {max_bytes}: {target}")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(str(target), flags)
    except OSError as exc:
        raise UnsafePathError(f"failed safe open on {target}: {exc}") from exc
    try:
        st = os.fstat(fd)
        if (
            not stat.S_ISREG(st.st_mode)
            or st.st_uid != os.getuid()
            or st.st_nlink != 1
            or st.st_mode & 0o022
            or st.st_dev != before.st_dev
            or st.st_ino != before.st_ino
        ):
            raise UnsafePathError(f"file identity changed or unsafe on open: {target}")
        if require_0600 and (st.st_mode & 0o7777) != 0o600:
            raise UnsafePathError(f"file mode unsafe on open: {target}")
        with os.fdopen(fd, "rb") as fh:
            fd = -1
            data = fh.read(max_bytes + 1)
        if len(data) > max_bytes:
            raise UnsafePathError(f"file exceeds max size {max_bytes}: {target}")
        return data
    finally:
        if fd >= 0:
            os.close(fd)


def write_exclusive_private_file(file_path: str | Path, content: str) -> Path:
    raw_str = str(file_path)
    if not raw_str or "\x00" in raw_str:
        raise UnsafePathError("empty or NUL output file path")
    p = Path(raw_str)
    if not p.name or p.name in {".", ".."}:
        raise UnsafePathError(f"invalid output filename: {raw_str!r}")
    parent_real = check_safe_dir_path(p.parent, require_0700=True, create=False)
    target = parent_real / p.name
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    old_umask = os.umask(0o077)
    try:
        fd = os.open(str(target), flags, 0o600)
    except OSError as exc:
        raise UnsafePathError(f"exclusive private file creation failed for {target}: {exc}") from exc
    finally:
        os.umask(old_umask)
    try:
        st = os.fstat(fd)
        if (
            not stat.S_ISREG(st.st_mode)
            or st.st_uid != os.getuid()
            or st.st_nlink != 1
            or (st.st_mode & 0o7777) != 0o600
        ):
            raise UnsafePathError(f"created file failed safety verification: {target}")
        data = content.encode("utf-8")
        with os.fdopen(fd, "wb") as fh:
            fd = -1
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        return target
    except Exception:
        if fd >= 0:
            os.close(fd)
        try:
            os.unlink(target)
        except OSError:
            pass
        raise


def derive_parallel_ledger_path(
    ledger_root: str,
    peer_email: str,
    task_slug: str,
    *,
    create_root: bool = False,
) -> Path:
    if not RE_SLUG.fullmatch(task_slug):
        raise UnsafePathError(f"invalid task_slug for ledger path derivation: {task_slug!r}")
    norm_peer = peer_email.strip().lower()
    if "@" not in norm_peer or any(ch.isspace() for ch in norm_peer):
        raise UnsafePathError(f"invalid peer_email for ledger path derivation: {peer_email!r}")
    root_real = check_safe_dir_path(ledger_root, require_0700=True, create=create_root)
    key_hash = hashlib.sha256(f"{norm_peer}\x00{task_slug}".encode("utf-8")).hexdigest()[:16]
    return root_real / f"{task_slug}__{key_hash}.json"


def resolve_safe_ledger_paths(
    ledger_path: str | Path,
    *,
    create_parent: bool = False,
) -> tuple[Path, Path]:
    raw_str = str(ledger_path)
    if not raw_str or "\x00" in raw_str:
        raise UnsafePathError("empty or NUL ledger path")
    p = Path(raw_str)
    if not p.name or p.name in {".", ".."}:
        raise UnsafePathError(f"invalid ledger filename: {raw_str!r}")
    parent_real = check_safe_dir_path(p.parent, require_0700=False, create=create_parent)
    ledger_real = parent_real / p.name
    lock_real = parent_real / f".{p.name}.lock"
    if os.path.lexists(ledger_real):
        check_safe_existing_file(ledger_real, require_0600=False)
    if os.path.lexists(lock_real):
        check_safe_existing_file(lock_real, require_0600=True)
    return ledger_real, lock_real


@contextmanager
def ledger_lock(
    ledger_path: str | Path,
    *,
    exclusive: bool,
    create_parent: bool = False,
) -> Iterator[Path]:
    if fcntl is None or not hasattr(fcntl, "flock"):
        emit(
            {
                "ok": False,
                "error_code": "flock_unavailable",
                "errors": ["POSIX flock unavailable on this platform; unprotected ledger access forbidden"],
            },
            1,
        )
    try:
        ledger_real, lock_real = resolve_safe_ledger_paths(ledger_path, create_parent=create_parent)
    except UnsafePathError as exc:
        emit({"ok": False, "error_code": "unsafe_ledger_path", "errors": [str(exc)]}, 2)

    flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
    old_umask = os.umask(0o077)
    try:
        lock_fd = os.open(str(lock_real), flags, 0o600)
    except OSError as exc:
        emit({"ok": False, "error_code": "unsafe_ledger_lock", "errors": [f"cannot open ledger lock {lock_real}: {exc}"]}, 2)
    finally:
        os.umask(old_umask)

    try:
        st = os.fstat(lock_fd)
        if (
            not stat.S_ISREG(st.st_mode)
            or st.st_uid != os.getuid()
            or st.st_nlink != 1
            or (st.st_mode & 0o7777) != 0o600
        ):
            emit(
                {
                    "ok": False,
                    "error_code": "unsafe_ledger_lock",
                    "errors": [f"ledger lock file failed safety verification: {lock_real}"],
                },
                2,
            )
        lock_mode = (fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH) | fcntl.LOCK_NB
        try:
            fcntl.flock(lock_fd, lock_mode)
        except OSError as exc:
            if exc.errno in {errno.EAGAIN, errno.EACCES, errno.EWOULDBLOCK}:
                emit(
                    {
                        "ok": False,
                        "error_code": "ledger_busy",
                        "errors": [f"ledger lock busy: {lock_real}"],
                    },
                    3,
                )
            emit(
                {
                    "ok": False,
                    "error_code": "flock_error",
                    "errors": [f"flock failed on {lock_real}: {exc}"],
                },
                1,
            )
        # Re-check ledger path after lock acquisition in case it changed while racing
        if os.path.lexists(ledger_real):
            try:
                check_safe_existing_file(ledger_real, require_0600=False)
            except UnsafePathError as exc:
                emit({"ok": False, "error_code": "unsafe_ledger_path", "errors": [str(exc)]}, 2)
        yield ledger_real
    finally:
        try:
            os.close(lock_fd)
        except OSError:
            pass


def load_json_file(path: str) -> Any:
    try:
        with open(path, "r", encoding="utf-8") as fh:
            return json.load(fh)
    except Exception as exc:
        emit({"ok": False, "errors": [f"failed to load JSON {path}: {exc}"]}, 1)


def load_safe_json_file(path: str | Path, *, require_0600: bool = False) -> Any:
    try:
        raw = read_safe_bytes(path, require_0600=require_0600)
    except UnsafePathError as exc:
        emit({"ok": False, "error_code": "unsafe_file", "errors": [str(exc)]}, 2)
    try:
        return json.loads(raw.decode("utf-8", errors="strict"))
    except Exception as exc:
        emit({"ok": False, "errors": [f"failed to parse JSON {path}: {exc}"]}, 1)


def atomic_write_json(path: str | Path, data: dict[str, Any]) -> None:
    target = Path(path)
    if os.path.lexists(target):
        check_safe_existing_file(target, require_0600=False)
    old_umask = os.umask(0o077)
    try:
        fd, tmp_name = tempfile.mkstemp(dir=str(target.parent), prefix=".ledger_", suffix=".tmp")
    finally:
        os.umask(old_umask)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, indent=2, sort_keys=True, ensure_ascii=False)
            fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, str(target))
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


# ---------------------------------------------------------------------------
# Strict RFC 5322 address parsing & RFC 8601 Authentication-Results parsing
# ---------------------------------------------------------------------------


def parse_address_header(
    headers_list: list[dict[str, Any]],
    header_name: str,
    *,
    allow_multiple_addresses: bool = False,
) -> tuple[list[str], list[str]]:
    errors: list[str] = []
    matches = [
        h.get("value", "")
        for h in headers_list
        if isinstance(h, dict) and str(h.get("name", "")).lower() == header_name.lower()
    ]
    if len(matches) != 1:
        return [], [f"expected exactly 1 {header_name} header, found {len(matches)}"]
    raw_val = matches[0]
    if not isinstance(raw_val, str) or not raw_val.strip():
        return [], [f"empty {header_name} header"]
    if "\r" in raw_val or "\n" in raw_val:
        return [], [f"raw line break in {header_name} header"]

    try:
        parsed = HEADER_REGISTRY(header_name, raw_val)
    except Exception as exc:
        return [], [f"RFC 5322 parse error on {header_name}: {exc}"]

    if getattr(parsed, "defects", None):
        return [], [f"RFC 5322 defects on {header_name}: {[str(d) for d in parsed.defects]}"]

    groups = getattr(parsed, "groups", ())
    for grp in groups:
        if grp.display_name is not None:
            return [], [f"RFC 5322 group syntax forbidden in {header_name}"]

    addrs = getattr(parsed, "addresses", ())
    if not addrs:
        return [], [f"no address parsed in {header_name}"]
    if not allow_multiple_addresses and len(addrs) != 1:
        return [], [f"expected single RFC 5322 address in {header_name}, found {len(addrs)}"]

    out: list[str] = []
    for addr in addrs:
        if not addr.username or not addr.domain or not addr.addr_spec:
            errors.append(f"incomplete addr-spec in {header_name}: {addr!r}")
            continue
        spec = addr.addr_spec.strip().lower()
        if any(c.isspace() for c in spec) or "@" not in spec:
            errors.append(f"invalid addr-spec in {header_name}: {spec!r}")
            continue
        out.append(spec)
    return out, errors


def strip_rfc_comments(raw: str) -> tuple[str | None, str | None]:
    """Strip nested RFC 5322 comments (...) outside double-quoted strings."""
    out: list[str] = []
    in_quotes = False
    escaped = False
    depth = 0
    for ch in raw:
        if in_quotes:
            if depth == 0:
                out.append(ch)
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_quotes = False
            continue
        if depth > 0:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
                if depth == 0:
                    out.append(" ")
            continue
        if ch == '"':
            in_quotes = True
            out.append(ch)
        elif ch == "(":
            depth = 1
        elif ch == ")":
            return None, "unmatched closing parenthesis in Authentication-Results"
        else:
            out.append(ch)
    if in_quotes:
        return None, "unterminated quoted string in Authentication-Results"
    if depth != 0:
        return None, "unterminated comment in Authentication-Results"
    return "".join(out), None


def split_unquoted(text: str, delimiter: str) -> list[str]:
    parts: list[str] = []
    cur: list[str] = []
    in_quotes = False
    escaped = False
    for ch in text:
        if in_quotes:
            cur.append(ch)
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_quotes = False
            continue
        if ch == '"':
            in_quotes = True
            cur.append(ch)
        elif ch == delimiter:
            parts.append("".join(cur))
            cur = []
        else:
            cur.append(ch)
    parts.append("".join(cur))
    return parts


def tokenize_props(text: str) -> list[str]:
    tokens: list[str] = []
    cur: list[str] = []
    in_quotes = False
    escaped = False
    for ch in text:
        if in_quotes:
            if escaped:
                cur.append(ch)
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_quotes = False
            else:
                cur.append(ch)
            continue
        if ch == '"':
            in_quotes = True
        elif ch.isspace():
            if cur:
                tokens.append("".join(cur))
                cur = []
        else:
            cur.append(ch)
    if cur:
        tokens.append("".join(cur))
    return tokens


def parse_topmost_auth_results(
    headers_list: list[dict[str, Any]],
    peer_domain: str,
) -> dict[str, Any]:
    """Inspect ONLY the topmost Authentication-Results header for mx.google.com alignment."""
    peer_domain = peer_domain.strip().lower()
    result: dict[str, Any] = {
        "transport_auth_passed": False,
        "authserv_id": None,
        "dkim_results": [],
        "dmarc_results": [],
        "spf_results": [],
        "reasons": [],
    }
    top_val = None
    for h in headers_list:
        if isinstance(h, dict) and str(h.get("name", "")).lower() == "authentication-results":
            top_val = h.get("value")
            break
    if not isinstance(top_val, str) or not top_val.strip():
        result["reasons"].append("missing_topmost_authentication_results")
        return result

    cleaned, err = strip_rfc_comments(top_val)
    if err or cleaned is None:
        result["reasons"].append(f"malformed_authentication_results: {err}")
        return result

    segments = [seg.strip() for seg in split_unquoted(cleaned, ";") if seg.strip()]
    if not segments:
        result["reasons"].append("empty_authentication_results")
        return result

    authserv_tokens = segments[0].split()
    if not (1 <= len(authserv_tokens) <= 2):
        result["reasons"].append(f"invalid_authserv_id: {segments[0]!r}")
        return result
    if len(authserv_tokens) == 2 and not authserv_tokens[1].isdigit():
        result["reasons"].append(f"invalid_authserv_version: {segments[0]!r}")
        return result
    authserv_id = authserv_tokens[0].lower()
    result["authserv_id"] = authserv_id
    if authserv_id != "mx.google.com":
        result["reasons"].append(f"untrusted_authserv_id: {authserv_id}")
        return result

    for seg in segments[1:]:
        tokens = tokenize_props(seg)
        if not tokens:
            continue
        head = tokens[0]
        if "=" not in head:
            continue
        method_raw, outcome_raw = head.split("=", 1)
        method = method_raw.strip().lower()
        outcome = outcome_raw.strip().lower()
        props: dict[str, str] = {}
        for tok in tokens[1:]:
            if "=" in tok:
                pk, pv = tok.split("=", 1)
                props[pk.strip().lower()] = pv.strip().lower()
        entry = {"result": outcome, "props": props}
        if method == "dkim":
            result["dkim_results"].append(entry)
        elif method == "dmarc":
            result["dmarc_results"].append(entry)
        elif method == "spf":
            result["spf_results"].append(entry)

    # Evaluate DKIM alignment against exact peer_domain
    dkim_aligned_pass = False
    dkim_conflict = False
    for entry in result["dkim_results"]:
        outcome = entry["result"]
        props = entry["props"]
        hi = props.get("header.i")
        hd = props.get("header.d")
        hi_dom = hi.rsplit("@", 1)[1] if (hi and "@" in hi) else None
        hd_dom = hd if (hd and "@" not in hd) else None

        has_any_dom = (hi is not None) or (hd is not None)
        matches_peer = False
        if has_any_dom:
            if hi is not None and hd is not None:
                matches_peer = (hi_dom == peer_domain) and (hd_dom == peer_domain)
            elif hi is not None:
                matches_peer = hi_dom == peer_domain
            elif hd is not None:
                matches_peer = hd_dom == peer_domain

        applies_to_peer_or_domainless = matches_peer or (not has_any_dom)
        if outcome == "pass" and matches_peer:
            dkim_aligned_pass = True
        elif applies_to_peer_or_domainless and outcome != "pass":
            dkim_conflict = True
            result["reasons"].append(f"conflicting_dkim_result: {outcome} props={props}")

    if not dkim_aligned_pass:
        result["reasons"].append(f"missing_aligned_dkim_pass_for_{peer_domain}")

    # Evaluate DMARC alignment against exact peer_domain
    dmarc_aligned_pass = False
    dmarc_conflict = False
    for entry in result["dmarc_results"]:
        outcome = entry["result"]
        hfrom = entry["props"].get("header.from")
        if outcome != "pass":
            dmarc_conflict = True
            result["reasons"].append(f"non_pass_dmarc_result: {outcome} props={entry['props']}")
        elif hfrom == peer_domain:
            dmarc_aligned_pass = True

    if not dmarc_aligned_pass:
        result["reasons"].append(f"missing_aligned_dmarc_pass_for_{peer_domain}")

    result["transport_auth_passed"] = bool(
        dkim_aligned_pass and not dkim_conflict and dmarc_aligned_pass and not dmarc_conflict
    )
    return result


# ---------------------------------------------------------------------------
# Strict MIME text/plain extraction & base64url UTF-8 decode
# ---------------------------------------------------------------------------


def extract_unique_text_plain(
    payload: dict[str, Any],
    *,
    require_single_part: bool = False,
) -> tuple[str | None, bool, list[str]]:
    errors: list[str] = []
    if not isinstance(payload, dict):
        return None, False, ["missing or non-object payload"]

    top_mime = str(payload.get("mimeType") or "").strip().lower()
    has_parts = isinstance(payload.get("parts"), list) and len(payload.get("parts") or []) > 0
    is_single_part = (top_mime == "text/plain") and (not has_parts)

    if require_single_part and not is_single_part:
        errors.append(
            f"expected single-part text/plain payload, got mimeType={top_mime!r} has_parts={has_parts}"
        )
        return None, False, errors

    leaves: list[dict[str, Any]] = []

    def walk(part: dict[str, Any], inside_excluded: bool) -> None:
        mt = str(part.get("mimeType") or "").strip().lower()
        fn = str(part.get("filename") or "").strip()
        p_hdrs = part.get("headers") or []
        is_att_disp = False
        for h in p_hdrs:
            if isinstance(h, dict) and str(h.get("name", "")).lower() == "content-disposition":
                disp_type = str(h.get("value", "")).split(";", 1)[0].strip().lower()
                if disp_type == "attachment":
                    is_att_disp = True
        excluded = inside_excluded or bool(fn) or is_att_disp or (mt == "message/rfc822")
        children = part.get("parts")
        if isinstance(children, list) and len(children) > 0:
            for ch in children:
                if isinstance(ch, dict):
                    walk(ch, excluded)
            return
        if not excluded and mt == "text/plain":
            leaves.append(part)

    walk(payload, False)

    if len(leaves) != 1:
        return None, is_single_part, [f"expected exactly 1 non-attachment text/plain leaf, found {len(leaves)}"]

    leaf_body = leaves[0].get("body")
    if not isinstance(leaf_body, dict):
        return None, is_single_part, ["text/plain leaf missing body object"]
    if leaf_body.get("attachmentId"):
        return None, is_single_part, ["text/plain leaf has external attachmentId"]
    b64_data = leaf_body.get("data")
    if not isinstance(b64_data, str) or not b64_data:
        return None, is_single_part, ["text/plain leaf missing base64url body.data"]

    if not RE_B64URL.fullmatch(b64_data):
        return None, is_single_part, ["invalid characters in base64url body.data"]
    if len(b64_data) % 4 == 1:
        return None, is_single_part, ["invalid base64url length (mod 4 == 1)"]
    if "=" in b64_data and (len(b64_data) % 4 != 0):
        return None, is_single_part, ["misaligned base64url padding"]

    padded = b64_data if "=" in b64_data else b64_data + ("=" * (-len(b64_data) % 4))
    try:
        raw_bytes = base64.urlsafe_b64decode(padded.encode("ascii"))
    except (binascii.Error, ValueError) as exc:
        return None, is_single_part, [f"base64url decode error: {exc}"]

    try:
        text = raw_bytes.decode("utf-8", errors="strict")
    except UnicodeDecodeError as exc:
        return None, is_single_part, [f"strict UTF-8 decode error: {exc}"]

    normalized = text.replace("\r\n", "\n")
    if "\r" in normalized:
        return None, is_single_part, ["stray bare CR (\\r) found in decoded text/plain body"]
    return normalized, is_single_part, []


# ---------------------------------------------------------------------------
# Strict Review-Binding-v1 parser & Gate B shared top 9-field parser
# ---------------------------------------------------------------------------


def validate_review_binding_obj(
    binding: Any,
    *,
    expected_recipient: str | None = None,
) -> list[str]:
    errs: list[str] = []
    if not isinstance(binding, dict):
        return ["review_binding must be an object"]
    extra = sorted(set(binding.keys()) - set(REVIEW_BINDING_KEYS))
    missing = [k for k in REVIEW_BINDING_KEYS if k not in binding]
    if extra:
        errs.append(f"review_binding unexpected key(s): {extra}")
    if missing:
        errs.append(f"review_binding missing key(s): {missing}")
    if errs:
        return errs

    rid = binding["review_id"]
    if not isinstance(rid, str) or not RE_REVIEW_ID.fullmatch(rid):
        errs.append(f"review_binding invalid review_id: {rid!r}")

    phase = binding["phase"]
    if not isinstance(phase, str) or not RE_PHASE.fullmatch(phase):
        errs.append(f"review_binding invalid phase: {phase!r}")
        phase_valid = False
    else:
        phase_valid = True

    rnd = binding["round"]
    if isinstance(rnd, bool) or not isinstance(rnd, int) or rnd < 1:
        errs.append(f"review_binding invalid round: {rnd!r}")
    elif phase_valid:
        max_round = 3 if phase in {"proposal", "combined-final"} else 5
        if rnd > max_round:
            errs.append(f"review_binding round {rnd} exceeds max {max_round} for phase {phase!r}")

    tgt = binding["target"]
    if not isinstance(tgt, str) or (tgt != "non-git" and not RE_GIT_TARGET.fullmatch(tgt)):
        errs.append(f"review_binding invalid target: {tgt!r}")

    psha = binding["proposal_sha256"]
    if phase_valid:
        if phase == "proposal":
            if not isinstance(psha, str) or not RE_SHA256.fullmatch(psha):
                errs.append(f"review_binding proposal phase requires 64-hex proposal_sha256, got {psha!r}")
        else:
            if psha != "none":
                errs.append(f"review_binding phase {phase!r} requires proposal_sha256=none, got {psha!r}")

    revs = binding["required_reviewers"]
    if not isinstance(revs, list) or len(revs) == 0:
        errs.append("review_binding required_reviewers must be a non-empty list")
    else:
        if any(not isinstance(r, str) or r not in ARCHIVE_REVIEWER_ROLE_SET for r in revs):
            errs.append(f"review_binding required_reviewers contains invalid role: {revs!r}")
        elif len(set(revs)) != len(revs):
            errs.append(f"review_binding required_reviewers contains duplicate role: {revs!r}")
        elif revs != sorted(revs):
            errs.append(f"review_binding required_reviewers must be ASCII ascending: {revs!r}")
        elif expected_recipient is not None and expected_recipient not in revs:
            errs.append(
                f"review_binding required_reviewers {revs!r} does not include recipient {expected_recipient!r}"
            )
    return errs


def parse_review_binding_line(
    line: str,
    *,
    expected_recipient: str | None = None,
) -> tuple[dict[str, Any] | None, list[str]]:
    """Parse exact Review-Binding-v1 line. Returns (binding_dict_or_None, errors)."""
    if not line:
        return None, []
    stripped = line.strip()
    if not (
        line.startswith(REVIEW_BINDING_PREFIX)
        or stripped.startswith("Review-Binding-")
        or stripped.startswith("Review-Binding ")
    ):
        return None, []

    errs: list[str] = []
    if line != stripped or "\t" in line or "  " in line:
        errs.append("Review-Binding-v1 line contains leading/trailing, tab, or extra whitespace")
        return None, errs
    tokens = line.split(" ")
    if tokens[0] != REVIEW_BINDING_PREFIX:
        errs.append(f"Review-Binding-v1 invalid prefix: {tokens[0]!r}")
        return None, errs
    if len(tokens) != 1 + len(REVIEW_BINDING_KEYS):
        errs.append(
            f"Review-Binding-v1 expected exactly {len(REVIEW_BINDING_KEYS)} key=value fields, got {len(tokens) - 1}"
        )
        return None, errs

    raw_map: dict[str, str] = {}
    seen_keys: list[str] = []
    for idx, tok in enumerate(tokens[1:]):
        if "=" not in tok:
            errs.append(f"Review-Binding-v1 malformed token {tok!r}")
            continue
        k, v = tok.split("=", 1)
        if k in raw_map:
            errs.append(f"Review-Binding-v1 duplicate key {k!r}")
            continue
        expected_k = REVIEW_BINDING_KEYS[idx]
        if k != expected_k:
            errs.append(f"Review-Binding-v1 key order mismatch at position {idx + 1}: got {k!r}, expected {expected_k!r}")
        if not v:
            errs.append(f"Review-Binding-v1 empty value for key {k!r}")
        raw_map[k] = v
        seen_keys.append(k)

    if errs:
        return None, errs

    round_raw = raw_map["round"]
    if not re.fullmatch(r"[1-9]", round_raw):
        return None, [f"Review-Binding-v1 round must be a single positive digit: {round_raw!r}"]
    round_int = int(round_raw)

    revs_raw = raw_map["required_reviewers"]
    if any(ch.isspace() for ch in revs_raw):
        return None, [f"Review-Binding-v1 required_reviewers must not contain whitespace: {revs_raw!r}"]
    revs_list = revs_raw.split(",")
    if any(not r for r in revs_list):
        return None, [f"Review-Binding-v1 required_reviewers contains empty item: {revs_raw!r}"]

    binding: dict[str, Any] = {
        "review_id": raw_map["review_id"],
        "phase": raw_map["phase"],
        "round": round_int,
        "target": raw_map["target"],
        "proposal_sha256": raw_map["proposal_sha256"],
        "required_reviewers": revs_list,
    }
    val_errs = validate_review_binding_obj(binding, expected_recipient=expected_recipient)
    if val_errs:
        return None, val_errs
    return binding, []


def _validate_single_header_value(
    line_num: int,
    k: str,
    v: str,
    errors: list[str],
    warnings: list[str],
) -> None:
    """Validate single-value syntax on a parsed header line immediately (before 9-line count gate)."""
    if RE_EMBEDDED_CTRL_FIELD.search(v):
        errors.append(
            f"line {line_num} ({k}): embedded second control header detected (merged header line): {v!r}"
        )
        return
    if any(ch.isspace() for ch in v):
        errors.append(f"line {line_num} ({k}): whitespace forbidden in single-value header {k!r}: {v!r}")
        return
    if k == "protocol" and v != PROTOCOL_VERSION:
        errors.append(f"line {line_num} (protocol): invalid protocol: {v!r}")
    elif k == "kind" and v not in {"request", "receipt"}:
        errors.append(f"line {line_num} (kind): invalid kind: {v!r}")
    elif k == "task_slug" and not RE_SLUG.fullmatch(v):
        errors.append(f"line {line_num} (task_slug): invalid task_slug (must match ^[a-z0-9_]{{1,48}}$, no hyphens): {v!r}")
    elif k == "request_id" and not RE_REQ_ID.fullmatch(v):
        errors.append(f"line {line_num} (request_id): invalid request_id: {v!r}")
    elif k == "in_reply_to" and v != "none" and not RE_REQ_ID.fullmatch(v):
        errors.append(f"line {line_num} (in_reply_to): invalid in_reply_to: {v!r}")
    elif k == "from":
        if not RE_AGENT_ID.fullmatch(v):
            errors.append(f"line {line_num} (from): invalid from agent_id: {v!r}")
        elif v not in KNOWN_AGENTS:
            warnings.append(f"non-standard from agent_id: {v!r}")
    elif k == "to":
        if not RE_AGENT_ID.fullmatch(v):
            errors.append(f"line {line_num} (to): invalid to agent_id: {v!r}")
        elif v not in KNOWN_AGENTS:
            warnings.append(f"non-standard to agent_id: {v!r}")
    elif k == "mode" and v not in {"new", "followup"}:
        errors.append(f"line {line_num} (mode): invalid mode: {v!r}")
    elif k == "reply_policy" and v not in {"no-reply", "reply-once"}:
        errors.append(f"line {line_num} (reply_policy): invalid reply_policy: {v!r}")


def parse_envelope_and_subject(
    text: str,
    subject: str,
    *,
    require_nonce_on_request: bool = False,
    require_verdict_on_receipt: bool = False,
) -> dict[str, Any]:
    errors: list[str] = []
    warnings: list[str] = []
    headers: dict[str, str] = {}

    if "\r" in text:
        errors.append("raw CR (\\r) character forbidden in normalized envelope")

    lines = text.split("\n")
    inspect_count = min(len(lines), 9)
    for idx in range(inspect_count):
        line = lines[idx]
        m = RE_HEADER_LINE.match(line)
        if not m:
            errors.append(f"invalid header syntax on line {idx + 1}: {line!r}")
            continue
        k, v = m.group(1), m.group(2)
        if v != v.strip():
            errors.append(f"leading/trailing whitespace on line {idx + 1} header {k!r}")
            continue
        if k in headers:
            errors.append(f"duplicate header {k!r} on line {idx + 1}")
            continue
        if k not in REQUIRED_HEADER_SET:
            errors.append(f"unexpected header {k!r} on line {idx + 1}")
            headers[k] = v
            continue
        headers[k] = v
        _validate_single_header_value(idx + 1, k, v, errors, warnings)

    if len(lines) < 9:
        errors.append(f"expected at least 9 contiguous header lines, found {len(lines)}")
        return {
            "ok": False,
            "headers": headers,
            "review_verdict": None,
            "review_binding": None,
            "prose": "",
            "errors": errors,
            "warnings": warnings,
        }

    missing = [k for k in REQUIRED_HEADER_KEYS if k not in headers]
    extra = [k for k in headers if k not in REQUIRED_HEADER_SET]
    if missing:
        errors.append(f"missing required top-9 header(s): {missing}")
    if extra:
        errors.append(f"unexpected header(s) in top 9 lines: {extra}")

    if len(lines) > 9 and lines[9] != "":
        errors.append("line 10 must be a blank separator line after top 9 headers")

    prose_lines = lines[10:] if len(lines) > 10 else []
    prose = "\n".join(prose_lines)
    review_verdict: str | None = None
    review_binding: dict[str, Any] | None = None
    if len(lines) >= 11:
        vm = RE_VERDICT_LINE.match(lines[10])
        if vm:
            review_verdict = vm.group(1)

    if not missing and not extra and len(headers) == 9:
        kind = headers["kind"]
        slug = headers["task_slug"]
        req_id = headers["request_id"]
        irt = headers["in_reply_to"]
        src = headers["from"]
        dst = headers["to"]
        rp = headers["reply_policy"]

        if "codex" in (src, dst):
            if not ((kind == "request" and src == "codex" and dst in {"dot", "grok"})
                    or (kind == "receipt" and dst == "codex" and src in {"dot", "grok"})):
                errors.append("codex may only initiate requests to dot/grok and receive their receipts")

        if kind == "request":
            if irt != "none":
                errors.append(f"kind=request requires in_reply_to=none, got {irt!r}")
            if require_nonce_on_request and RE_REQ_ID.fullmatch(req_id) and not RE_NONCE_SUFFIX.search(req_id):
                errors.append(f"kind=request request_id must end with 6-char lowercase hex nonce _xxxxxx: {req_id!r}")
            if len(prose_lines) >= 1:
                rb, rb_errs = parse_review_binding_line(prose_lines[0], expected_recipient=dst)
                errors.extend(rb_errs)
                review_binding = rb
                for later_idx, later_line in enumerate(prose_lines[1:], start=12):
                    if later_line.strip().startswith("Review-Binding-"):
                        errors.append(f"duplicate Review-Binding prefix forbidden on line {later_idx}")
        elif kind == "receipt":
            if irt == "none" or not RE_REQ_ID.fullmatch(irt):
                errors.append(f"kind=receipt requires valid original request_id in in_reply_to, got {irt!r}")
            if rp != "no-reply":
                errors.append(f"kind=receipt requires reply_policy=no-reply, got {rp!r}")

        if src == dst and RE_AGENT_ID.fullmatch(src):
            errors.append(f"from and to cannot be identical: {src!r}")

        if src == "grok" or dst == "grok":
            if len(req_id) > 20:
                errors.append(f"grok peer requires request_id <= 20 chars (got {len(req_id)}): {req_id!r}")
            if irt != "none" and len(irt) > 20:
                errors.append(f"grok peer requires in_reply_to <= 20 chars (got {len(irt)}): {irt!r}")

        # Subject symmetry check (only if slug has no internal spaces/newlines)
        if RE_SLUG.fullmatch(slug):
            expected_prefix = f"[DISPATCH][{slug}] "
            if not subject.startswith(expected_prefix):
                errors.append(f"subject must start strictly with {expected_prefix!r}, got {subject!r}")
            else:
                tail = subject[len(expected_prefix) :].strip()
                if kind == "request":
                    if not tail:
                        errors.append("subject missing short title after [DISPATCH][<task_slug>]")
                    if subject.rstrip().endswith("[receipt]"):
                        errors.append("kind=request subject must NOT end with [receipt]")
                elif kind == "receipt":
                    if not subject.endswith("[receipt]"):
                        errors.append("kind=receipt subject MUST end with [receipt]")
                    else:
                        title_part = subject[len(expected_prefix) : -len("[receipt]")].strip()
                        if not title_part:
                            errors.append("kind=receipt subject missing short title before [receipt]")

        if kind == "receipt" and require_verdict_on_receipt and review_verdict is None:
            errors.append("missing standalone line-1 review_verdict (approved | changes_requested)")

    return {
        "ok": len(errors) == 0,
        "headers": headers,
        "review_verdict": review_verdict,
        "review_binding": review_binding,
        "prose": prose,
        "errors": errors,
        "warnings": warnings,
    }


def validate_bound_sent_evidence(
    rec: Any,
    *,
    owner_email: str | None = None,
    peer_email: str | None = None,
    local_agent_id: str | None = None,
    peer_agent_id: str | None = None,
    task_slug: str | None = None,
) -> list[str]:
    """Validate complete Gate C bound original sent-mail evidence (never bare boolean)."""
    errs: list[str] = []
    if not isinstance(rec, dict):
        return ["sent evidence record must be a JSON object"]
    if rec.get("sent_label_verified") is not True:
        errs.append("sent evidence missing sent_label_verified=true")
    msg_id = rec.get("message_id")
    if not isinstance(msg_id, str) or not msg_id.strip():
        errs.append("sent evidence missing immutable message_id")
    sha = rec.get("content_sha256")
    if not isinstance(sha, str) or not RE_SHA256.fullmatch(sha):
        errs.append("sent evidence missing valid 64-hex content_sha256")
    fe = rec.get("from_email")
    te = rec.get("to_email")
    if not isinstance(fe, str) or "@" not in fe:
        errs.append("sent evidence missing valid from_email")
    elif owner_email and fe.lower() != owner_email.lower():
        errs.append(f"sent evidence from_email mismatch: {fe!r} != {owner_email!r}")
    if not isinstance(te, str) or "@" not in te:
        errs.append("sent evidence missing valid to_email")
    elif peer_email and te.lower() != peer_email.lower():
        errs.append(f"sent evidence to_email mismatch: {te!r} != {peer_email!r}")

    subj = rec.get("subject")
    hdrs = rec.get("headers")
    if not isinstance(subj, str) or not isinstance(hdrs, dict):
        errs.append("sent evidence missing subject or headers")
        return errs

    for k in REQUIRED_HEADER_KEYS:
        if k not in hdrs or not isinstance(hdrs[k], str) or not hdrs[k]:
            errs.append(f"sent evidence missing header {k!r}")
    if errs:
        return errs

    if hdrs["protocol"] != PROTOCOL_VERSION or hdrs["kind"] != "request":
        errs.append("sent evidence must be protocol=agent-dispatch/v1 kind=request")
    if hdrs["in_reply_to"] != "none":
        errs.append("sent evidence kind=request must have in_reply_to=none")
    if hdrs["mode"] not in {"new", "followup"}:
        errs.append(f"sent evidence invalid mode: {hdrs['mode']!r}")
    if hdrs["reply_policy"] not in {"no-reply", "reply-once"}:
        errs.append(f"sent evidence invalid reply_policy: {hdrs['reply_policy']!r}")
    if not RE_SLUG.fullmatch(hdrs["task_slug"]) or not RE_REQ_ID.fullmatch(hdrs["request_id"]):
        errs.append("sent evidence invalid task_slug or request_id")
    if not subj.startswith(f"[DISPATCH][{hdrs['task_slug']}] ") or subj.rstrip().endswith("[receipt]"):
        errs.append(f"sent evidence subject invalid for kind=request: {subj!r}")
    if local_agent_id and hdrs["from"] != local_agent_id:
        errs.append(f"sent evidence from mismatch: {hdrs['from']!r} != {local_agent_id!r}")
    if peer_agent_id and hdrs["to"] != peer_agent_id:
        errs.append(f"sent evidence to mismatch: {hdrs['to']!r} != {peer_agent_id!r}")
    if task_slug and hdrs["task_slug"] != task_slug:
        errs.append(f"sent evidence task_slug mismatch: {hdrs['task_slug']!r} != {task_slug!r}")
    return errs


# ---------------------------------------------------------------------------
# Subcommand 1: lint-envelope
# ---------------------------------------------------------------------------


def cmd_lint_envelope(args: argparse.Namespace) -> None:
    try:
        raw_bytes = Path(args.body_file).read_bytes()
    except Exception as exc:
        emit({"ok": False, "errors": [f"cannot read body file: {exc}"]}, 1)

    try:
        text = raw_bytes.decode("utf-8", errors="strict")
    except UnicodeDecodeError as exc:
        emit({"ok": False, "errors": [f"body file is not strict UTF-8: {exc}"]}, 2)

    parsed = parse_envelope_and_subject(
        text,
        args.subject,
        require_nonce_on_request=True,
        require_verdict_on_receipt=args.require_verdict,
    )
    errors = list(parsed["errors"])
    warnings = list(parsed["warnings"])
    headers = parsed["headers"]
    prose = parsed["prose"]
    review_binding = parsed["review_binding"]

    if args.target_peer and headers.get("to") and headers["to"] != args.target_peer:
        errors.append(f"header to={headers['to']!r} does not match --target-peer={args.target_peer!r}")
    if getattr(args, "require_review_binding", False):
        if headers.get("kind") != "request":
            errors.append("--require-review-binding applies only to kind=request")
        elif review_binding is None:
            errors.append("missing required Review-Binding-v1 line on first prose line")

    if RE_DUP_CTRL_HDR.search(prose):
        errors.append("body prose contains embedded control header line(s)")
    if RE_FENCED_CODE.search(prose):
        errors.append("decorative Markdown fenced code block (```) forbidden in plain-text email")
    if RE_ATX_HEADING.search(prose):
        errors.append("decorative Markdown ATX heading (#) forbidden in plain-text email")
    if RE_BOLD_MD.search(prose):
        errors.append("decorative Markdown bold (**...**) forbidden in plain-text email")
    m_abs = RE_ABS_HOME.search(text)
    if m_abs:
        errors.append(f"host absolute home path leaked (use ~/ canonical path): {m_abs.group(0)!r}")

    ok = len(errors) == 0
    emit(
        {
            "ok": ok,
            "headers": headers,
            "review_verdict": parsed["review_verdict"],
            "review_binding": review_binding,
            "body_sha256": sha256_text(text),
            "byte_length": len(raw_bytes),
            "errors": errors,
            "warnings": warnings,
        },
        0 if ok else 2,
    )


# ---------------------------------------------------------------------------
# Subcommand 2: verify-sent
# ---------------------------------------------------------------------------


def verify_sent_message_obj(
    msg: dict[str, Any],
    *,
    expected_from_email: str | None = None,
    expected_to_email: str | None = None,
    expected_subject: str | None = None,
    expected_task_slug: str | None = None,
    expected_request_id: str | None = None,
    expected_from: str | None = None,
    expected_to: str | None = None,
    expected_mode: str | None = None,
    expected_reply_policy: str | None = None,
    expected_body_sha256: str | None = None,
    require_single_part: bool = True,
    allow_multi_to: bool = False,
) -> dict[str, Any]:
    errors: list[str] = []
    if not isinstance(msg, dict):
        return {"ok": False, "errors": ["gmail message JSON must be an object"]}

    msg_id = msg.get("id")
    thread_id = msg.get("threadId")
    internal_date_ms = parse_internal_date_ms(msg)
    labels = msg.get("labelIds") or []
    if not isinstance(msg_id, str) or not msg_id.strip():
        errors.append("missing immutable message id")
    sent_label = isinstance(labels, list) and ("SENT" in labels)
    if not sent_label:
        errors.append(f"SENT label missing in labelIds: {labels!r}")

    payload = msg.get("payload") or {}
    headers_list = payload.get("headers") or []

    from_addrs, from_errs = parse_address_header(headers_list, "From", allow_multiple_addresses=False)
    errors.extend(from_errs)
    to_addrs, to_errs = parse_address_header(
        headers_list, "To", allow_multiple_addresses=allow_multi_to
    )
    errors.extend(to_errs)

    from_email = from_addrs[0] if from_addrs else None
    to_email = to_addrs[0] if to_addrs else None
    has_copies = any(
        isinstance(h, dict) and str(h.get("name", "")).lower() in {"cc", "bcc"}
        and str(h.get("value", "")).strip() for h in headers_list
    )
    single_recipient_verified = len(to_addrs) == 1 and not to_errs and not has_copies
    if has_copies and not allow_multi_to:
        errors.append("single recipient required, found Cc/Bcc")
    if expected_from_email and from_email and from_email != expected_from_email.lower():
        errors.append(f"From mismatch: {from_email!r} != {expected_from_email.lower()!r}")
    if expected_to_email:
        if expected_to_email.lower() not in to_addrs:
            errors.append(f"To does not contain expected recipient {expected_to_email.lower()!r}: {to_addrs!r}")
        else:
            to_email = expected_to_email.lower()

    subj_vals = [
        h.get("value", "")
        for h in headers_list
        if isinstance(h, dict) and str(h.get("name", "")).lower() == "subject"
    ]
    if len(subj_vals) != 1 or not isinstance(subj_vals[0], str):
        errors.append(f"expected exactly 1 Subject header, found {len(subj_vals)}")
        subject = ""
    else:
        subject = subj_vals[0]
        if expected_subject is not None and subject != expected_subject:
            errors.append(f"Subject mismatch: {subject!r} != {expected_subject!r}")

    body_text, is_single_part, mime_errs = extract_unique_text_plain(
        payload, require_single_part=require_single_part
    )
    errors.extend(mime_errs)

    parsed_headers: dict[str, str] = {}
    content_sha256: str | None = None
    review_binding: dict[str, Any] | None = None
    if body_text is not None:
        content_sha256 = sha256_text(body_text)
        env = parse_envelope_and_subject(body_text, subject)
        errors.extend(env["errors"])
        parsed_headers = env["headers"]
        review_binding = env["review_binding"]
        if parsed_headers.get("kind") != "request":
            errors.append(f"verify-sent expects kind=request, got {parsed_headers.get('kind')!r}")
        for field, expected_val in (
            ("task_slug", expected_task_slug),
            ("request_id", expected_request_id),
            ("from", expected_from),
            ("to", expected_to),
            ("mode", expected_mode),
            ("reply_policy", expected_reply_policy),
        ):
            if expected_val is not None and parsed_headers.get(field) != expected_val:
                errors.append(f"header {field} mismatch: {parsed_headers.get(field)!r} != {expected_val!r}")
        if expected_body_sha256 is not None and content_sha256 != expected_body_sha256.lower():
            errors.append(f"body SHA-256 mismatch: {content_sha256} != {expected_body_sha256.lower()}")

    ok = len(errors) == 0
    return {
        "ok": ok,
        "message_id": msg_id,
        "thread_id": thread_id,
        "internal_date_ms": internal_date_ms,
        "sent_label_verified": sent_label,
        "single_recipient_verified": single_recipient_verified,
        "from_email": from_email,
        "to_email": to_email,
        "subject": subject,
        "headers": parsed_headers,
        "review_binding": review_binding,
        "content_sha256": content_sha256,
        "single_part_text_plain": is_single_part,
        "errors": errors,
    }


def cmd_verify_sent(args: argparse.Namespace) -> None:
    msg = load_json_file(args.gmail_json)
    res = verify_sent_message_obj(
        msg,
        expected_from_email=args.expected_from_email,
        expected_to_email=args.expected_to_email,
        expected_subject=args.expected_subject,
        expected_task_slug=args.expected_task_slug,
        expected_request_id=args.expected_request_id,
        expected_from=args.expected_from,
        expected_to=args.expected_to,
        expected_mode=args.expected_mode,
        expected_reply_policy=args.expected_reply_policy,
        expected_body_sha256=args.expected_body_sha256,
        require_single_part=not args.allow_multipart,
        allow_multi_to=args.allow_multi_to,
    )
    emit(res, 0 if res["ok"] else 2)


# ---------------------------------------------------------------------------
# Subcommand 3: verify-receipt (1-to-1 search census + auth/admission split)
# ---------------------------------------------------------------------------


def check_conditional_poller_auth(ledger: dict[str, Any], target_request_id: str) -> tuple[bool, str]:
    auth = ledger.get("conditional_approved_poller_stop_auth")
    if not isinstance(auth, dict) or auth.get("authorized") is not True:
        return False, "missing_conditional_approved_poller_stop_auth"
    poller = ledger.get("poller") or {}
    checks = [
        ("owner_conversation_id", auth.get("owner_conversation_id"), ledger.get("owner_conversation_id")),
        ("task_slug", auth.get("task_slug"), ledger.get("task_slug")),
        ("generation", auth.get("generation"), ledger.get("generation")),
        ("round", auth.get("round"), ledger.get("current_round")),
        ("expected_request_id", auth.get("expected_request_id"), target_request_id),
    ]
    for name, a_val, l_val in checks:
        if a_val is None or l_val is None or a_val != l_val:
            return False, f"conditional_auth_mismatch_{name}"
    active_poller_id = poller.get("poller_task_id")
    if poller.get("listener_cleanup_state") != "active":
        return False, f"poller_not_active:{poller.get('listener_cleanup_state')}"
    if not auth.get("poller_task_id") or not active_poller_id:
        return False, "conditional_auth_missing_poller_task_id"
    if auth.get("poller_task_id") != active_poller_id:
        return False, "conditional_auth_poller_task_id_mismatch"
    return True, "ok"


def is_complete_gmail_get(mobj: Any) -> bool:
    """Verify structural completeness of a gmail readonly get --json response (reject search/metadata stubs)."""
    if not isinstance(mobj, dict):
        return False
    if not isinstance(mobj.get("labelIds"), list):
        return False
    payload = mobj.get("payload")
    if not isinstance(payload, dict):
        return False
    hdrs = payload.get("headers")
    if not isinstance(hdrs, list) or len(hdrs) == 0:
        return False
    has_body = isinstance(payload.get("body"), dict)
    has_parts = isinstance(payload.get("parts"), list) and len(payload.get("parts")) > 0
    if not (has_body or has_parts):
        return False

    # Detect metadata-only / body-omitted GET responses where a non-excluded text/plain leaf lacks inline data
    def has_omitted_plain_body(part: dict[str, Any], inside_excluded: bool) -> bool:
        mt = str(part.get("mimeType") or "").strip().lower()
        fn = str(part.get("filename") or "").strip()
        p_hdrs = part.get("headers") or []
        is_att_disp = any(
            isinstance(h, dict)
            and str(h.get("name", "")).lower() == "content-disposition"
            and str(h.get("value", "")).split(";", 1)[0].strip().lower() == "attachment"
            for h in p_hdrs
        )
        excluded = inside_excluded or bool(fn) or is_att_disp or (mt == "message/rfc822")
        children = part.get("parts")
        if isinstance(children, list) and len(children) > 0:
            return any(isinstance(ch, dict) and has_omitted_plain_body(ch, excluded) for ch in children)
        if not excluded and mt == "text/plain":
            body = part.get("body")
            if not isinstance(body, dict):
                return True
            if not body.get("attachmentId") and not isinstance(body.get("data"), str):
                return True
        return False

    return not has_omitted_plain_body(payload, False)


def validate_bound_verify_receipt(
    vr: Any,
    ledger: dict[str, Any],
    *,
    require_clean: bool = True,
    require_no_conflict: bool = True,
    require_early_stop: bool = False,
    expected_closure_kind: str | None = None,
    require_poller_binding: bool = False,
) -> list[str]:
    """Single shared proof validator tying verify-receipt output to the exact target ledger state."""
    errs: list[str] = []
    if not isinstance(vr, dict):
        return ["verify-receipt JSON must be an object"]

    cur_req = ledger.get("current_request_id")
    if not cur_req:
        return ["ledger has no active current_request_id"]

    binding = vr.get("ledger_binding")
    if not isinstance(binding, dict):
        return ["verify-receipt output missing ledger_binding (must run with --ledger)"]

    poller = ledger.get("poller") or {}
    bound_checks = [
        ("task_slug", binding.get("task_slug"), ledger.get("task_slug")),
        ("owner_conversation_id", binding.get("owner_conversation_id"), ledger.get("owner_conversation_id")),
        ("peer_email", (binding.get("peer_email") or "").lower(), (ledger.get("peer_email") or "").lower()),
        ("round", binding.get("round"), ledger.get("current_round")),
        ("expected_request_id", binding.get("expected_request_id"), cur_req),
        ("target_request_id", vr.get("target_request_id"), cur_req),
    ]
    for name, actual, expected in bound_checks:
        if actual is None or expected is None or actual != expected:
            errs.append(f"verify-receipt binding mismatch on {name}: {actual!r} != {expected!r}")

    if require_poller_binding:
        b_gen = binding.get("generation")
        l_gen = ledger.get("generation")
        if (
            isinstance(b_gen, bool)
            or not isinstance(b_gen, int)
            or b_gen < 0
            or isinstance(l_gen, bool)
            or not isinstance(l_gen, int)
            or l_gen < 0
            or b_gen != l_gen
        ):
            errs.append(f"verify-receipt binding mismatch on generation: {b_gen!r} != {l_gen!r}")
        b_phase = binding.get("poller_phase")
        l_phase = poller.get("poller_phase")
        if not isinstance(b_phase, str) or b_phase not in {"none", "initial_delay", "recurring_cron"} or b_phase != l_phase:
            errs.append(f"verify-receipt binding mismatch on poller_phase: {b_phase!r} != {l_phase!r}")
        b_pid = binding.get("poller_task_id")
        l_pid = poller.get("poller_task_id")
        if l_phase == "none":
            if b_pid is not None or l_pid is not None:
                errs.append(f"verify-receipt pre-mount poller_task_id must be null: {b_pid!r} vs {l_pid!r}")
        else:
            if not isinstance(b_pid, str) or not b_pid or b_pid != l_pid:
                errs.append(f"verify-receipt binding mismatch on poller_task_id: {b_pid!r} != {l_pid!r}")

    if require_clean:
        if vr.get("census_status") != "clean" or vr.get("census_reasons"):
            errs.append(
                f"verify-receipt census not clean: status={vr.get('census_status')!r} reasons={vr.get('census_reasons')!r}"
            )

    rrec = (ledger.get("receipts") or {}).get(cur_req)
    sole = vr.get("sole_receipt")

    if require_no_conflict:
        if ledger.get("has_conflict") or (isinstance(rrec, dict) and rrec.get("status") == "conflict"):
            errs.append("ledger hard conflict fence active (cannot replay pre-conflict proof)")
        if vr.get("dedup_status") == "conflict":
            errs.append("verify-receipt reported competing-receipt conflict")
        if vr.get("ok") is not True:
            errs.append(f"verify-receipt ok != true: errors={vr.get('errors')!r}")

    if require_early_stop:
        if vr.get("early_poller_stop_eligible") is not True:
            errs.append(f"verify-receipt early_poller_stop_eligible != true: {vr.get('early_stop_reasons')!r}")
        if ledger.get("task_kind") != "review":
            errs.append(f"early stop requires task_kind=review, got {ledger.get('task_kind')!r}")
        if not isinstance(rrec, dict) or not rrec.get("accepted_message_id") or not rrec.get("accepted_digest"):
            errs.append("early stop requires accepted receipt persisted in ledger BEFORE kill")
        else:
            if rrec.get("review_verdict") != "approved":
                errs.append(f"persisted receipt verdict is not approved: {rrec.get('review_verdict')!r}")
            if rrec.get("transport_auth_passed") is not True:
                errs.append("persisted receipt failed mx.google.com transport auth; early stop forbidden")
            if not isinstance(sole, dict) or sole.get("message_id") != rrec["accepted_message_id"] or sole.get("content_sha256") != rrec["accepted_digest"]:
                errs.append("verify-receipt sole_receipt does not match persisted accepted receipt ID/digest")
            elif sole.get("transport_auth_passed") is not True or sole.get("review_verdict") != "approved":
                errs.append("verify-receipt sole_receipt failed approved/transport_auth_passed checks")
        auth_ok, auth_reason = check_conditional_poller_auth(ledger, cur_req)
        if not auth_ok:
            errs.append(f"early stop unauthorized: {auth_reason}")

    if expected_closure_kind is not None:
        if vr.get("closure_census_clean") is not True:
            errs.append(
                f"verify-receipt closure_census_clean != true: {vr.get('closure_census_reasons')!r}"
            )
        if vr.get("closure_census_kind") != expected_closure_kind:
            errs.append(
                f"verify-receipt closure_census_kind={vr.get('closure_census_kind')!r} != expected {expected_closure_kind!r}"
            )
        if vr.get("dedup_status") != "duplicate_accepted":
            errs.append(f"closure census requires dedup_status=duplicate_accepted, got {vr.get('dedup_status')!r}")
        if not isinstance(rrec, dict) or not rrec.get("accepted_message_id") or not rrec.get("accepted_digest"):
            errs.append("ledger missing persisted accepted receipt for closure census")
        elif not isinstance(sole, dict) or sole.get("message_id") != rrec["accepted_message_id"] or sole.get("content_sha256") != rrec["accepted_digest"]:
            errs.append("closure census sole_receipt does not match ledger accepted ID/digest")

    return errs


def cmd_verify_receipt(args: argparse.Namespace) -> None:
    if args.out_accepted_body and args.out_body_dir:
        emit({"ok": False, "errors": ["--out-accepted-body and --out-body-dir are mutually exclusive"]}, 2)

    peer_email = args.peer_email.strip().lower()
    if "@" not in peer_email:
        emit({"ok": False, "errors": [f"invalid --peer-email: {args.peer_email!r}"]}, 1)
    peer_domain = peer_email.rsplit("@", 1)[1]
    local_agent_id = args.local_agent_id

    if args.ledger:
        with ledger_lock(args.ledger, exclusive=False) as ledger_real:
            raw_ledger = load_safe_json_file(ledger_real)
            if not isinstance(raw_ledger, dict) or raw_ledger.get("schema_version") != LEDGER_SCHEMA_VERSION:
                emit({"ok": False, "errors": ["invalid ledger file or schema_version"]}, 2)
            _run_verify_receipt(args, peer_email, peer_domain, local_agent_id, raw_ledger)
    else:
        _run_verify_receipt(args, peer_email, peer_domain, local_agent_id, None)


def prior_candidate(entry: dict[str, Any]) -> tuple[str, str] | None:
    if entry.get("accepted_message_id") and entry.get("accepted_digest"):
        return entry["accepted_message_id"], entry["accepted_digest"]
    deferred = entry.get("deferred_candidate")
    if isinstance(deferred, dict):
        return deferred["message_id"], deferred["content_sha256"]
    return None


def historical_conflicts(ledger: dict[str, Any], messages: list[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
    """Compare only within each historical request, never promote late mail to acceptance."""
    groups: dict[str, list[dict[str, Any]]] = {}
    for item in messages:
        if item.get("classification") == "historical_other_round":
            rid = item["headers"]["in_reply_to"]
            groups.setdefault(rid, []).append(item)
    conflicts = {}
    for rid, items in groups.items():
        prior = (ledger.get("receipts") or {}).get(rid) or {}
        pairs = {(m["message_id"], m["content_sha256"]) for m in items}
        if previous := prior_candidate(prior):
            pairs.add(previous)
        if len(pairs) > 1:
            conflicts[rid] = items
    return conflicts


def _run_verify_receipt(
    args: argparse.Namespace,
    peer_email: str,
    peer_domain: str,
    local_agent_id: str,
    ledger: dict[str, Any] | None,
) -> None:
    # Resolve trusted target original sent-mail evidence (NEVER inferred from inbound mail)
    orig_evidence_map: dict[str, dict[str, Any]] = {}
    evidence_errors: list[str] = []
    target_request_id: str | None = None

    if args.original_sent_json:
        orig_msg = load_json_file(args.original_sent_json)
        orig_check = verify_sent_message_obj(
            orig_msg,
            expected_from_email=(ledger.get("owner_email") if ledger else None),
            expected_to_email=peer_email,
            expected_task_slug=(ledger.get("task_slug") if ledger else None),
            expected_from=local_agent_id,
            expected_to=(ledger.get("peer_agent_id") if ledger else None),
            expected_reply_policy="reply-once",
            require_single_part=False,
        )
        if not orig_check["ok"]:
            evidence_errors.extend([f"original_sent_json invalid: {e}" for e in orig_check["errors"]])
        else:
            req_id = orig_check["headers"]["request_id"]
            if ledger is None:
                orig_evidence_map[req_id] = orig_check
            else:
                # Supplemental SENT evidence must never override the ledger's request.
                sent = ledger.get("sent_requests")
                prior = sent.get(req_id) if isinstance(sent, dict) else None
                if not isinstance(prior, dict) or any(
                    prior.get(k) != orig_check[k] for k in ("message_id", "content_sha256", "headers", "subject")
                ):
                    evidence_errors.append("original_sent_json does not match ledger sent evidence")
            target_request_id = req_id

    if ledger is not None:
        if ledger.get("peer_email", "").lower() != peer_email:
            evidence_errors.append(
                f"ledger peer_email mismatch: {ledger.get('peer_email')!r} != {peer_email!r}"
            )
        if ledger.get("local_agent_id") != local_agent_id:
            evidence_errors.append(
                f"ledger local_agent_id mismatch: {ledger.get('local_agent_id')!r} != {local_agent_id!r}"
            )
        sent_reqs = ledger.get("sent_requests") or {}
        if not isinstance(sent_reqs, dict):
            evidence_errors.append("ledger sent_requests corrupted")
        else:
            for req_id, rec in sent_reqs.items():
                if not isinstance(rec, dict):
                    continue
                rec_errs = validate_bound_sent_evidence(
                    rec,
                    owner_email=ledger.get("owner_email"),
                    peer_email=peer_email,
                    local_agent_id=local_agent_id,
                    peer_agent_id=ledger.get("peer_agent_id"),
                    task_slug=ledger.get("task_slug"),
                )
                if not rec_errs:
                    orig_evidence_map.setdefault(req_id, rec)
                elif req_id == ledger.get("current_request_id") or req_id == args.expected_request_id:
                    evidence_errors.extend([f"ledger sent evidence invalid for {req_id}: {e}" for e in rec_errs])

        ledger_current_req = ledger.get("current_request_id")
        if ledger_current_req:
            if args.expected_request_id and args.expected_request_id != ledger_current_req:
                evidence_errors.append(
                    f"--expected-request-id {args.expected_request_id!r} != ledger current_request_id {ledger_current_req!r}"
                )
            target_request_id = ledger_current_req
        elif args.expected_request_id:
            evidence_errors.append("ledger has no active current_request_id")
    elif args.expected_request_id:
        if target_request_id and target_request_id != args.expected_request_id:
            evidence_errors.append(
                f"--expected-request-id {args.expected_request_id!r} != original_sent_json request_id {target_request_id!r}"
            )
        elif not target_request_id:
            evidence_errors.append("--expected-request-id provided without --ledger or --original-sent-json")

    if target_request_id and target_request_id not in orig_evidence_map:
        evidence_errors.append(f"missing complete bound sent evidence for target request_id {target_request_id!r}")

    # Load all --gmail-json files and reject duplicate contradictory IDs
    loaded_msgs: dict[str, dict[str, Any]] = {}
    loaded_raw_canonical: dict[str, str] = {}
    census_reasons: list[str] = []
    errors: list[str] = list(evidence_errors)

    for gpath in args.gmail_json or []:
        mobj = load_json_file(gpath)
        if not isinstance(mobj, dict) or not isinstance(mobj.get("id"), str) or not mobj["id"].strip():
            census_reasons.append(f"invalid_gmail_json_object:{gpath}")
            errors.append(f"invalid gmail JSON missing id: {gpath}")
            continue
        mid = mobj["id"].strip()
        canon = json.dumps(mobj, sort_keys=True, separators=(",", ":"))
        if mid in loaded_msgs:
            if loaded_raw_canonical[mid] != canon:
                census_reasons.append(f"contradictory_duplicate_gmail_json:{mid}")
                errors.append(f"contradictory duplicate --gmail-json for message_id {mid}")
            continue
        loaded_msgs[mid] = mobj
        loaded_raw_canonical[mid] = canon
        if not is_complete_gmail_get(mobj):
            census_reasons.append(f"incomplete_gmail_get_payload:{mid}")
            errors.append(f"incomplete Gmail GET payload (missing labelIds/payload/headers) for {mid}")

    # 1-to-1 Search Census Reconciliation (B2)
    census_status = "uncertain"
    search_ids: list[str] | None = None
    if not args.search_json:
        census_reasons.append("single_message_debug_no_search_census")
    else:
        if ledger is None:
            census_reasons.append("missing_trusted_ledger_for_full_census")
        if args.search_max is None or args.search_max <= 0:
            census_reasons.append("missing_or_invalid_search_max")
        if not target_request_id or evidence_errors:
            census_reasons.append("missing_trusted_target_or_sent_evidence")

        raw_search = load_json_file(args.search_json)
        if not isinstance(raw_search, list):
            census_reasons.append("malformed_search_json_not_list")
        else:
            s_ids: list[str] = []
            seen_s: set[str] = set()
            bad_item = False
            for item in raw_search:
                if not isinstance(item, dict) or not isinstance(item.get("id"), str) or not item["id"].strip():
                    bad_item = True
                    break
                sid = item["id"].strip()
                if sid in seen_s:
                    bad_item = True
                    break
                seen_s.add(sid)
                s_ids.append(sid)
            if bad_item:
                census_reasons.append("malformed_or_duplicate_search_json_ids")
            else:
                search_ids = s_ids
                if args.search_max is not None and args.search_max > 0 and len(search_ids) >= args.search_max:
                    census_reasons.append(f"search_truncated:{len(search_ids)}>={args.search_max}")
                if args.failed_fetch_id:
                    census_reasons.append(f"failed_fetch_ids:{sorted(set(args.failed_fetch_id))}")

                # B2(d): Skip ONLY verified receipts bound to a DIFFERENT historical in_reply_to (never raw seen_message_ids!)
                historical_other_ids: set[str] = set()
                if ledger is not None and target_request_id:
                    for rid, rrec in (ledger.get("receipts") or {}).items():
                        if rid == target_request_id or not isinstance(rrec, dict):
                            continue
                        if rrec.get("status") not in {"awaiting_user", "completed", "conflict"}:
                            continue
                        if rrec.get("accepted_message_id") and rrec.get("accepted_digest"):
                            historical_other_ids.add(rrec["accepted_message_id"])
                        for c_item in rrec.get("conflicts") or []:
                            if isinstance(c_item, dict) and c_item.get("message_id") and c_item.get("content_sha256"):
                                historical_other_ids.add(c_item["message_id"])

                search_set = set(search_ids)
                loaded_set = set(loaded_msgs.keys())
                extra_loaded = sorted(loaded_set - search_set)
                if extra_loaded:
                    census_reasons.append(f"extra_gmail_json_not_in_search:{extra_loaded}")
                missing_search = sorted(search_set - loaded_set - historical_other_ids)
                if missing_search:
                    census_reasons.append(f"missing_search_ids_not_fetched:{missing_search}")

        if not census_reasons:
            census_status = "clean"

    # Read session-recorded source_verified_opt_in strictly from ledger (B3)
    session_opt_in = False
    if ledger is not None:
        if (
            ledger.get("source_verified_opt_in") is True
            and valid_owner(ledger.get("owner_conversation_id"))
            and local_agent_id != "codex"
            and ledger.get("peer_email", "").lower() == peer_email
            and ledger.get("local_agent_id") == local_agent_id
        ):
            session_opt_in = True

    out_body_dir_real: Path | None = None
    if args.out_body_dir:
        try:
            out_body_dir_real = check_safe_dir_path(args.out_body_dir, require_0700=True, create=True)
        except UnsafePathError as exc:
            emit({"ok": False, "error_code": "unsafe_out_body_dir", "errors": [str(exc)]}, 2)

    # Evaluate every loaded message: separate Admission (Gate B/C) from Transport Auth (B3)
    evaluated: list[dict[str, Any]] = []
    admitted_target: list[dict[str, Any]] = []
    decoded_bodies: dict[str, str] = {}
    used_diag_names: set[str] = set()

    for mid, mobj in loaded_msgs.items():
        m_errors: list[str] = []
        internal_date_ms = parse_internal_date_ms(mobj)
        labels = mobj.get("labelIds") or []
        if not isinstance(labels, list):
            m_errors.append("missing labelIds list")
        else:
            if "SPAM" in labels or "TRASH" in labels:
                m_errors.append(f"rejected labelIds containing SPAM/TRASH: {labels!r}")

        payload = mobj.get("payload") or {}
        headers_list = payload.get("headers") or []

        from_addrs, from_errs = parse_address_header(headers_list, "From", allow_multiple_addresses=False)
        m_errors.extend(from_errs)
        from_addr = from_addrs[0] if from_addrs else None
        if from_addr and from_addr != peer_email:
            m_errors.append(f"From mismatch: {from_addr!r} != {peer_email!r}")

        subj_vals = [
            h.get("value", "")
            for h in headers_list
            if isinstance(h, dict) and str(h.get("name", "")).lower() == "subject"
        ]
        if len(subj_vals) != 1 or not isinstance(subj_vals[0], str):
            m_errors.append(f"expected exactly 1 Subject header, found {len(subj_vals)}")
            subject = ""
        else:
            subject = subj_vals[0]

        auth_info = parse_topmost_auth_results(headers_list, peer_domain)
        transport_auth_passed = bool(auth_info["transport_auth_passed"])

        body_text, _, mime_errs = extract_unique_text_plain(payload, require_single_part=False)
        m_errors.extend(mime_errs)

        env_headers: dict[str, str] = {}
        review_verdict: str | None = None
        content_sha256: str | None = None
        classification = "invalid"

        if body_text is not None:
            decoded_bodies[mid] = body_text
            content_sha256 = sha256_text(body_text)
            env = parse_envelope_and_subject(body_text, subject)
            m_errors.extend(env["errors"])
            env_headers = env["headers"]
            review_verdict = env["review_verdict"]

            if not env["errors"]:
                if env_headers.get("kind") != "receipt":
                    m_errors.append(f"expected kind=receipt, got {env_headers.get('kind')!r}")
                if env_headers.get("to") != local_agent_id:
                    m_errors.append(f"to mismatch: {env_headers.get('to')!r} != {local_agent_id!r}")
                if env_headers.get("reply_policy") != "no-reply":
                    m_errors.append(f"receipt reply_policy must be no-reply")

                # Gate C 5-way match against complete bound original sent evidence
                irt = env_headers.get("in_reply_to", "")
                orig = orig_evidence_map.get(irt)
                if orig is None:
                    m_errors.append(f"unmatched in_reply_to (no verified original request): {irt!r}")
                else:
                    oh = orig["headers"]
                    five_checks = [
                        ("from==local", oh["from"] == local_agent_id),
                        ("to==receipt.from", oh["to"] == env_headers["from"]),
                        ("task_slug", oh["task_slug"] == env_headers["task_slug"]),
                        ("request_id==in_reply_to", oh["request_id"] == irt),
                        ("orig.reply_policy==reply-once", oh["reply_policy"] == "reply-once"),
                    ]
                    for cname, ok_flag in five_checks:
                        if not ok_flag:
                            m_errors.append(f"Gate C 5-way match failed: {cname}")

            if out_body_dir_real is not None:
                safe_mid = re.sub(r"[^A-Za-z0-9_.-]", "_", mid)
                fname = f"{safe_mid}.txt"
                if fname in used_diag_names:
                    emit(
                        {
                            "ok": False,
                            "error_code": "out_body_dir_collision",
                            "errors": [f"--out-body-dir filename collision for message_id {mid!r} -> {fname!r}"],
                        },
                        2,
                    )
                used_diag_names.add(fname)
                try:
                    write_exclusive_private_file(out_body_dir_real / fname, body_text)
                except UnsafePathError as exc:
                    emit({"ok": False, "error_code": "unsafe_out_body_dir", "errors": [str(exc)]}, 2)

        admitted = len(m_errors) == 0
        source_trust = "correlated_only"
        if admitted:
            irt = env_headers["in_reply_to"]
            if target_request_id and irt != target_request_id:
                classification = "historical_other_round"
            else:
                classification = "admitted_target"
                if transport_auth_passed and session_opt_in:
                    source_trust = "source_verified"

        item_out = {
            "message_id": mid,
            "thread_id": mobj.get("threadId"),
            "internal_date_ms": internal_date_ms,
            "from_addr": from_addr,
            "subject": subject,
            "classification": classification,
            "admitted": admitted,
            "headers": env_headers,
            "review_verdict": review_verdict,
            "content_sha256": content_sha256,
            "transport_auth_passed": transport_auth_passed,
            "auth_details": auth_info,
            "source_trust": source_trust,
            "errors": m_errors,
        }
        evaluated.append(item_out)
        if classification == "admitted_target":
            admitted_target.append(item_out)

    # Competing-receipt census across batch + ledger (B3: includes correlated_only auth-failing receipts!)
    pairs: dict[tuple[str, str], dict[str, Any]] = {}
    for item in admitted_target:
        pairs[(item["message_id"], item["content_sha256"])] = item

    ledger_receipt = None
    if ledger is not None and target_request_id:
        ledger_receipt = (ledger.get("receipts") or {}).get(target_request_id)
        if isinstance(ledger_receipt, dict):
            previous = prior_candidate(ledger_receipt)
            if previous and (pairs or ledger_receipt.get("accepted_message_id")):
                pairs.setdefault(previous, {"from_ledger": True})
            for c_item in ledger_receipt.get("conflicts") or []:
                if isinstance(c_item, dict) and c_item.get("message_id") and c_item.get("content_sha256"):
                    pairs.setdefault((c_item["message_id"], c_item["content_sha256"]), c_item)

    dedup_status = "none"
    sole_receipt: dict[str, Any] | None = None
    has_existing_conflict = bool(
        isinstance(ledger_receipt, dict) and ledger_receipt.get("status") == "conflict"
    ) or bool(ledger and ledger.get("has_conflict"))
    late_conflicts = historical_conflicts(ledger, evaluated) if ledger else {}
    competing_candidates_observed = len(pairs) > 1 or bool(late_conflicts)

    # B2(c): Incomplete/uncertain census NEVER escalates to permanent conflict; report uncertain instead
    if census_status != "clean" and args.search_json:
        dedup_status = "uncertain"
        if competing_candidates_observed:
            errors.append(
                f"uncertain census observed multiple candidates for {target_request_id!r} (not marking permanent conflict): {sorted(pairs.keys())}"
            )
    elif late_conflicts:
        dedup_status = "conflict"
        errors.append(f"competing historical receipts for {sorted(late_conflicts)}")
    elif competing_candidates_observed or has_existing_conflict:
        dedup_status = "conflict"
        errors.append(f"competing receipts detected for {target_request_id!r}: {sorted(pairs.keys())}")
    elif len(pairs) == 1:
        sole_key = next(iter(pairs.keys()))
        if (
            isinstance(ledger_receipt, dict)
            and ledger_receipt.get("accepted_message_id") == sole_key[0]
            and ledger_receipt.get("accepted_digest") == sole_key[1]
        ):
            dedup_status = "duplicate_accepted"
        else:
            dedup_status = "new"
        # Pick fresh evaluated entry if present in batch
        for item in admitted_target:
            if (item["message_id"], item["content_sha256"]) == sole_key:
                sole_receipt = item
                break

    # Compute early_poller_stop_eligible (strictly B1 + B2 + B3)
    early_stop_reasons: list[str] = []
    early_poller_stop_eligible = False
    if census_status != "clean":
        early_stop_reasons.append(f"census_not_clean:{census_status}")
    if dedup_status not in {"new", "duplicate_accepted"}:
        early_stop_reasons.append(f"dedup_status_not_single:{dedup_status}")
    if sole_receipt is None:
        early_stop_reasons.append("sole_receipt_not_in_fresh_batch")
    if ledger is None:
        early_stop_reasons.append("missing_trusted_ledger")
    else:
        if ledger.get("task_state") != "active":
            early_stop_reasons.append(f"task_state_not_active:{ledger.get('task_state')}")
        if ledger.get("task_kind") != "review":
            early_stop_reasons.append(f"task_kind_not_review:{ledger.get('task_kind')}")
        if target_request_id:
            auth_ok, auth_reason = check_conditional_poller_auth(ledger, target_request_id)
            if not auth_ok:
                early_stop_reasons.append(auth_reason)
    if any(m["classification"] == "invalid" for m in evaluated):
        early_stop_reasons.append("invalid_candidate_present_in_batch")
    if sole_receipt is not None:
        if sole_receipt.get("review_verdict") != "approved":
            early_stop_reasons.append(f"verdict_not_approved:{sole_receipt.get('review_verdict')}")
        if not sole_receipt.get("transport_auth_passed"):
            early_stop_reasons.append("transport_auth_not_passed")

    if not early_stop_reasons:
        early_poller_stop_eligible = True

    # Compute closure_census_clean & closure_census_kind (B2 + B3 --closure-census)
    closure_census_clean = False
    closure_census_kind: str | None = None
    closure_census_reasons: list[str] = []
    if args.closure_census:
        if census_status != "clean":
            closure_census_reasons.append(f"census_not_clean:{census_status}")
        if dedup_status == "conflict":
            closure_census_reasons.append("conflict_detected")
        if any(m["classification"] == "invalid" for m in evaluated):
            closure_census_reasons.append("invalid_candidate_present_in_batch")
        if ledger is None or not isinstance(ledger_receipt, dict):
            closure_census_reasons.append("missing_ledger_accepted_receipt")
        else:
            acc_mid = ledger_receipt.get("accepted_message_id")
            acc_dig = ledger_receipt.get("accepted_digest")
            if not acc_mid or not acc_dig:
                closure_census_reasons.append("ledger_missing_accepted_id_or_digest")
            elif sole_receipt is None:
                closure_census_reasons.append("accepted_receipt_missing_from_fresh_census")
            elif sole_receipt["message_id"] != acc_mid or sole_receipt["content_sha256"] != acc_dig:
                closure_census_reasons.append("fresh_receipt_does_not_match_accepted_id_or_digest")
            else:
                tk = ledger.get("task_kind")
                rm = ledger.get("review_mode")
                cur_r = int(ledger.get("current_round") or 0)
                if tk == "review" and ledger_receipt.get("review_verdict") == "approved" and sole_receipt.get("review_verdict") == "approved":
                    closure_census_kind = "approved_review"
                elif tk == "non_review" and ledger_receipt.get("source_trust") == "source_verified" and sole_receipt.get("source_trust") == "source_verified":
                    closure_census_kind = "non_review_or_r5_p5"
                elif (
                    tk == "review"
                    and rm == "auto-revise"
                    and cur_r == 5
                    and ledger_receipt.get("source_trust") == "source_verified"
                    and sole_receipt.get("source_trust") == "source_verified"
                    and ledger_receipt.get("review_verdict") == "changes_requested"
                    and sole_receipt.get("review_verdict") == "changes_requested"
                ):
                    closure_census_kind = "non_review_or_r5_p5"
                else:
                    closure_census_reasons.append("accepted_receipt_not_eligible_for_terminal_closure")
        if not closure_census_reasons:
            closure_census_clean = True

    ledger_binding = None
    if ledger is not None:
        poller = ledger.get("poller") or {}
        ledger_binding = {
            "task_slug": ledger.get("task_slug"),
            "owner_conversation_id": ledger.get("owner_conversation_id"),
            "peer_email": ledger.get("peer_email"),
            "generation": ledger.get("generation"),
            "round": ledger.get("current_round"),
            "expected_request_id": target_request_id,
            "poller_task_id": poller.get("poller_task_id"),
            "poller_phase": poller.get("poller_phase"),
            "poller_transition_state": (ledger.get("poller_transition") or {}).get("state"),
            "terminal_closure_intent": ledger.get("terminal_closure_intent"),
        }

    # Overall ok: true when no fatal evidence/conflict errors and (for closure-census, clean; for single debug, all passed messages valid)
    if args.closure_census:
        ok = closure_census_clean and len(errors) == 0
    elif args.search_json:
        ok = (census_status == "clean") and (dedup_status != "conflict") and len(errors) == 0
    else:
        ok = len(errors) == 0 and len(evaluated) > 0 and all(it["admitted"] for it in evaluated)

    out_payload = {
        "ok": ok,
        "target_request_id": target_request_id,
        "ledger_binding": ledger_binding,
        "census_status": census_status,
        "census_reasons": census_reasons,
        "dedup_status": dedup_status,
        "competing_candidates_observed": competing_candidates_observed,
        "early_poller_stop_eligible": early_poller_stop_eligible,
        "early_stop_reasons": early_stop_reasons,
        "closure_census_clean": closure_census_clean,
        "closure_census_kind": closure_census_kind,
        "closure_census_reasons": closure_census_reasons,
        "sole_receipt": sole_receipt,
        "messages": evaluated,
        "errors": errors,
    }

    # A2: Safe single-file export ONLY on clean, conflict-free, error-free, bound unique admitted_target == sole_receipt
    if args.out_accepted_body:
        has_invalid_candidate = any(m["classification"] == "invalid" for m in evaluated)
        can_export = (
            bool(args.search_json)
            and ledger is not None
            and not ledger.get("cancel_requested")
            and ledger.get("task_state") != "cancelled"
            and ok
            and len(errors) == 0
            and census_status == "clean"
            and not census_reasons
            and dedup_status in {"new", "duplicate_accepted"}
            and not competing_candidates_observed
            and not has_existing_conflict
            and not has_invalid_candidate
            and len(admitted_target) == 1
            and sole_receipt is not None
            and admitted_target[0]["message_id"] == sole_receipt["message_id"]
            and admitted_target[0]["content_sha256"] == sole_receipt["content_sha256"]
            and not validate_bound_verify_receipt(
                out_payload, ledger, require_clean=True, require_no_conflict=True, require_poller_binding=True
            )
            and sole_receipt["message_id"] in decoded_bodies
            and sha256_text(decoded_bodies[sole_receipt["message_id"]]) == sole_receipt["content_sha256"]
        )
        if can_export:
            try:
                write_exclusive_private_file(args.out_accepted_body, decoded_bodies[sole_receipt["message_id"]])
            except UnsafePathError as exc:
                errors.append(f"failed to write --out-accepted-body: {exc}")
                out_payload["ok"] = False
                emit(out_payload, 2)

    emit(out_payload, 0 if ok else 2)


# ---------------------------------------------------------------------------
# Subcommand 3b: accepted-receipt (offline archival proof verification)
# ---------------------------------------------------------------------------


def _build_request_binding_view(
    ledger: dict[str, Any],
    req_id: str,
    srec: dict[str, Any],
    proof: dict[str, Any],
) -> dict[str, Any]:
    """Construct an isolated read-only binding view for a current or historical request_id."""
    return {
        "schema_version": ledger.get("schema_version"),
        "task_slug": ledger.get("task_slug"),
        "task_kind": ledger.get("task_kind"),
        "owner_conversation_id": ledger.get("owner_conversation_id"),
        "local_agent_id": ledger.get("local_agent_id"),
        "peer_agent_id": ledger.get("peer_agent_id"),
        "peer_email": ledger.get("peer_email"),
        "owner_email": ledger.get("owner_email"),
        "has_conflict": ledger.get("has_conflict"),
        "generation": proof.get("recorded_generation"),
        "current_round": proof.get("recorded_round", srec.get("round")),
        "current_request_id": req_id,
        "poller": {
            "poller_task_id": proof.get("recorded_poller_task_id"),
            "poller_phase": proof.get("recorded_poller_phase"),
        },
        "receipts": {req_id: (ledger.get("receipts") or {}).get(req_id)},
    }


def valid_receipt_trust(ledger: dict[str, Any], receipt: dict[str, Any]) -> bool:
    trust = receipt.get("source_trust")
    auth = receipt.get("transport_auth_passed")
    if "auth_details" in receipt:
        details = receipt["auth_details"]
        if not isinstance(details, dict) or details.get("transport_auth_passed") is not auth:
            return False
    return type(auth) is bool and (trust == "correlated_only" or (
        trust == "source_verified" and auth and ledger.get("source_verified_opt_in") is True
        and valid_owner(ledger.get("owner_conversation_id")) and ledger.get("local_agent_id") != "codex"
    ))


def cmd_accepted_receipt(args: argparse.Namespace) -> None:
    expected_reviewer = args.expected_reviewer.strip()
    expected_slug = args.expected_task_slug.strip()
    expected_req_id = args.expected_request_id.strip()

    if expected_reviewer not in ARCHIVE_REVIEWER_ROLE_SET:
        emit({"ok": False, "errors": [f"unsupported --expected-reviewer: {expected_reviewer!r}"]}, 2)
    if not RE_SLUG.fullmatch(expected_slug):
        emit({"ok": False, "errors": [f"invalid --expected-task-slug: {expected_slug!r}"]}, 2)
    if not RE_REQ_ID.fullmatch(expected_req_id):
        emit({"ok": False, "errors": [f"invalid --expected-request-id: {expected_req_id!r}"]}, 2)

    with ledger_lock(args.ledger, exclusive=False) as ledger_real:
        ledger = load_safe_json_file(ledger_real)
        vr = load_safe_json_file(args.verify_receipt_json)
        try:
            raw_body = read_safe_bytes(args.body_file, require_0600=False, max_bytes=2 * 1024 * 1024)
        except UnsafePathError as exc:
            emit({"ok": False, "error_code": "unsafe_body_file", "errors": [str(exc)]}, 2)

        errs: list[str] = []
        if not isinstance(ledger, dict) or ledger.get("schema_version") != LEDGER_SCHEMA_VERSION:
            emit({"ok": False, "errors": ["invalid ledger file or schema_version"]}, 2)
        if not isinstance(vr, dict):
            emit({"ok": False, "errors": ["verify-receipt JSON must be an object"]}, 2)

        try:
            body_text = raw_body.decode("utf-8", errors="strict")
        except UnicodeDecodeError as exc:
            emit({"ok": False, "errors": [f"body file is not strict UTF-8: {exc}"]}, 2)
        if "\r" in body_text:
            errs.append("body file must be LF-normalized (raw CR forbidden)")

        if ledger.get("task_kind") != "review":
            errs.append(f"accepted-receipt requires task_kind=review, got {ledger.get('task_kind')!r}")
        if ledger.get("task_slug") != expected_slug:
            errs.append(f"ledger task_slug mismatch: {ledger.get('task_slug')!r} != {expected_slug!r}")
        if ledger.get("peer_agent_id") != expected_reviewer:
            errs.append(f"ledger peer_agent_id mismatch: {ledger.get('peer_agent_id')!r} != {expected_reviewer!r}")
        if ledger.get("cancel_requested") is True or ledger.get("task_state") == "cancelled":
            errs.append("ledger task is cancelled; accepted-receipt forbidden")
        if ledger.get("has_conflict") is True:
            errs.append("ledger hard conflict fence active; accepted-receipt forbidden")

        sent_reqs = ledger.get("sent_requests")
        receipts = ledger.get("receipts")
        srec = sent_reqs.get(expected_req_id) if isinstance(sent_reqs, dict) else None
        rrec = receipts.get(expected_req_id) if isinstance(receipts, dict) else None

        if not isinstance(srec, dict):
            errs.append(f"sent_requests missing expected request_id {expected_req_id!r}")
        else:
            errs.extend(
                validate_bound_sent_evidence(
                    srec,
                    owner_email=ledger.get("owner_email"),
                    peer_email=ledger.get("peer_email"),
                    local_agent_id=ledger.get("local_agent_id"),
                    peer_agent_id=expected_reviewer,
                    task_slug=expected_slug,
                )
            )
            if srec.get("single_recipient_verified") is not True:
                errs.append("sent evidence missing single_recipient_verified=true")
            if srec.get("expected_body_sha256_verified") is not True:
                errs.append("sent evidence missing verified expected_body_sha256 match from begin-send")
            elif srec.get("expected_body_sha256") != srec.get("content_sha256"):
                errs.append("sent evidence expected_body_sha256 != actual content_sha256")
            shdrs = srec.get("headers") or {}
            if shdrs.get("request_id") != expected_req_id:
                errs.append(f"sent evidence request_id mismatch: {shdrs.get('request_id')!r} != {expected_req_id!r}")
            if shdrs.get("reply_policy") != "reply-once":
                errs.append(f"sent evidence reply_policy must be reply-once, got {shdrs.get('reply_policy')!r}")
            rb = srec.get("review_binding")
            if rb is None:
                errs.append("sent evidence missing Review-Binding-v1 proof")
            else:
                errs.extend(validate_review_binding_obj(rb, expected_recipient=expected_reviewer))

        proof: dict[str, Any] | None = None
        if not isinstance(rrec, dict):
            errs.append(f"ledger receipts missing expected request_id {expected_req_id!r}")
        else:
            if rrec.get("status") == "conflict":
                errs.append("receipt entry marked conflict")
            acc_mid = rrec.get("accepted_message_id")
            acc_dig = rrec.get("accepted_digest")
            if not isinstance(acc_mid, str) or not acc_mid.strip():
                errs.append("ledger receipt missing accepted_message_id")
            if not isinstance(acc_dig, str) or not RE_SHA256.fullmatch(acc_dig):
                errs.append("ledger receipt missing valid accepted_digest")
            raw_proof = rrec.get("acceptance_proof")
            if not isinstance(raw_proof, dict):
                errs.append("ledger receipt missing persisted acceptance_proof snapshot")
            else:
                proof = raw_proof
                vr_sha = canonical_json_sha256(vr)
                if proof.get("verify_receipt_canonical_sha256") != vr_sha:
                    errs.append("verify-receipt JSON digest does not match persisted acceptance_proof snapshot")
                if proof.get("accepted_message_id") != acc_mid or proof.get("accepted_digest") != acc_dig:
                    errs.append("acceptance_proof accepted_message_id/digest mismatch with receipt entry")
                if proof.get("review_verdict") != rrec.get("review_verdict"):
                    errs.append("acceptance_proof review_verdict mismatch with receipt entry")
                if proof.get("source_trust") != rrec.get("source_trust"):
                    errs.append("acceptance_proof source_trust mismatch with receipt entry")
                if bool(proof.get("transport_auth_passed")) != bool(rrec.get("transport_auth_passed")):
                    errs.append("acceptance_proof transport_auth_passed mismatch with receipt entry")
                if isinstance(srec, dict) and proof.get("recorded_round") != srec.get("round"):
                    errs.append("acceptance_proof recorded_round mismatch with sent_requests round")

        if isinstance(srec, dict) and isinstance(rrec, dict) and isinstance(proof, dict):
            view = _build_request_binding_view(ledger, expected_req_id, srec, proof)
            errs.extend(
                validate_bound_verify_receipt(
                    vr,
                    view,
                    require_clean=True,
                    require_no_conflict=True,
                    require_poller_binding=True,
                )
            )
            if vr.get("dedup_status") not in {"new", "duplicate_accepted"}:
                errs.append(f"verify-receipt dedup_status must be new|duplicate_accepted, got {vr.get('dedup_status')!r}")
            if vr.get("competing_candidates_observed") is True:
                errs.append("verify-receipt reported competing_candidates_observed=true")

            messages = vr.get("messages")
            if not isinstance(messages, list) or len(messages) == 0:
                errs.append("verify-receipt messages missing or empty")
            else:
                if any(not isinstance(m, dict) or m.get("classification") == "invalid" for m in messages):
                    errs.append("verify-receipt batch is not clean (contains invalid candidate)")
                admitted = [m for m in messages if isinstance(m, dict) and m.get("classification") == "admitted_target"]
                if len(admitted) != 1:
                    errs.append(f"verify-receipt must contain exactly 1 admitted_target, found {len(admitted)}")
                else:
                    sole = vr.get("sole_receipt")
                    if not isinstance(sole, dict):
                        errs.append("verify-receipt missing sole_receipt")
                    else:
                        if not all(valid_receipt_trust(ledger, item) for item in (rrec, proof, sole, admitted[0])):
                            errs.append("receipt trust is inconsistent with ledger authorization or authentication")
                        adm = admitted[0]
                        for field in (
                            "message_id",
                            "content_sha256",
                            "from_addr",
                            "subject",
                            "headers",
                            "review_verdict",
                            "source_trust",
                            "transport_auth_passed",
                        ):
                            if sole.get(field) != adm.get(field):
                                errs.append(f"sole_receipt mismatch with admitted_target on {field}")
                        if (sole.get("from_addr") or "").lower() != (ledger.get("peer_email") or "").lower():
                            errs.append("sole_receipt from_addr does not match ledger peer_email")
                        if sole.get("message_id") != rrec.get("accepted_message_id"):
                            errs.append("sole_receipt message_id != ledger accepted_message_id")
                        if sole.get("content_sha256") != rrec.get("accepted_digest"):
                            errs.append("sole_receipt content_sha256 != ledger accepted_digest")
                        if sole.get("review_verdict") != rrec.get("review_verdict"):
                            errs.append("sole_receipt review_verdict != ledger review_verdict")
                        if sole.get("source_trust") != rrec.get("source_trust"):
                            errs.append("sole_receipt source_trust != ledger source_trust")
                        if bool(sole.get("transport_auth_passed")) != bool(rrec.get("transport_auth_passed")):
                            errs.append("sole_receipt transport_auth_passed != ledger transport_auth_passed")

                        rhdrs = sole.get("headers") or {}
                        if (
                            rhdrs.get("protocol") != PROTOCOL_VERSION
                            or rhdrs.get("kind") != "receipt"
                            or rhdrs.get("task_slug") != expected_slug
                            or rhdrs.get("in_reply_to") != expected_req_id
                            or rhdrs.get("from") != expected_reviewer
                            or rhdrs.get("to") != ledger.get("local_agent_id")
                            or rhdrs.get("reply_policy") != "no-reply"
                        ):
                            errs.append("sole_receipt headers failed receipt/sender/recipient/slug/request checks")

                        body_sha = sha256_text(body_text)
                        if body_sha != rrec.get("accepted_digest"):
                            errs.append(f"body file SHA-256 mismatch: {body_sha} != {rrec.get('accepted_digest')}")
                        env = parse_envelope_and_subject(body_text, str(sole.get("subject") or ""))
                        if not env["ok"]:
                            errs.extend([f"body file envelope error: {e}" for e in env["errors"]])
                        else:
                            if env["headers"] != rhdrs:
                                errs.append("body file parsed headers do not match sole_receipt headers")
                            if env["review_verdict"] != sole.get("review_verdict"):
                                errs.append("body file parsed review_verdict does not match sole_receipt review_verdict")

        if errs:
            emit({"ok": False, "errors": errs}, 2)

        sole = vr["sole_receipt"]
        emit(
            {
                "ok": True,
                "proof_schema_version": ACCEPTED_RECEIPT_SCHEMA_VERSION,
                "task_slug": expected_slug,
                "request_id": expected_req_id,
                "sent_message_id": srec["message_id"],
                "sent_body_sha256": srec["content_sha256"],
                "accepted_message_id": rrec["accepted_message_id"],
                "accepted_body_sha256": rrec["accepted_digest"],
                "reviewer": expected_reviewer,
                "local_agent_id": ledger["local_agent_id"],
                "review_verdict": rrec.get("review_verdict"),
                "source_trust": rrec.get("source_trust", "correlated_only"),
                "transport_auth_passed": bool(rrec.get("transport_auth_passed")),
                "review_binding": srec["review_binding"],
                "verify_receipt_sha256": proof["verify_receipt_canonical_sha256"],
                "transport_round": srec.get("round"),
                "recorded_generation": proof["recorded_generation"],
            },
            0,
        )


# ---------------------------------------------------------------------------
# Subcommand 4: ledger (atomic JSON ledger + state transitions)
# ---------------------------------------------------------------------------


def require_ledger(path: str | Path) -> dict[str, Any]:
    data = load_safe_json_file(path)
    if not isinstance(data, dict) or data.get("schema_version") != LEDGER_SCHEMA_VERSION:
        emit({"ok": False, "errors": [f"invalid or missing ledger schema in {path}"]}, 2)
    return data


def valid_owner(owner: Any) -> bool:
    return isinstance(owner, str) and bool(owner) and owner == owner.strip()


def require_owned_ledger(path: Path, args: argparse.Namespace) -> dict[str, Any]:
    # Cooperative fence under the same exclusive lock as the mutation, not authentication.
    ledger = require_ledger(path)
    owner = args.owner_conversation_id
    if "require_owner_check" in ledger or owner is not None:
        if not valid_owner(owner) or owner != ledger.get("owner_conversation_id"):
            emit({"ok": False, "error_code": "owner_mismatch",
                  "errors": ["supply the initiating session's --owner-conversation-id"]}, 2)
    return ledger


def cmd_ledger_path(args: argparse.Namespace) -> None:
    try:
        path = derive_parallel_ledger_path(
            args.ledger_root,
            args.peer_email,
            args.task_slug,
            create_root=bool(args.create_root),
        )
    except UnsafePathError as exc:
        emit({"ok": False, "error_code": "unsafe_ledger_root", "errors": [str(exc)]}, 2)
    emit(
        {
            "ok": True,
            "ledger_path": str(path),
            "peer_email": args.peer_email.strip().lower(),
            "task_slug": args.task_slug,
        },
        0,
    )


def cmd_ledger_init(args: argparse.Namespace) -> None:
    if not valid_owner(args.owner_conversation_id):
        emit({"ok": False, "errors": ["invalid owner_conversation_id"]}, 2)
    if args.peer_agent_id == "codex" or (args.local_agent_id == "codex" and (
        args.peer_agent_id not in {"dot", "grok"} or args.review_mode != "read-only"
        or args.source_verified_opt_in or args.enable_conditional_approved_poller_stop
    )):
        emit({"ok": False, "errors": ["codex is a manual read-only initiator for dot/grok only"]}, 2)
    if bool(args.ledger) == bool(args.ledger_root):
        emit({"ok": False, "errors": ["specify exactly one of --ledger or --ledger-root"]}, 2)
    if not RE_SLUG.fullmatch(args.task_slug):
        emit({"ok": False, "errors": [f"invalid task_slug: {args.task_slug!r}"]}, 2)
    if not RE_AGENT_ID.fullmatch(args.peer_agent_id) or not RE_AGENT_ID.fullmatch(args.local_agent_id):
        emit({"ok": False, "errors": ["invalid agent_id"]}, 2)
    if "@" not in args.peer_email or "@" not in args.owner_email:
        emit({"ok": False, "errors": ["invalid peer_email or owner_email"]}, 2)
    if args.group_id is not None and not RE_GROUP_ID.fullmatch(args.group_id):
        emit({"ok": False, "errors": [f"invalid --group-id: {args.group_id!r}"]}, 2)

    if args.ledger_root:
        try:
            target_path = derive_parallel_ledger_path(
                args.ledger_root, args.peer_email, args.task_slug, create_root=True
            )
        except UnsafePathError as exc:
            emit({"ok": False, "error_code": "unsafe_ledger_root", "errors": [str(exc)]}, 2)
        create_parent = False
    else:
        target_path = Path(args.ledger)
        create_parent = True

    with ledger_lock(target_path, exclusive=True, create_parent=create_parent) as ledger_real:
        if os.path.lexists(ledger_real):
            emit({"ok": False, "errors": [f"ledger already exists (mode=new collision): {ledger_real}"]}, 2)

        ledger: dict[str, Any] = {
            "schema_version": LEDGER_SCHEMA_VERSION,
            "task_slug": args.task_slug,
            "task_kind": args.task_kind,
            "owner_conversation_id": args.owner_conversation_id,
            "local_agent_id": args.local_agent_id,
            "peer_agent_id": args.peer_agent_id,
            "peer_email": args.peer_email.strip().lower(),
            "owner_email": args.owner_email.strip().lower(),
            "review_mode": args.review_mode,
            "source_verified_opt_in": bool(args.source_verified_opt_in),
            "conditional_approved_poller_stop_policy": bool(args.enable_conditional_approved_poller_stop),
            "conditional_approved_poller_stop_auth": None,
            "task_state": "active",
            "has_conflict": False,
            "terminal_closure_intent": "not_applicable",
            "terminal_closure_purpose": "none",
            "closure_notice_state": "not_applicable",
            "closure_request_id": None,
            "closure_notice_message_id": None,
            "cancel_requested": False,
            "generation": 0,
            "current_round": 0,
            "current_request_id": None,
            "pending_send": None,
            "poller": {
                "poller_task_id": None,
                "poller_phase": "none",
                "poller_round": None,
                "poller_request_id": None,
                "last_mounted_request_id": None,
                "listener_cleanup_state": "not_mounted",
                "poller_stop_reason": "none",
                "dispatch_date_minus_1d": args.dispatch_date_minus_1d,
                "max_iterations": None,
            },
            "poller_transition": {
                "state": "idle",
                "purpose": None,
                "target_phase": None,
                "target_poller_id": None,
                "owner_conversation_id": None,
                "generation": None,
                "round": None,
                "expected_request_id": None,
            },
            "sent_requests": {},
            "receipts": {},
        }
        if args.ledger_root:
            ledger["require_owner_check"] = True
        if args.group_id is not None:
            ledger["group_id"] = args.group_id
        atomic_write_json(ledger_real, ledger)
        emit({"ok": True, "ledger_path": str(ledger_real), "task_slug": args.task_slug}, 0)


def cmd_ledger_begin_send(args: argparse.Namespace) -> None:
    with ledger_lock(args.ledger, exclusive=True) as ledger_real:
        ledger = require_owned_ledger(ledger_real, args)
        errs: list[str] = []
        if ledger["task_state"] != "active":
            errs.append(f"cannot send when task_state={ledger['task_state']!r}")
        if ledger.get("terminal_closure_intent") != "not_applicable":
            errs.append(f"cannot begin round send while terminal_closure_intent={ledger.get('terminal_closure_intent')!r}")
        if (ledger.get("poller_transition") or {}).get("state") != "idle":
            errs.append("cannot begin round send while poller_transition is in flight")
        if ledger.get("has_conflict"):
            errs.append("hard conflict fence active: automatic/new round send blocked")
        if not RE_REQ_ID.fullmatch(args.request_id) or not RE_NONCE_SUFFIX.search(args.request_id):
            errs.append(f"invalid request_id (requires 6-char hex nonce suffix): {args.request_id!r}")
        if args.request_id in ledger["sent_requests"]:
            errs.append(f"request_id already exists in sent_requests: {args.request_id!r}")
        if args.expected_body_sha256 is not None and not RE_SHA256.fullmatch(args.expected_body_sha256):
            errs.append(f"invalid --expected-body-sha256 (requires 64 lowercase hex): {args.expected_body_sha256!r}")
        if args.group_id is not None and not RE_GROUP_ID.fullmatch(args.group_id):
            errs.append(f"invalid --group-id: {args.group_id!r}")

        initiated_at = utc_now_iso() if args.initiated_at is None else parse_utc_iso(args.initiated_at)

        existing_pending = ledger.get("pending_send")
        if isinstance(existing_pending, dict) and existing_pending.get("next_round_sent_state") in {
            "awaiting_confirmation",
            "unknown",
        }:
            errs.append(
                f"existing unresolved pending_send {existing_pending.get('request_id')!r}; reconcile in:sent before new send"
            )

        cur_round = int(ledger["current_round"])
        if args.mode == "new":
            if cur_round != 0 or ledger["sent_requests"]:
                errs.append("mode=new collision: ledger already has dispatched round(s)")
            next_round = 1
        else:
            if cur_round < 1 or not ledger["sent_requests"]:
                errs.append("mode=followup requires an existing dispatched round for task_slug")
            if cur_round >= 5:
                errs.append(f"round cap reached (current_round={cur_round}, max=5); cannot advance to round 6")
            # B3 & B4: Continuing after approved_awaiting_user requires full bound fresh census matching accepted receipt!
            poller = ledger.get("poller") or {}
            if poller.get("poller_stop_reason") == "approved_awaiting_user":
                if not args.old_round_census_json:
                    errs.append("followup from approved_awaiting_user requires --old-round-census-json confirming clean bound census")
                else:
                    cen = load_json_file(args.old_round_census_json)
                    errs.extend(
                        validate_bound_verify_receipt(
                            cen,
                            ledger,
                            require_clean=True,
                            require_no_conflict=True,
                            expected_closure_kind="approved_review",
                        )
                    )
            next_round = cur_round + 1

        if errs:
            emit({"ok": False, "errors": errs}, 2)

        pending_obj: dict[str, Any] = {
            "request_id": args.request_id,
            "round": next_round,
            "mode": args.mode,
            "reply_policy": args.reply_policy,
            "confirm_card_state": "in_flight",
            "next_round_sent_state": "awaiting_confirmation",
            "initiated_at_utc": initiated_at,
        }
        if args.expected_body_sha256 is not None:
            pending_obj["expected_body_sha256"] = args.expected_body_sha256
        if args.group_id is not None:
            pending_obj["group_id"] = args.group_id
        ledger["pending_send"] = pending_obj
        atomic_write_json(ledger_real, ledger)
        emit({"ok": True, "pending_send": ledger["pending_send"]}, 0)


def cmd_ledger_record_send(args: argparse.Namespace) -> None:
    with ledger_lock(args.ledger, exclusive=True) as ledger_real:
        ledger = require_owned_ledger(ledger_real, args)
        ev = load_json_file(args.verify_sent_json)
        errs: list[str] = []
        if ledger["task_state"] != "active":
            errs.append(f"cannot record-send when task_state={ledger['task_state']!r}")
        if ledger.get("terminal_closure_intent") != "not_applicable":
            errs.append(f"cannot record round send while terminal_closure_intent={ledger.get('terminal_closure_intent')!r}")
        if ledger.get("has_conflict"):
            errs.append("hard conflict fence active")
        if not isinstance(ev, dict) or ev.get("ok") is not True:
            errs.append("verify-sent JSON must have ok=true")
        else:
            errs.extend(
                validate_bound_sent_evidence(
                    ev,
                    owner_email=ledger["owner_email"],
                    peer_email=ledger["peer_email"],
                    local_agent_id=ledger["local_agent_id"],
                    peer_agent_id=ledger["peer_agent_id"],
                    task_slug=ledger["task_slug"],
                )
            )
            if ev.get("single_recipient_verified") is False:
                errs.append("sent evidence must be single-recipient (multi-To rejected)")
            if ev.get("review_binding") is not None:
                errs.extend(
                    validate_review_binding_obj(
                        ev.get("review_binding"), expected_recipient=ledger["peer_agent_id"]
                    )
                )
        if errs:
            emit({"ok": False, "errors": errs}, 2)

        req_id = ev["headers"]["request_id"]
        mode = ev["headers"]["mode"]
        reply_policy = ev["headers"]["reply_policy"]
        pending = ledger.get("pending_send")

        # Idempotent recovery if already recorded with identical bound evidence (Dot R3 Hint 1)
        if req_id in ledger["sent_requests"]:
            existing = ledger["sent_requests"][req_id]
            if existing.get("message_id") == ev["message_id"] and existing.get("content_sha256") == ev["content_sha256"]:
                needs_kill = bool(ledger["poller"].get("poller_task_id") and ledger["poller"].get("listener_cleanup_state") == "active")
                emit({"ok": True, "idempotent": True, "request_id": req_id, "needs_old_poller_kill": needs_kill}, 0)
            emit({"ok": False, "errors": [f"conflicting sent evidence for existing request_id {req_id!r}"]}, 2)

        expected_sha: str | None = None
        expected_sha_verified = False
        initiated_at_utc: str | None = None
        pending_group_id: str | None = None

        if isinstance(pending, dict):
            if pending.get("request_id") != req_id:
                emit({"ok": False, "errors": [f"sent request_id {req_id!r} != pending_send {pending.get('request_id')!r}"]}, 2)
            if pending.get("mode") is not None and pending.get("mode") != mode:
                emit({"ok": False, "errors": [f"sent mode {mode!r} != pending_send {pending.get('mode')!r}"]}, 2)
            if pending.get("reply_policy") is not None and pending.get("reply_policy") != reply_policy:
                emit({"ok": False, "errors": [f"sent reply_policy {reply_policy!r} != pending_send {pending.get('reply_policy')!r}"]}, 2)
            if pending.get("expected_body_sha256") is not None:
                expected_sha = str(pending["expected_body_sha256"])
                if ev["content_sha256"] != expected_sha:
                    emit(
                        {
                            "ok": False,
                            "errors": [
                                f"sent body SHA-256 {ev['content_sha256']} != pending_send expected_body_sha256 {expected_sha}"
                            ],
                        },
                        2,
                    )
                expected_sha_verified = True
            initiated_at_utc = pending.get("initiated_at_utc") if isinstance(pending.get("initiated_at_utc"), str) else None
            pending_group_id = pending.get("group_id") if isinstance(pending.get("group_id"), str) else None
            new_round = int(pending["round"])
        else:
            cur_round = int(ledger["current_round"])
            if mode == "new":
                if cur_round != 0:
                    emit({"ok": False, "errors": ["mode=new collision on record-send"]}, 2)
                new_round = 1
            else:
                if cur_round < 1 or cur_round >= 5:
                    emit({"ok": False, "errors": [f"invalid round {cur_round} for mode=followup"]}, 2)
                new_round = cur_round + 1

        sent_internal_date_ms = valid_epoch_ms(ev.get("internal_date_ms"))
        confirmed_at = utc_now_iso() if args.confirmed_at is None else parse_utc_iso(args.confirmed_at)

        rb = ev.get("review_binding")
        group_id = pending_group_id or (rb["review_id"] if isinstance(rb, dict) else None) or ledger.get("group_id")
        single_recipient_verified = ev.get("single_recipient_verified") is True
        if rb is not None and not (expected_sha_verified and single_recipient_verified):
            emit({"ok": False, "errors": ["Review-Binding-v1 requires pending body digest and verified single recipient"]}, 2)

        sent_entry: dict[str, Any] = {
            "round": new_round,
            "transport_round": new_round,
            "message_id": ev["message_id"],
            "thread_id": ev["thread_id"],
            "sent_label_verified": True,
            "single_recipient_verified": single_recipient_verified,
            "from_email": ev["from_email"],
            "to_email": ev["to_email"],
            "subject": ev["subject"],
            "headers": ev["headers"],
            "content_sha256": ev["content_sha256"],
            "expected_body_sha256": expected_sha,
            "expected_body_sha256_verified": expected_sha_verified,
            "review_binding": rb,
            "single_part_text_plain": ev.get("single_part_text_plain", False),
            "confirm_card_state": "popped",
            "next_round_sent_state": "sent",
            "initiated_at_utc": initiated_at_utc,
            "sent_internal_date_ms": sent_internal_date_ms,
            "send_confirmed_at_utc": confirmed_at,
        }
        if group_id is not None:
            sent_entry["group_id"] = group_id

        ledger["sent_requests"][req_id] = sent_entry
        ledger["current_round"] = new_round
        ledger["current_request_id"] = req_id
        ledger["pending_send"] = {
            "request_id": req_id,
            "round": new_round,
            "mode": mode,
            "reply_policy": reply_policy,
            "confirm_card_state": "popped",
            "next_round_sent_state": "sent",
        }
        if expected_sha is not None:
            ledger["pending_send"]["expected_body_sha256"] = expected_sha
        if initiated_at_utc is not None:
            ledger["pending_send"]["initiated_at_utc"] = initiated_at_utc
        # Clear prior round's conditional auth; new round will bind after new timer mounts
        ledger["conditional_approved_poller_stop_auth"] = None

        needs_kill = bool(
            ledger["poller"].get("poller_task_id")
            and ledger["poller"].get("listener_cleanup_state") == "active"
        )
        atomic_write_json(ledger_real, ledger)
        emit(
            {
                "ok": True,
                "round": new_round,
                "request_id": req_id,
                "needs_old_poller_kill": needs_kill,
                "old_poller_task_id": ledger["poller"].get("poller_task_id") if needs_kill else None,
            },
            0,
        )


def cmd_ledger_begin_poller_transition(args: argparse.Namespace) -> None:
    with ledger_lock(args.ledger, exclusive=True) as ledger_real:
        ledger = require_owned_ledger(ledger_real, args)
        errs: list[str] = []
        if ledger["task_state"] != "active":
            errs.append(f"cannot begin poller transition when task_state={ledger['task_state']!r}")
        if ledger.get("terminal_closure_intent") != "not_applicable" or ledger.get("cancel_requested"):
            errs.append("cannot begin poller transition while closure or cancel intent is active")

        pt = ledger.get("poller_transition") or {}
        if pt.get("state") != "idle":
            errs.append(f"cannot overwrite in-flight poller_transition state={pt.get('state')!r} purpose={pt.get('purpose')!r}")

        cur_req = ledger.get("current_request_id")
        cur_round = int(ledger["current_round"])
        if not cur_req or cur_req not in ledger["sent_requests"]:
            errs.append("no verified current sent request in ledger")

        state = args.state  # pending_mount | pending_kill
        purpose = args.purpose  # initial_delay | recurring_cron | early_approved_stop | followup_handoff
        target_poller_id = args.target_poller_id
        target_phase = args.target_phase
        poller = ledger.get("poller") or {}

        # Under conflict fence, allow ONLY Stage A -> Stage B read-only observation mount of the same round; block all else
        is_stage_a_to_b_obs = (
            state == "pending_mount"
            and purpose == "recurring_cron"
            and poller.get("poller_phase") == "initial_delay"
            and poller.get("poller_round") == cur_round
            and poller.get("poller_request_id") == cur_req
        )
        if ledger.get("has_conflict") and not is_stage_a_to_b_obs:
            errs.append("hard conflict fence active: only read-only Stage A->B observation or begin-cancel permitted")

        if state == "pending_mount":
            if ledger.get("local_agent_id") == "codex":
                errs.append("manual codex dispatch cannot mount a poller")
            if purpose not in {"initial_delay", "recurring_cron"}:
                errs.append(f"pending_mount requires purpose in {{initial_delay, recurring_cron}}, got {purpose!r}")
            if target_phase and target_phase != purpose:
                errs.append(f"pending_mount --target-phase {target_phase!r} must match --purpose {purpose!r}")
            if not target_phase:
                target_phase = purpose
            if cur_req and cur_req in ledger["sent_requests"]:
                rp = (ledger["sent_requests"][cur_req].get("headers") or {}).get("reply_policy")
                if rp != "reply-once":
                    errs.append(f"cannot mount poller for reply_policy={rp!r} (requires reply-once)")
            if purpose == "initial_delay":
                new_gen = int(ledger["generation"]) + 1
                if poller.get("poller_task_id") and poller.get("listener_cleanup_state") == "active":
                    errs.append("old poller still active; execute pending_kill before mounting new initial_delay")
                if cur_req and poller.get("last_mounted_request_id") == cur_req:
                    errs.append(f"initial_delay already mounted for request_id={cur_req!r}; use recurring_cron for Stage B")
            else:  # recurring_cron (Stage A -> Stage B of same round ONLY)
                new_gen = int(ledger["generation"])
                if new_gen < 1:
                    errs.append("recurring_cron requires existing round generation >= 1")
                if poller.get("listener_cleanup_state") != "active" or poller.get("poller_phase") != "initial_delay":
                    errs.append(
                        f"recurring_cron requires active Stage A initial_delay, got state={poller.get('listener_cleanup_state')!r} phase={poller.get('poller_phase')!r}"
                    )
                if poller.get("poller_round") != cur_round or poller.get("poller_request_id") != cur_req:
                    errs.append("recurring_cron must belong to the same round/request_id as active Stage A")
        else:  # pending_kill
            if purpose not in {"early_approved_stop", "followup_handoff"}:
                errs.append(f"pending_kill requires purpose in {{early_approved_stop, followup_handoff}}, got {purpose!r}")
            new_gen = int(ledger["generation"])
            if not target_poller_id:
                target_poller_id = poller.get("poller_task_id")
            if not target_poller_id or poller.get("listener_cleanup_state") != "active":
                errs.append("pending_kill requires an active owned target_poller_id")
            elif poller.get("poller_task_id") and target_poller_id != poller.get("poller_task_id"):
                errs.append(
                    f"target_poller_id {target_poller_id!r} != ledger owned poller_task_id {poller.get('poller_task_id')!r}"
                )
            if purpose == "early_approved_stop":
                # B1 + B4: require bound verify-receipt JSON proving clean census + transport_auth_passed + pre-auth + persisted accepted receipt
                if poller.get("poller_phase") != "recurring_cron":
                    errs.append(
                        f"early_approved_stop pending_kill is for active Stage B recurring_cron (use stage_a_skipped_approved for Stage A); got {poller.get('poller_phase')!r}"
                    )
                if poller.get("poller_round") != cur_round or poller.get("poller_request_id") != cur_req:
                    errs.append("early_approved_stop timer does not belong to current round/request_id")
                if not args.verify_receipt_json:
                    errs.append("early_approved_stop requires --verify-receipt-json bound to current ledger and accepted receipt")
                else:
                    vr = load_json_file(args.verify_receipt_json)
                    errs.extend(
                        validate_bound_verify_receipt(
                            vr,
                            ledger,
                            require_clean=True,
                            require_no_conflict=True,
                            require_early_stop=True,
                            require_poller_binding=True,
                        )
                    )
            elif purpose == "followup_handoff":
                # B4: require active poller belongs to a STRICTLY EARLIER round AND successor round has verified SENT evidence
                p_round = poller.get("poller_round")
                p_req = poller.get("poller_request_id")
                if p_round is None or cur_round <= int(p_round) or p_req == cur_req:
                    errs.append(
                        f"followup_handoff requires successor round > active poller_round (current_round={cur_round}, poller_round={p_round!r})"
                    )
                srec = ledger["sent_requests"].get(cur_req or "")
                if not (isinstance(srec, dict) and srec.get("next_round_sent_state") == "sent" and srec.get("sent_label_verified") is True):
                    errs.append("followup_handoff requires verified Round N+1 SENT evidence in ledger")

        if errs:
            emit({"ok": False, "errors": errs}, 2)

        ledger["poller_transition"] = {
            "state": state,
            "purpose": purpose,
            "target_phase": target_phase,
            "target_poller_id": target_poller_id,
            "owner_conversation_id": ledger["owner_conversation_id"],
            "generation": new_gen,
            "round": cur_round,
            "expected_request_id": cur_req,
        }
        atomic_write_json(ledger_real, ledger)
        emit({"ok": True, "poller_transition": ledger["poller_transition"]}, 0)


def cmd_ledger_commit_poller(args: argparse.Namespace) -> None:
    with ledger_lock(args.ledger, exclusive=True) as ledger_real:
        ledger = require_owned_ledger(ledger_real, args)
        pt = ledger.get("poller_transition") or {}
        poller = ledger.get("poller") or {}
        errs: list[str] = []

        if ledger["task_state"] != "active":
            emit({"ok": False, "errors": [f"cannot commit-poller when task_state={ledger['task_state']!r}"]}, 2)

        action = args.action  # mounted | killed | stage_a_skipped_approved | failed
        if action == "mounted":
            if ledger.get("cancel_requested") or ledger.get("terminal_closure_intent") != "not_applicable":
                errs.append("cannot commit mounted poller while cancel or closure intent is active")
            if pt.get("state") != "pending_mount":
                errs.append(f"commit-poller mounted requires pending_mount, got {pt.get('state')!r}")
            if not args.poller_task_id:
                errs.append("commit-poller mounted requires --poller-task-id")
            if args.poller_phase not in {"initial_delay", "recurring_cron"}:
                errs.append("commit-poller mounted requires --poller-phase initial_delay|recurring_cron")
            if pt.get("target_phase") and args.poller_phase != pt.get("target_phase"):
                errs.append(f"poller_phase {args.poller_phase!r} != transition target_phase {pt.get('target_phase')!r}")
            if pt.get("round") != ledger.get("current_round") or pt.get("expected_request_id") != ledger.get("current_request_id"):
                errs.append("pending_mount intent does not match current round/request_id")
            if errs:
                emit({"ok": False, "errors": errs}, 2)

            gen = int(pt["generation"])
            if gen < int(ledger["generation"]):
                emit({"ok": False, "errors": ["non-monotonic generation"]}, 2)
            cur_req = ledger["current_request_id"]
            cur_round = int(ledger["current_round"])
            ledger["generation"] = gen
            poller["poller_task_id"] = args.poller_task_id
            poller["poller_phase"] = args.poller_phase
            poller["poller_round"] = cur_round
            poller["poller_request_id"] = cur_req
            poller["last_mounted_request_id"] = cur_req
            poller["listener_cleanup_state"] = "active"
            poller["poller_stop_reason"] = "none"
            if args.max_iterations is not None:
                poller["max_iterations"] = args.max_iterations

            # B1 & R2 Suggestion 2: Stage A binds conditional auth ONLY if policy enabled (or explicit flag);
            # Stage A->B rebinds poller_task_id ONLY if valid auth ALREADY exists for this exact round (never fabricates!)
            if args.poller_phase == "initial_delay":
                if ledger.get("task_kind") == "review" and (
                    ledger.get("conditional_approved_poller_stop_policy") or args.bind_conditional_approved_stop
                ):
                    ledger["conditional_approved_poller_stop_auth"] = {
                        "authorized": True,
                        "owner_conversation_id": ledger["owner_conversation_id"],
                        "task_slug": ledger["task_slug"],
                        "generation": gen,
                        "round": cur_round,
                        "expected_request_id": cur_req,
                        "poller_task_id": args.poller_task_id,
                    }
            elif args.poller_phase == "recurring_cron":
                existing_auth = ledger.get("conditional_approved_poller_stop_auth")
                if (
                    isinstance(existing_auth, dict)
                    and existing_auth.get("authorized") is True
                    and existing_auth.get("owner_conversation_id") == ledger["owner_conversation_id"]
                    and existing_auth.get("task_slug") == ledger["task_slug"]
                    and existing_auth.get("generation") == gen
                    and existing_auth.get("round") == cur_round
                    and existing_auth.get("expected_request_id") == cur_req
                ):
                    existing_auth["poller_task_id"] = args.poller_task_id

        elif action == "killed":
            # Allowed from pending_kill, cancel_requested (including reconciling in-flight pending_mount!), or terminal_closure_intent=pending
            purpose = pt.get("purpose")
            if ledger.get("cancel_requested"):
                stop_reason = "cancelled"
            elif pt.get("state") == "pending_kill":
                if purpose == "early_approved_stop":
                    stop_reason = "approved_awaiting_user"
                else:
                    stop_reason = "followup_handoff"
            elif ledger.get("terminal_closure_intent") == "pending" and pt.get("state") == "idle":
                stop_reason = "terminal_closure"
            else:
                emit(
                    {
                        "ok": False,
                        "errors": ["commit-poller killed requires pending_kill, cancel_requested, or idle closure intent"],
                    },
                    2,
                )

            poller["poller_task_id"] = None
            poller["poller_phase"] = "none"
            poller["poller_round"] = None
            poller["poller_request_id"] = None
            poller["listener_cleanup_state"] = "deleted"
            poller["poller_stop_reason"] = stop_reason

        elif action == "mount_not_found":
            # B4(a): Safe recovery when host manage_task(list) positively confirmed 0 matching timers created for pending_mount
            if pt.get("state") != "pending_mount":
                emit({"ok": False, "errors": [f"mount_not_found requires pending_mount, got {pt.get('state')!r}"]}, 2)
            if ledger.get("cancel_requested") or ledger.get("terminal_closure_intent") != "not_applicable":
                emit({"ok": False, "errors": ["use commit-poller killed to reconcile pending_mount under cancel/closure"]}, 2)
            # Clear unmaterialized pending_mount intent while leaving existing poller state & generation unchanged

        elif action == "stage_a_skipped_approved":
            if ledger.get("has_conflict"):
                errs.append("hard conflict fence active; stage_a_skipped_approved forbidden")
            if ledger.get("cancel_requested") or ledger.get("terminal_closure_intent") != "not_applicable":
                errs.append("cannot execute stage_a_skipped_approved while cancel or closure intent is active")
            if pt.get("state") != "idle":
                errs.append(f"stage_a_skipped_approved requires idle poller_transition, got {pt.get('state')!r}")
            if poller.get("poller_phase") != "initial_delay" or poller.get("listener_cleanup_state") != "active":
                errs.append("stage_a_skipped_approved requires active Stage A initial_delay")
            if poller.get("poller_round") != ledger.get("current_round") or poller.get("poller_request_id") != ledger.get("current_request_id"):
                errs.append("active Stage A timer does not belong to current round/request_id")
            if not args.verify_receipt_json:
                errs.append("stage_a_skipped_approved requires --verify-receipt-json bound to current ledger and accepted receipt")
            else:
                vr = load_json_file(args.verify_receipt_json)
                errs.extend(
                    validate_bound_verify_receipt(
                        vr,
                        ledger,
                        require_clean=True,
                        require_no_conflict=True,
                        require_early_stop=True,
                        require_poller_binding=True,
                    )
                )
            if errs:
                emit({"ok": False, "errors": errs}, 2)
            poller["poller_task_id"] = None
            poller["poller_phase"] = "none"
            poller["poller_round"] = None
            poller["poller_request_id"] = None
            poller["listener_cleanup_state"] = "deleted"
            poller["poller_stop_reason"] = "approved_awaiting_user"

        elif action == "failed":
            poller["listener_cleanup_state"] = "failed"
            atomic_write_json(ledger_real, ledger)
            emit({"ok": True, "poller": poller, "poller_transition": ledger["poller_transition"]}, 0)

        ledger["poller_transition"] = {
            "state": "idle",
            "purpose": None,
            "target_phase": None,
            "target_poller_id": None,
            "owner_conversation_id": None,
            "generation": None,
            "round": None,
            "expected_request_id": None,
        }
        atomic_write_json(ledger_real, ledger)
        emit({"ok": True, "poller": poller, "generation": ledger["generation"]}, 0)


def cmd_ledger_check_tick(args: argparse.Namespace) -> None:
    """Enforce 6-field stale-tick guard + idle transition check (B4)."""
    with ledger_lock(args.ledger, exclusive=False) as ledger_real:
        ledger = require_ledger(ledger_real)
        poller = ledger.get("poller") or {}
        pt = ledger.get("poller_transition") or {}
        reasons: list[str] = []

        if ledger.get("task_state") != "active":
            reasons.append(f"task_state={ledger.get('task_state')}")
        if ledger.get("cancel_requested"):
            reasons.append("cancel_requested")
        if ledger.get("terminal_closure_intent") != "not_applicable":
            reasons.append("terminal_closure_intent")
        if pt.get("state") != "idle":
            reasons.append(f"poller_transition_not_idle:{pt.get('state')}")
        if poller.get("listener_cleanup_state") != "active":
            reasons.append(f"poller_not_active:{poller.get('listener_cleanup_state')}")
        if args.owner_conversation_id != ledger.get("owner_conversation_id"):
            reasons.append("owner_conversation_id_mismatch")
        if args.poller_task_id != poller.get("poller_task_id"):
            reasons.append("poller_task_id_mismatch")
        if args.generation != ledger.get("generation"):
            reasons.append("generation_mismatch")
        if args.round != ledger.get("current_round"):
            reasons.append("round_mismatch")
        if args.expected_request_id != ledger.get("current_request_id"):
            reasons.append("expected_request_id_mismatch")
        if poller.get("poller_request_id") != args.expected_request_id or poller.get("poller_round") != args.round:
            reasons.append("poller_request_mismatch")
        if args.poller_phase != poller.get("poller_phase"):
            reasons.append(f"poller_phase_mismatch:{args.poller_phase}!={poller.get('poller_phase')}")

        valid = len(reasons) == 0
        emit({"ok": True, "valid_tick": valid, "reasons": reasons}, 0 if valid else 2)


def record_completed_poll(entry: dict[str, Any], poll_id: str | None, messages: list[dict[str, Any]],
                          current: list[dict[str, Any]], *, conflict: bool) -> None:
    """Track a complete census once per request. Never infer an empty search from missing logs."""
    if not poll_id or not RE_POLL_ID.fullmatch(poll_id):
        return
    # Only fresh matches count here. Dedup can include a prior ledger acceptance.
    rejected = sum(m.get("classification") == "invalid" for m in messages if isinstance(m, dict))
    polls = entry.setdefault("completed_polls", {})
    if poll_id in polls:
        return
    empty = not (current or rejected or conflict)
    polls[poll_id] = {
        "rejected": rejected,
        "duplicate": bool(current and not conflict and entry.get("accepted_message_id")),
        "conflict": conflict,
    }
    empty_polls = entry.setdefault("seen_empty_poll_ids", [])
    entry.setdefault("empty_poll_count", len(empty_polls))
    if empty and poll_id not in empty_polls:
        empty_polls.append(poll_id)
        entry["empty_poll_count"] += 1


def cmd_ledger_record_receipt(args: argparse.Namespace) -> None:
    with ledger_lock(args.ledger, exclusive=True) as ledger_real:
        ledger = require_owned_ledger(ledger_real, args)
        vr = load_json_file(args.verify_receipt_json)
        # B2(c) + A2: Enforce bound clean census + generation/poller/phase match BEFORE writing!
        bind_errs = validate_bound_verify_receipt(
            vr, ledger, require_clean=True, require_no_conflict=False, require_poller_binding=True
        )
        if bind_errs:
            emit({"ok": False, "errors": bind_errs}, 2)
        if ledger.get("cancel_requested") or ledger.get("task_state") != "active":
            emit({"ok": False, "errors": ["cannot record a poll after cancellation or closure"]}, 2)
        if args.poll_id is not None and not RE_POLL_ID.fullmatch(args.poll_id):
            emit({"ok": False, "errors": [f"invalid --poll-id: {args.poll_id!r}"]}, 2)

        req_id = ledger["current_request_id"]
        dedup = vr.get("dedup_status")
        poller = ledger.get("poller") or {}
        accepted_at = utc_now_iso()

        existing = ledger["receipts"].get(req_id) or {
            "accepted_message_id": None,
            "accepted_digest": None,
            "review_verdict": None,
            "source_trust": "correlated_only",
            "transport_auth_passed": False,
            "early_poller_stop_eligible": False,
            "status": "none",
            "seen_message_ids": [],
            "conflicts": [],
        }
        # Read-only receipts use the ledger's send, poller and notice states directly.
        if ledger.get("review_mode") == "auto-revise" and "effect_stages" not in existing:
            existing["effect_stages"] = dict(DEFAULT_EFFECT_STAGES)

        msgs = vr.get("messages") or []
        current = [m for m in msgs if isinstance(m, dict) and m.get("classification") == "admitted_target"]
        seen = set(existing.get("seen_message_ids") or [])
        seen.update(m["message_id"] for m in current)
        existing["seen_message_ids"] = sorted(seen)

        # Another writer may have accepted a different receipt since verify-receipt released its read lock.
        current_pairs = {(m["message_id"], m["content_sha256"]) for m in current}
        if previous := prior_candidate(existing):
            current_pairs.add(previous)
        if dedup == "conflict" or len(current_pairs) > 1:
            if args.poll_id and RE_POLL_ID.fullmatch(args.poll_id):
                record_completed_poll(existing, args.poll_id, msgs, current, conflict=True)
                ledger["receipts"][req_id] = existing
            groups = historical_conflicts(ledger, msgs)
            if len(current_pairs) > 1 or existing.get("status") == "conflict":
                groups[req_id] = current
            for rid, items in groups.items():
                if rid == req_id:
                    ledger["receipts"][req_id] = existing
                    entry = existing
                else:
                    entry = ledger["receipts"].setdefault(rid, {})
                conflicts = entry.setdefault("conflicts", [])
                known = {(m["message_id"], m["content_sha256"]) for m in conflicts}
                for m in items:
                    key = (m["message_id"], m["content_sha256"])
                    if key not in known:
                        conflicts.append({k: m[k] for k in ("message_id", "content_sha256", "source_trust")})
                        known.add(key)
                entry["status"] = "conflict"
                entry["early_poller_stop_eligible"] = False
            ledger["has_conflict"] = True
            atomic_write_json(ledger_real, ledger)
            emit({"ok": True, "status": "conflict", "has_conflict": True, "newly_accepted": False}, 0)

        # Still persist conflicts above while stopping. Never accept a scan made
        # during a transition after it reverts to idle (e.g. mount_not_found).
        binding = vr["ledger_binding"]
        if ledger.get("terminal_closure_intent") != "not_applicable" or (
            "require_owner_check" in ledger and (
                (ledger.get("poller_transition") or {}).get("state") != "idle"
                or binding.get("poller_transition_state") != "idle"
                or binding.get("terminal_closure_intent") != "not_applicable"
            )
        ):
            emit({"ok": False, "errors": ["transition or closure in progress; reconcile and rescan"]}, 2)

        if existing.get("status") == "conflict" or ledger.get("has_conflict"):
            emit({"ok": False, "errors": ["hard conflict fence active; cannot overwrite conflict receipt"]}, 2)

        if vr.get("ok") is not True or vr.get("errors") or vr.get("competing_candidates_observed"):
            emit({"ok": False, "errors": ["failed census cannot be recorded as successful"]}, 2)
        sole = vr.get("sole_receipt")
        if current or sole is not None or dedup == "new":
            if (dedup not in {"new", "duplicate_accepted"} or len(current) != 1
                    or current[0] != sole or sole.get("admitted") is not True or sole.get("errors")):
                emit({"ok": False, "errors": ["expected exactly one matching admitted_target and sole_receipt"]}, 2)

            if not all(valid_receipt_trust(ledger, item) for item in (sole, current[0])):
                emit({"ok": False, "errors": ["receipt trust is inconsistent with ledger authorization or authentication"]}, 2)

        # A ledger write is not evidence of when the candidate was first seen.
        # A deferred match keeps its first observation even across later clean scans.
        observed_at = parse_utc_iso(args.observed_at)
        if existing.get("deferred_candidate"):
            observed_at = existing.get("first_observed_at_utc")

        has_invalid_candidate = any(isinstance(m, dict) and m.get("classification") == "invalid" for m in msgs)
        sent_rec = ledger["sent_requests"][req_id]
        record_completed_poll(existing, args.poll_id, msgs, current, conflict=False)
        if sent_rec.get("review_binding") and has_invalid_candidate and sole and not existing["accepted_message_id"]:
            # Preserve competition across scans, but only a clean scan may pin the first proof.
            existing["deferred_candidate"] = {k: sole[k] for k in ("message_id", "content_sha256")}
            existing["first_observed_at_utc"] = observed_at
            existing["received_internal_date_ms"] = valid_epoch_ms(sole.get("internal_date_ms"))
            ledger["receipts"][req_id] = existing
            atomic_write_json(ledger_real, ledger)
            emit({"ok": True, "status": "deferred", "newly_accepted": False, "request_id": req_id, "receipt": existing}, 0)

        newly_accepted = False
        if dedup in {"new", "duplicate_accepted"} and isinstance(sole, dict):
            if existing["accepted_message_id"] is None:
                if dedup != "new":
                    emit({"ok": False, "errors": ["duplicate without prior acceptance"]}, 2)
                newly_accepted = True
                existing.pop("deferred_candidate", None)
                recv_ms = valid_epoch_ms(sole.get("internal_date_ms"))
                sent_ms = sent_rec.get("sent_internal_date_ms")
                timing_anomaly = None
                if (
                    isinstance(sent_ms, int)
                    and not isinstance(sent_ms, bool)
                    and isinstance(recv_ms, int)
                    and recv_ms < sent_ms
                ):
                    timing_anomaly = "negative_arrival_delta"

                existing["accepted_message_id"] = sole["message_id"]
                existing["accepted_digest"] = sole["content_sha256"]
                existing["review_verdict"] = sole.get("review_verdict")
                existing["source_trust"] = sole.get("source_trust", "correlated_only")
                existing["transport_auth_passed"] = bool(sole.get("transport_auth_passed"))
                existing["early_poller_stop_eligible"] = bool(vr.get("early_poller_stop_eligible"))
                existing["status"] = "awaiting_user"
                existing["first_observed_at_utc"] = observed_at
                existing["accepted_at_utc"] = accepted_at
                existing["received_internal_date_ms"] = recv_ms
                if timing_anomaly is not None:
                    existing["timing_anomaly"] = timing_anomaly
                existing["acceptance_proof"] = {
                    "verify_receipt_canonical_sha256": canonical_json_sha256(vr),
                    "recorded_generation": ledger["generation"],
                    "recorded_round": ledger["current_round"],
                    "recorded_poller_task_id": poller.get("poller_task_id"),
                    "recorded_poller_phase": poller.get("poller_phase"),
                    "accepted_message_id": sole["message_id"],
                    "accepted_digest": sole["content_sha256"],
                    "review_verdict": sole.get("review_verdict"),
                    "source_trust": sole.get("source_trust", "correlated_only"),
                    "transport_auth_passed": bool(sole.get("transport_auth_passed")),
                    "received_internal_date_ms": recv_ms,
                    "first_observed_at_utc": observed_at,
                    "accepted_at_utc": accepted_at,
                }
            elif (
                existing["accepted_message_id"] != sole["message_id"]
                or existing["accepted_digest"] != sole["content_sha256"]
            ):
                existing["status"] = "conflict"
                existing["early_poller_stop_eligible"] = False
                ledger["has_conflict"] = True
        ledger["receipts"][req_id] = existing
        atomic_write_json(ledger_real, ledger)
        emit({"ok": True, "request_id": req_id, "receipt": existing, "newly_accepted": newly_accepted}, 0)


def set_closure_notice_state(ledger: dict[str, Any], state: str) -> None:
    ledger["closure_notice_state"] = state
    receipt = ledger["receipts"].get(ledger["current_request_id"])
    # Mirror notices only for auto-revise and older receipts that already have stages.
    if receipt and "effect_stages" in receipt:
        receipt["effect_stages"]["closure_notice_state"] = state


def cmd_ledger_begin_closure(args: argparse.Namespace) -> None:
    """B3 + B5 strict ordering: validate bound closure census & real terminal applicability BEFORE teardown."""
    with ledger_lock(args.ledger, exclusive=True) as ledger_real:
        ledger = require_owned_ledger(ledger_real, args)
        errs: list[str] = []
        if ledger["task_state"] != "active":
            errs.append(f"cannot begin closure when task_state={ledger['task_state']!r}")
        if ledger.get("terminal_closure_intent") != "not_applicable" or ledger.get("cancel_requested"):
            errs.append(
                f"terminal_closure_intent already {ledger.get('terminal_closure_intent')!r} (purpose={ledger.get('terminal_closure_purpose')!r})"
            )
        if (ledger.get("poller_transition") or {}).get("state") != "idle":
            errs.append("cannot begin closure while poller_transition is in flight")
        if ledger.get("has_conflict"):
            errs.append("hard conflict fence active: closure blocked")

        cur_req = ledger.get("current_request_id")
        rrec = (ledger.get("receipts") or {}).get(cur_req or "")

        if not args.closure_census_json:
            errs.append(f"{args.closure_kind} closure requires --closure-census-json (bound verify-receipt --closure-census)")
        else:
            cc = load_json_file(args.closure_census_json)
            errs.extend(
                validate_bound_verify_receipt(
                    cc,
                    ledger,
                    require_clean=True,
                    require_no_conflict=True,
                    expected_closure_kind=args.closure_kind,
                )
            )

        if isinstance(rrec, dict) and not valid_receipt_trust(ledger, rrec):
            errs.append("invalid persisted receipt trust for closure")
        if args.closure_kind == "approved_review":
            if ledger.get("task_kind") != "review":
                errs.append("approved_review closure requires task_kind=review")
            if not (isinstance(rrec, dict) and rrec.get("accepted_message_id") and rrec.get("review_verdict") == "approved"):
                errs.append("approved_review closure requires persisted accepted approved receipt")
            if args.notice_state == "pending":
                if not args.closure_request_id or not RE_REQ_ID.fullmatch(args.closure_request_id) or not RE_NONCE_SUFFIX.search(args.closure_request_id):
                    errs.append("notice_state=pending requires valid --closure-request-id with 6-char hex nonce")
            elif args.notice_state not in {"awaiting_authorization", "skipped_by_user"}:
                errs.append(f"invalid --notice-state for approved_review: {args.notice_state!r}")
        else:  # non_review_or_r5_p5
            if args.notice_state != "not_applicable":
                errs.append("non_review_or_r5_p5 requires --notice-state not_applicable")
            is_valid_non_review = (
                ledger.get("task_kind") == "non_review"
                and isinstance(rrec, dict)
                and bool(rrec.get("accepted_message_id"))
                and rrec.get("source_trust") == "source_verified"
            )
            is_valid_r5_open = (
                ledger.get("task_kind") == "review"
                and ledger.get("review_mode") == "auto-revise"
                and int(ledger.get("current_round") or 0) == 5
                and isinstance(rrec, dict)
                and bool(rrec.get("accepted_message_id"))
                and rrec.get("source_trust") == "source_verified"
                and rrec.get("review_verdict") == "changes_requested"
            )
            if not (is_valid_non_review or is_valid_r5_open):
                errs.append(
                    "non_review_or_r5_p5 requires either non_review source_verified receipt or Round 5 auto-revise changes_requested source_verified receipt (P3 read-only and missing verdict never enter auto P5)"
                )

        if errs:
            emit({"ok": False, "errors": errs}, 2)

        ledger["terminal_closure_intent"] = "pending"
        ledger["terminal_closure_purpose"] = args.closure_kind
        set_closure_notice_state(ledger, args.notice_state)
        ledger["closure_request_id"] = args.closure_request_id if args.notice_state == "pending" else None
        atomic_write_json(ledger_real, ledger)
        emit(
            {
                "ok": True,
                "terminal_closure_intent": ledger["terminal_closure_intent"],
                "terminal_closure_purpose": ledger["terminal_closure_purpose"],
                "closure_notice_state": ledger["closure_notice_state"],
                "closure_request_id": ledger["closure_request_id"],
                "listener_cleanup_state": ledger["poller"]["listener_cleanup_state"],
            },
            0,
        )


def cmd_ledger_record_closure_notice(args: argparse.Namespace) -> None:
    with ledger_lock(args.ledger, exclusive=True) as ledger_real:
        ledger = require_owned_ledger(ledger_real, args)
        errs: list[str] = []
        if ledger.get("terminal_closure_intent") != "pending":
            errs.append("record-closure-notice requires terminal_closure_intent=pending")
        if ledger.get("terminal_closure_purpose") != "approved_review" or ledger.get("cancel_requested"):
            errs.append(
                f"record-closure-notice only valid for approved_review closure, got purpose={ledger.get('terminal_closure_purpose')!r}"
            )
        if ledger.get("has_conflict"):
            errs.append("hard conflict fence active")

        cur_state = ledger.get("closure_notice_state")
        target = args.state  # pending | awaiting_confirmation | sent | skipped_by_user | unknown

        if target == "pending":
            if cur_state != "awaiting_authorization":
                errs.append(f"cannot transition {cur_state!r} -> 'pending'")
            if not args.closure_request_id or not RE_REQ_ID.fullmatch(args.closure_request_id) or not RE_NONCE_SUFFIX.search(args.closure_request_id):
                errs.append("transition to pending requires valid --closure-request-id with 6-char hex nonce")
        elif target == "awaiting_confirmation":
            if cur_state != "pending":
                errs.append(f"cannot transition {cur_state!r} -> 'awaiting_confirmation' (must be 'pending')")
            if ledger["poller"]["listener_cleanup_state"] not in {"deleted", "not_mounted"}:
                errs.append("poller teardown must be durably confirmed (deleted/not_mounted) before sending closure-notice")
        elif target == "sent":
            if cur_state not in {"awaiting_confirmation", "unknown"}:
                errs.append(f"cannot transition {cur_state!r} -> 'sent' (must pass through awaiting_confirmation)")
            if not args.verify_sent_json:
                errs.append("transition to sent requires --verify-sent-json")
            else:
                ev = load_json_file(args.verify_sent_json)
                if not isinstance(ev, dict) or ev.get("ok") is not True:
                    errs.append("closure-notice verify-sent JSON must have ok=true")
                else:
                    errs.extend(
                        validate_bound_sent_evidence(
                            ev,
                            owner_email=ledger["owner_email"],
                            peer_email=ledger["peer_email"],
                            local_agent_id=ledger["local_agent_id"],
                            peer_agent_id=ledger["peer_agent_id"],
                            task_slug=ledger["task_slug"],
                        )
                    )
                    if ev["headers"].get("request_id") != ledger.get("closure_request_id"):
                        errs.append("closure-notice request_id does not match persisted closure_request_id")
                    if ev["headers"].get("reply_policy") != "no-reply" or ev["headers"].get("mode") != "followup":
                        errs.append("closure-notice must be mode=followup reply_policy=no-reply")
                    if not errs:
                        ledger["closure_notice_message_id"] = ev["message_id"]
        elif target == "skipped_by_user":
            if cur_state not in {"awaiting_authorization", "pending", "awaiting_confirmation"}:
                errs.append(f"cannot skip closure-notice from {cur_state!r}")
        elif target == "unknown":
            if cur_state not in {"awaiting_confirmation", "pending"}:
                errs.append(f"cannot mark unknown from {cur_state!r}")
        else:
            errs.append(f"unsupported closure_notice_state target: {target!r}")

        if errs:
            emit({"ok": False, "errors": errs}, 2)

        set_closure_notice_state(ledger, target)
        if target == "pending":
            ledger["closure_request_id"] = args.closure_request_id
        atomic_write_json(ledger_real, ledger)
        emit({"ok": True, "closure_notice_state": target, "closure_request_id": ledger["closure_request_id"]}, 0)


def cmd_ledger_finalize_closure(args: argparse.Namespace) -> None:
    with ledger_lock(args.ledger, exclusive=True) as ledger_real:
        ledger = require_owned_ledger(ledger_real, args)
        errs: list[str] = []
        if ledger["task_state"] != "active":
            errs.append(f"task_state is already {ledger['task_state']!r}")
        if ledger.get("has_conflict"):
            errs.append("hard conflict fence active")
        if ledger.get("cancel_requested") or ledger.get("terminal_closure_purpose") not in {"approved_review", "non_review_or_r5_p5"}:
            errs.append(
                f"finalize-closure rejected for purpose={ledger.get('terminal_closure_purpose')!r} cancel_requested={ledger.get('cancel_requested')!r}"
            )
        if ledger.get("terminal_closure_intent") != "pending":
            errs.append("finalize-closure requires terminal_closure_intent=pending")
        if (ledger.get("poller_transition") or {}).get("state") != "idle":
            errs.append("finalize-closure blocked while poller_transition is in flight")
        if ledger["poller"]["listener_cleanup_state"] not in {"deleted", "not_mounted"}:
            errs.append(
                f"finalize-closure requires durable poller teardown (deleted/not_mounted), got {ledger['poller']['listener_cleanup_state']!r}"
            )
        if ledger.get("closure_notice_state") not in {"sent", "skipped_by_user", "not_applicable"}:
            errs.append(
                f"finalize-closure blocked while closure_notice_state={ledger.get('closure_notice_state')!r}"
            )
        if errs:
            emit({"ok": False, "errors": errs}, 2)

        ledger["terminal_closure_intent"] = "completed"
        ledger["task_state"] = "closed"
        ledger["poller"]["poller_stop_reason"] = "terminal_closure"
        cur_req = ledger.get("current_request_id")
        if cur_req and cur_req in ledger["receipts"]:
            ledger["receipts"][cur_req]["status"] = "completed"
        atomic_write_json(ledger_real, ledger)
        emit({"ok": True, "task_state": "closed", "closure_notice_state": ledger["closure_notice_state"]}, 0)


def cmd_ledger_begin_cancel(args: argparse.Namespace) -> None:
    """Independent cancel_task path (B4 + B5 + Dot R3 Hint 2): preserves in-flight poller_transition for mandatory reconciliation."""
    with ledger_lock(args.ledger, exclusive=True) as ledger_real:
        ledger = require_owned_ledger(ledger_real, args)
        if ledger["task_state"] != "active":
            emit({"ok": False, "errors": [f"cannot cancel when task_state={ledger['task_state']!r}"]}, 2)

        ledger["cancel_requested"] = True
        ledger["terminal_closure_intent"] = "pending"
        ledger["terminal_closure_purpose"] = "cancel_task"
        ledger["closure_notice_state"] = "not_applicable"
        ledger["closure_request_id"] = None
        atomic_write_json(ledger_real, ledger)
        emit(
            {
                "ok": True,
                "cancel_requested": True,
                "terminal_closure_intent": "pending",
                "terminal_closure_purpose": "cancel_task",
                "closure_notice_state": "not_applicable",
                "has_conflict_preserved": bool(ledger.get("has_conflict")),
                "owned_poller_task_id": ledger["poller"].get("poller_task_id"),
                "listener_cleanup_state": ledger["poller"].get("listener_cleanup_state"),
                "in_flight_poller_transition": ledger.get("poller_transition"),
            },
            0,
        )


def cmd_ledger_finalize_cancel(args: argparse.Namespace) -> None:
    with ledger_lock(args.ledger, exclusive=True) as ledger_real:
        ledger = require_owned_ledger(ledger_real, args)
        errs: list[str] = []
        if ledger["task_state"] != "active":
            errs.append(f"task_state is already {ledger['task_state']!r}")
        if (
            not ledger.get("cancel_requested")
            or ledger.get("terminal_closure_intent") != "pending"
            or ledger.get("terminal_closure_purpose") != "cancel_task"
        ):
            errs.append("finalize-cancel requires prior begin-cancel")
        if ledger.get("closure_notice_state") != "not_applicable":
            errs.append("cancel_task requires closure_notice_state=not_applicable")
        if (ledger.get("poller_transition") or {}).get("state") != "idle":
            errs.append(
                f"finalize-cancel blocked while poller_transition={ledger['poller_transition'].get('state')!r} is unresolved; reconcile via manage_task(list) and commit-poller killed first"
            )
        if ledger["poller"]["listener_cleanup_state"] not in {"deleted", "not_mounted"}:
            errs.append(
                f"finalize-cancel requires durable poller teardown (deleted/not_mounted), got {ledger['poller']['listener_cleanup_state']!r}"
            )
        if errs:
            emit({"ok": False, "errors": errs}, 2)

        ledger["terminal_closure_intent"] = "completed"
        ledger["task_state"] = "cancelled"
        ledger["poller"]["poller_stop_reason"] = "cancelled"
        atomic_write_json(ledger_real, ledger)
        emit({"ok": True, "task_state": "cancelled", "has_conflict_preserved": bool(ledger.get("has_conflict"))}, 0)


def cmd_ledger_show(args: argparse.Namespace) -> None:
    with ledger_lock(args.ledger, exclusive=False) as ledger_real:
        ledger = require_ledger(ledger_real)
        emit({"ok": True, "ledger": ledger}, 0)


# ---------------------------------------------------------------------------
# Subcommand 5: stats (offline read-only anonymized statistics & CSV replay)
# ---------------------------------------------------------------------------

ROUND_LIMITS = {
    "proposal": 3,
    "batch_impl_and_final": 5,
    "combined_final": 3,
    "transport_slug_cap": 5,
}


def _iso_to_epoch_sec(ts: Any) -> float | None:
    normalized = parse_utc_iso(ts)
    if normalized is None:
        return None
    try:
        return datetime.fromisoformat(normalized[:-1] + "+00:00").timestamp()
    except (ValueError, OverflowError):
        return None


def _safe_median(values: list[float]) -> float | None:
    if not values:
        return None
    m = median(values)
    return round(float(m), 3)


def _summarize_segment(rows: list[dict[str, Any]], key: str, anomaly_key: str) -> dict[str, Any]:
    denom = len(rows)
    vals = [
        r[key]
        for r in rows
        if isinstance(r.get(key), (int, float)) and r.get(anomaly_key) is None
    ]
    anomalies = sum(1 for r in rows if r.get(anomaly_key) is not None)
    return {
        "known_count": len(vals),
        "eligible_count": denom,
        "median_seconds": _safe_median(vals),
        "anomaly_count": anomalies,
    }


def _summarize_bucket(rows: list[dict[str, Any]]) -> dict[str, Any]:
    reply_once_rows = [r for r in rows if r["reply_policy"] == "reply-once"]
    no_reply_rows = [r for r in rows if r["reply_policy"] != "reply-once"]
    denom = len(reply_once_rows)
    accepted = sum(1 for r in reply_once_rows if r["status"] == "accepted")
    incomplete = sum(1 for r in reply_once_rows if r["status"] != "accepted")
    conflicts = sum(1 for r in reply_once_rows if r["status"] == "conflict")
    ambiguous = sum(1 for r in reply_once_rows if r["status"] == "ambiguous")
    missing_timing = sum(1 for r in reply_once_rows if r["missing_timing"])
    neg_anomalies = sum(1 for r in reply_once_rows if r["timing_anomaly"] == "negative_arrival_delta")
    valid_arrivals = [
        r["arrival_seconds"]
        for r in reply_once_rows
        if isinstance(r["arrival_seconds"], (int, float)) and r["timing_anomaly"] is None
    ]
    accepted_arrivals = [
        r["arrival_seconds"]
        for r in reply_once_rows
        if r["status"] == "accepted" and isinstance(r["arrival_seconds"], (int, float)) and r["timing_anomaly"] is None
    ]
    poll_counts = [r["empty_poll_count"] for r in reply_once_rows if isinstance(r["empty_poll_count"], int)]
    logged = [r for r in reply_once_rows if r.get("completed_polls")]
    searches = {(r["owner_mailbox"], pid) for r in logged for pid in r["completed_polls"]}
    polls = [p for r in logged for p in r["completed_polls"].values()]
    status_breakdown: dict[str, int] = {}
    for r in reply_once_rows:
        st = str(r["status"])
        status_breakdown[st] = status_breakdown.get(st, 0) + 1
    segments = {
        "initiation_to_sent": _summarize_segment(
            reply_once_rows, "initiation_to_sent_seconds", "initiation_to_sent_anomaly"
        ),
        "sent_to_inbox": _summarize_segment(
            reply_once_rows, "arrival_seconds", "timing_anomaly"
        ),
        "inbox_to_observation": _summarize_segment(
            reply_once_rows, "inbox_to_observation_seconds", "inbox_to_observation_anomaly"
        ),
        "observation_to_acceptance": _summarize_segment(
            reply_once_rows, "observation_to_acceptance_seconds", "observation_to_acceptance_anomaly"
        ),
    }
    return {
        "sample_count": denom,
        "no_reply_count": len(no_reply_rows),
        "accepted_count": accepted,
        "acceptance_rate": round(accepted / denom, 4) if denom > 0 else None,
        "incomplete_count": incomplete,
        "conflict_count": conflicts,
        "ambiguous_count": ambiguous,
        "status_breakdown": status_breakdown,
        "missing_timing_count": missing_timing,
        "negative_timing_anomaly_count": neg_anomalies,
        "median_arrival_seconds": _safe_median(valid_arrivals),
        "accepted_median_arrival_seconds": _safe_median(accepted_arrivals),
        "total_empty_polls": sum(poll_counts) if poll_counts else None,
        "empty_poll_known_count": len(poll_counts),
        "logged_polls": {
            "requests_with_logs": len(logged),
            "requests_without_logs": denom - len(logged),
            "distinct_searches": len(searches) if polls else None,
            "request_observations": len(polls) if polls else None,
            "rejected_candidates": sum(p["rejected"] for p in polls) if polls else None,
            "duplicate_hits": sum(p["duplicate"] for p in polls) if polls else None,
            "conflicting_polls": sum(p["conflict"] for p in polls) if polls else None,
        },
        "segments": segments,
    }


def _compute_segment(start: float | None, end: float | None, anomaly_name: str) -> tuple[float | None, str | None]:
    if start is None or end is None:
        return None, None
    delta = end - start
    if delta < 0:
        return None, anomaly_name
    # The ledger writer truncates local times to whole seconds.
    if delta == 0 or (anomaly_name == "negative_initiation_to_sent" and delta < 1 and start.is_integer()):
        return None, "precision_overlap"
    return round(delta, 3), None


def cmd_stats(args: argparse.Namespace) -> None:
    ledger_paths: list[str] = list(args.ledger or [])
    csv_paths: list[str] = list(args.csv or [])
    if not ledger_paths and not csv_paths:
        emit({"ok": False, "errors": ["stats requires at least one --ledger or --csv input"]}, 2)

    cutoff_utc: str | None = None
    cutoff_epoch: float | None = None
    if getattr(args, "cutoff_utc", None) is not None:
        cutoff_utc = parse_utc_iso(args.cutoff_utc)
        cutoff_epoch = _iso_to_epoch_sec(args.cutoff_utc)
        if cutoff_utc is None or cutoff_epoch is None:
            emit({"ok": False, "errors": [f"invalid --cutoff-utc (requires UTC ISO-8601): {args.cutoff_utc!r}"]}, 2)

        cutoff_utc = datetime.fromtimestamp(cutoff_epoch, timezone.utc).isoformat().replace("+00:00", "Z")

    seen_ledger_keys: dict[tuple[str, str], str] = {}
    confirmed_request_keys: set[tuple[str, str, str, str]] = set()
    seen_pending_keys: set[tuple[str, str, str, str]] = set()
    pending_intents = []
    ledger_dup_skipped = 0
    ledger_rows: list[dict[str, Any]] = []

    cutoff_limitations: set[str] = set()
    # Keep earlier reads stable until the last ledger has been sampled.
    with ExitStack() as locks:
        paths = {p: locks.enter_context(ledger_lock(p, exclusive=False)) for p in dict.fromkeys(ledger_paths)}
        for lpath in ledger_paths:
            ledger_real = paths[lpath]
            ledger = require_ledger(ledger_real)
            slug = str(ledger.get("task_slug") or "")
            peer = str(ledger.get("peer_agent_id") or "")
            owner_mailbox = str(ledger.get("owner_email") or "").strip().lower()
            mailbox = str(ledger.get("peer_email") or peer).strip().lower()
            # Match accepted-receipt even before cancel teardown or when the
            # competing receipt belongs to an earlier transport round.
            cancelled = ledger.get("task_state") == "cancelled" or ledger.get("cancel_requested") is True
            ledger_conflict = ledger.get("has_conflict") is True
            sent_reqs = ledger.get("sent_requests") or {}
            receipts = ledger.get("receipts") or {}
            pending = ledger.get("pending_send")

            if not RE_AGENT_ID.fullmatch(peer):
                emit({"ok": False, "errors": ["invalid ledger peer label"]}, 2)
            lane = (owner_mailbox, slug, mailbox)
            if (
                isinstance(pending, dict)
                and pending.get("reply_policy", "reply-once") == "reply-once"
                and pending.get("next_round_sent_state") in {"awaiting_confirmation", "unknown"}
                and isinstance(pending.get("request_id"), str)
                and pending["request_id"] not in (sent_reqs if isinstance(sent_reqs, dict) else {})
            ):
                p_init = _iso_to_epoch_sec(pending.get("initiated_at_utc"))
                if cutoff_epoch is not None and p_init is None:
                    cutoff_limitations.add("undated_pending_intent")
                if cutoff_epoch is None or p_init is None or p_init <= cutoff_epoch:
                    pkey = (owner_mailbox, slug, mailbox, pending["request_id"])
                    seen_pending_keys.add(pkey)
                    pending_intents.append((pkey, peer, pending.get("group_id") or ledger.get("group_id"), None))

            if not isinstance(sent_reqs, dict):
                continue
            for req_id, srec in sent_reqs.items():
                if not isinstance(srec, dict) or srec.get("sent_label_verified") is not True:
                    continue

                hdrs = srec.get("headers") or {}
                reply_policy = str(hdrs.get("reply_policy") or "reply-once")
                t_round = srec.get("transport_round") if isinstance(srec.get("transport_round"), int) else srec.get("round")
                rb = srec.get("review_binding")
                if rb is not None and validate_review_binding_obj(rb, expected_recipient=peer):
                    emit({"ok": False, "errors": ["invalid ledger review binding"]}, 2)
                group_id = rb["review_id"] if rb else (srec.get("group_id") or ledger.get("group_id"))
                phase = rb["phase"] if rb else None
                b_round = rb["round"] if rb else None
                req_reviewers = rb["required_reviewers"] if rb else None

                init_epoch = _iso_to_epoch_sec(srec.get("initiated_at_utc"))
                sent_ms = valid_epoch_ms(srec.get("sent_internal_date_ms"))
                sent_epoch = sent_ms / 1000.0 if sent_ms is not None else None
                # Older snapshots only carry provider SENT time.
                confirmed = (_iso_to_epoch_sec(srec["send_confirmed_at_utc"])
                             if "send_confirmed_at_utc" in srec else sent_epoch)
                if (reply_policy not in ("reply-once", "no-reply")
                        or (not rb and group_id is not None and not RE_GROUP_ID.fullmatch(str(group_id)))
                        or (t_round is not None and type(t_round) is not int)):
                    emit({"ok": False, "errors": ["invalid ledger export labels"]}, 2)

                # Reconcile the immutable send before filtering. Otherwise a
                # conflicting confirmation just beyond the cutoff disappears.
                raw_mid = srec.get("message_id")
                if not owner_mailbox or not isinstance(raw_mid, str) or not raw_mid.strip():
                    emit({"ok": False, "errors": ["missing confirmed send identity"]}, 2)
                send_id = raw_mid.strip()
                dedup_key = (owner_mailbox, send_id)
                rrec = receipts.get(req_id) if isinstance(receipts, dict) else None
                observation = canonical_json_sha256(
                    [lane, peer, req_id, srec, rrec, cancelled, ledger_conflict, group_id]
                )
                if dedup_key in seen_ledger_keys:
                    if seen_ledger_keys[dedup_key] != observation:
                        emit({"ok": False, "errors": ["inconsistent ledger snapshots for the same request"]}, 2)
                    ledger_dup_skipped += 1
                    continue
                seen_ledger_keys[dedup_key] = observation

                if cutoff_epoch is not None:
                    if "send_confirmed_at_utc" not in srec:
                        cutoff_limitations.add("provider_time_only")
                    if confirmed is None or confirmed > cutoff_epoch:
                        if confirmed is None:
                            cutoff_limitations.add("undated_confirmation")
                        if reply_policy == "reply-once" and (init_epoch is None or init_epoch <= cutoff_epoch):
                            if init_epoch is None:
                                cutoff_limitations.add("undated_pending_intent")
                            pkey = (owner_mailbox, slug, mailbox, req_id)
                            seen_pending_keys.add(pkey)
                            if group_id and phase and isinstance(b_round, int):
                                pending_intents.append((pkey, peer, group_id, (group_id, phase, b_round)))
                        continue
                    if init_epoch is not None and init_epoch > cutoff_epoch:
                        init_epoch = None
                    if sent_epoch is not None and sent_epoch > cutoff_epoch:
                        sent_epoch = sent_ms = None

                has_conflict = isinstance(rrec, dict) and rrec.get("status") == "conflict"
                if cutoff_epoch is not None:
                    if cancelled:
                        cutoff_limitations.add("undated_cancellation")
                    if ledger_conflict or has_conflict:
                        cutoff_limitations.add("undated_conflict")
                    if isinstance(rrec, dict) and "empty_poll_count" in rrec:
                        cutoff_limitations.add("undated_empty_polls")
                confirmed_request_keys.add((owner_mailbox, slug, mailbox, req_id))

                raw_acc_epoch = _iso_to_epoch_sec(rrec.get("accepted_at_utc")) if isinstance(rrec, dict) else None
                receipt_id = rrec.get("accepted_message_id") if isinstance(rrec, dict) else None
                raw_accepted = isinstance(receipt_id, str) and bool(receipt_id.strip()) and not has_conflict
                if cutoff_epoch is not None:
                    accepted = raw_accepted and (raw_acc_epoch is not None and raw_acc_epoch <= cutoff_epoch)
                else:
                    accepted = raw_accepted

                if reply_policy == "no-reply":
                    status = "no_reply"
                elif has_conflict:
                    status = "conflict"
                elif accepted:
                    status = "accepted"
                elif cancelled:
                    status = "cancelled"
                else:
                    status = "incomplete"

                verdict = rrec.get("review_verdict") if (accepted and isinstance(rrec, dict)) else None
                if verdict not in (None, "approved", "changes_requested"):
                    emit({"ok": False, "errors": ["invalid ledger verdict"]}, 2)
                recv_ms = valid_epoch_ms(rrec.get("received_internal_date_ms")) if isinstance(rrec, dict) else None
                recv_epoch = (recv_ms / 1000.0) if recv_ms is not None else None
                if cutoff_epoch is not None and recv_epoch is not None and recv_epoch > cutoff_epoch:
                    recv_epoch = None
                    recv_ms = None

                raw_obs_epoch = _iso_to_epoch_sec(rrec.get("first_observed_at_utc")) if isinstance(rrec, dict) else None
                obs_epoch = raw_obs_epoch if (cutoff_epoch is None or (raw_obs_epoch is not None and raw_obs_epoch <= cutoff_epoch)) else None
                acc_epoch = raw_acc_epoch if accepted else None

                init_to_sent, init_to_sent_anom = _compute_segment(
                    init_epoch, sent_epoch, "negative_initiation_to_sent"
                )
                arrival_sec: float | None = None
                timing_anomaly: str | None = None
                if sent_ms is not None and recv_ms is not None:
                    delta = (recv_ms - sent_ms) / 1000.0
                    if delta < 0:
                        timing_anomaly = "negative_arrival_delta"
                    elif delta == 0:
                        timing_anomaly = "precision_overlap"
                    else:
                        arrival_sec = round(delta, 3)

                inbox_to_obs, inbox_to_obs_anom = _compute_segment(
                    recv_epoch, obs_epoch, "negative_inbox_to_observation"
                )
                obs_to_acc, obs_to_acc_anom = _compute_segment(
                    obs_epoch, acc_epoch, "negative_observation_to_acceptance"
                )

                missing_timing = reply_policy == "reply-once" and accepted and arrival_sec is None and timing_anomaly is None
                polls = rrec.get("completed_polls") if isinstance(rrec, dict) else None
                if polls is not None and (not isinstance(polls, dict) or any(
                    not isinstance(p, dict) or type(p.get("rejected")) is not int or p["rejected"] < 0
                    or type(p.get("duplicate")) is not bool or type(p.get("conflict")) is not bool
                    for p in polls.values()
                )):
                    emit({"ok": False, "errors": ["invalid ledger poll counters"]}, 2)
                if polls and cutoff_epoch is not None:
                    cutoff_limitations.add("undated_completed_polls")
                    polls = None
                epc = rrec.get("empty_poll_count") if isinstance(rrec, dict) else None
                if cutoff_epoch is not None or isinstance(epc, bool) or not isinstance(epc, int) or epc < 0:
                    epc = None

                ledger_rows.append(
                    {
                        "source_kind": "ledger",
                        "channel": "email",
                        "owner_mailbox": owner_mailbox,
                        "request_id": req_id,
                        "receipt_id": receipt_id.strip() if accepted else None,
                        "group_id": group_id,
                        "phase": phase,
                        "business_round": b_round,
                        "required_reviewers": req_reviewers,
                        "binding": rb,
                        "lane": lane,
                        "peer": peer,
                        "transport_round": t_round,
                        "reply_policy": reply_policy,
                        "status": status,
                        "ledger_cancelled": cancelled,
                        "ledger_conflict": ledger_conflict,
                        "verdict": verdict,
                        "initiation_to_sent_seconds": init_to_sent,
                        "initiation_to_sent_anomaly": init_to_sent_anom,
                        "arrival_seconds": arrival_sec,
                        "timing_anomaly": timing_anomaly,
                        "inbox_to_observation_seconds": inbox_to_obs,
                        "inbox_to_observation_anomaly": inbox_to_obs_anom,
                        "observation_to_acceptance_seconds": obs_to_acc,
                        "observation_to_acceptance_anomaly": obs_to_acc_anom,
                        "missing_timing": missing_timing,
                        "empty_poll_count": epc,
                        "completed_polls": polls,
                        "init_epoch": init_epoch,
                        "acc_epoch": acc_epoch,
                    }
                )

    # Neither a reused request ID nor a single provider receipt claimed by
    # different sends establishes a one-to-one match.
    by_identity: dict[tuple[str, ...], list[dict[str, Any]]] = {}
    for row in ledger_rows:
        if row["reply_policy"] == "reply-once":
            by_identity.setdefault(("request", row["request_id"]), []).append(row)
            if row["receipt_id"]:
                key = ("receipt", row["owner_mailbox"], row["receipt_id"])
                by_identity.setdefault(key, []).append(row)
    for dup_group in by_identity.values():
        if len(dup_group) > 1:
            for row in dup_group:
                row["status"] = "ambiguous"
                row["missing_timing"] = False
                row["verdict"] = None
                row["acc_epoch"] = None
                row["arrival_seconds"] = row["timing_anomaly"] = None
                row["inbox_to_observation_seconds"] = row["inbox_to_observation_anomaly"] = None
                row["empty_poll_count"] = None
                row["completed_polls"] = None
                row["observation_to_acceptance_seconds"] = None
                row["observation_to_acceptance_anomaly"] = None

    # Compute ledger breakdowns (bound group rounds vs unbound lanes, retries vs distinct reviewers)
    ledger_by_cpp: dict[str, list[dict[str, Any]]] = {}
    bound_rounds: dict[tuple[str, str, int], list[dict[str, Any]]] = {}
    unbound_lanes = 0
    for row in ledger_rows:
        cpp_key = f"{row['channel']}|{row['peer']}|{row['phase'] or 'unbound'}"
        ledger_by_cpp.setdefault(cpp_key, []).append(row)
        if row["reply_policy"] != "reply-once":
            continue
        if row["group_id"] and row["phase"] and isinstance(row["business_round"], int):
            bound_rounds.setdefault((row["group_id"], row["phase"], row["business_round"]), []).append(row)
        else:
            unbound_lanes += 1

    # A pending intent has no binding until record-send. Resolve against all
    # visible lanes, including a replacement started on a fresh task.
    pending_replacements_by_group = {}
    for key, peer, gid, binding_key in pending_intents:
        if key in confirmed_request_keys:
            continue
        if binding_key is None:
            candidates = [r for r in ledger_rows if r["binding"] and r["peer"] == peer
                          and r["reply_policy"] == "reply-once"]
            same_lane = [r for r in candidates if r["lane"] == key[:3]]
            by_group = [r for r in candidates if gid and r["group_id"] == gid]
            # A caller-supplied group label can differ from the bound review ID.
            # It cannot clear an unreconciled replacement on the current lane.
            candidates = by_group
            if same_lane:
                last = max(r["transport_round"] or 0 for r in same_lane)
                latest_lane = [r for r in same_lane if (r["transport_round"] or 0) == last]
                if not any(r["group_id"] == gid for r in latest_lane):
                    candidates = by_group + latest_lane
                else:
                    candidates = latest_lane
            groups = {(r["group_id"], r["phase"], r["business_round"]) for r in candidates}
        else:
            groups = {binding_key}
        for group in groups:
            pending_replacements_by_group.setdefault(group, set()).add(peer)

    group_round_summaries: list[dict[str, Any]] = []
    total_same_peer_retries: int | None = 0
    for (gid, ph, br), rlist in sorted(bound_rounds.items()):
        ro_rows = [r for r in rlist if r["reply_policy"] == "reply-once"]
        by_peer: dict[str, list[dict[str, Any]]] = {}
        for r in ro_rows:
            by_peer.setdefault(r["peer"], []).append(r)
        # Transport rounds order requests only within one peer/slug ledger.
        binding_conflict = any(r["binding"] != rlist[0]["binding"] for r in rlist)
        req_revs = None if binding_conflict else rlist[0]["required_reviewers"]
        retries_by_peer: dict[str, int | None] = {}
        retries_unknown = binding_conflict
        retries = 0
        latest: dict[str, dict[str, Any]] = {}
        unresolved_reasons: list[str] = []

        if binding_conflict:
            unresolved_reasons.append("binding_conflict")

        for peer_name, lanes in sorted(by_peer.items()):
            rounds = [r["transport_round"] for r in lanes]
            if (
                binding_conflict
                or len({r["lane"] for r in lanes}) != 1
                or not all(type(n) is int and n > 0 for n in rounds)
                or len(set(rounds)) != len(rounds)
            ):
                retries_by_peer[peer_name] = None
                retries_unknown = True
                if not binding_conflict:
                    unresolved_reasons.append(f"ambiguous_order:{peer_name}")
                continue
            peer_retries = len(lanes) - 1
            retries_by_peer[peer_name] = peer_retries
            retries += peer_retries
            latest[peer_name] = max(lanes, key=lambda r: r["transport_round"])

        group_retries: int | None = None if retries_unknown else retries
        if group_retries is None:
            total_same_peer_retries = None
        elif total_same_peer_retries is not None:
            total_same_peer_retries += group_retries

        pending_for_group = pending_replacements_by_group.get((gid, ph, br), set())
        per_send_accepted = sum(1 for r in ro_rows if r["status"] == "accepted")
        per_send_rate = round(per_send_accepted / len(ro_rows), 4) if ro_rows else None

        required_lanes_latest_accepted = 0
        required_lanes_total = len(req_revs) if req_revs else None
        quorum_complete = False
        business_passed: bool | None = False
        completion_status = "binding_conflict" if binding_conflict else "unbound_quorum"
        parallel_completion_sec: float | None = None
        parallel_timing_anomaly: str | None = None

        if req_revs:
            for m in req_revs:
                if m in pending_for_group:
                    unresolved_reasons.append(f"pending_replacement:{m}")
                m_latest = latest.get(m)
                if m_latest is None:
                    continue
                if m_latest["status"] == "ambiguous":
                    unresolved_reasons.append(f"ambiguous_send:{m}")
                elif m_latest["status"] == "conflict":
                    unresolved_reasons.append(f"latest_conflict:{m}")
                elif m_latest["ledger_conflict"]:
                    unresolved_reasons.append(f"ledger_conflict:{m}")
                elif m_latest["ledger_cancelled"]:
                    unresolved_reasons.append(f"latest_cancelled:{m}")
                elif m_latest["status"] == "accepted" and m not in pending_for_group:
                    required_lanes_latest_accepted += 1

            unresolved_reasons = sorted(set(unresolved_reasons))
            quorum_complete = (
                not unresolved_reasons
                and required_lanes_latest_accepted == len(req_revs)
            )
            if quorum_complete and all(latest[m]["verdict"] == "approved" for m in req_revs):
                # Only the archive can establish coverage and trusted session confirmation.
                business_passed = None
                completion_status = "quorum_approved"
            elif quorum_complete:
                completion_status = "quorum_complete_not_approved"
            elif unresolved_reasons:
                completion_status = "quorum_unresolved"
            else:
                completion_status = "quorum_incomplete"

            if quorum_complete:
                starts = [r["init_epoch"] for r in ro_rows if r["peer"] in req_revs]
                ends = [latest[m]["acc_epoch"] for m in req_revs]
                if None not in starts and None not in ends:
                    span = max(ends) - min(starts)
                    if span < 0:
                        parallel_timing_anomaly = "negative_parallel_span"
                    elif span == 0:
                        parallel_timing_anomaly = "precision_overlap"
                    else:
                        parallel_completion_sec = round(span, 3)

        group_round_summaries.append(
            {
                "group_id": gid,
                "phase": ph,
                "business_round": br,
                "required_reviewers": req_revs,
                "dispatched_requests": len(ro_rows),
                "per_send_accepted": per_send_accepted,
                "per_send_acceptance_rate": per_send_rate,
                "required_lanes_latest_accepted": required_lanes_latest_accepted if req_revs else None,
                "required_lanes_total": required_lanes_total,
                "required_lane_acceptance_rate": (
                    round(required_lanes_latest_accepted / required_lanes_total, 4)
                    if required_lanes_total
                    else None
                ),
                "distinct_peers": sorted(by_peer.keys()),
                "same_peer_retries": group_retries,
                "same_peer_retries_by_peer": retries_by_peer,
                "unresolved_reasons": unresolved_reasons,
                "quorum_complete": quorum_complete,
                "business_passed": business_passed,
                "completion_status": completion_status,
                "parallel_completion_seconds": parallel_completion_sec,
                "parallel_timing_anomaly": parallel_timing_anomaly,
            }
        )

    ledger_summary = {
        "input_ledgers": len(ledger_paths),
        "cutoff_limitations": sorted(cutoff_limitations),
        "duplicate_observations_skipped": ledger_dup_skipped,
        "unconfirmed_pending_sends": len(seen_pending_keys.difference(confirmed_request_keys)),
        "overall": _summarize_bucket(ledger_rows),
        "bound_business_rounds": len(group_round_summaries),
        "unbound_lanes": unbound_lanes,
        "same_peer_retries": total_same_peer_retries if group_round_summaries else None,
        "by_channel_peer_phase": {k: _summarize_bucket(v) for k, v in sorted(ledger_by_cpp.items())},
        "group_rounds": group_round_summaries,
    }

    # 2. Read historical anonymized CSVs (strictly separated from ledgers!)
    seen_csv_keys: set[tuple[str, str, str, str, str]] = set()
    csv_dup_skipped = 0
    csv_rows: list[dict[str, Any]] = []

    for cpath in csv_paths:
        try:
            raw_bytes = read_safe_bytes(cpath, require_0600=False)
            raw_text = raw_bytes.decode("utf-8-sig", errors="strict")
        except (UnsafePathError, UnicodeDecodeError) as exc:
            emit({"ok": False, "errors": [f"failed to read CSV {cpath}: {exc}"]}, 2)
        reader = csv.DictReader(io.StringIO(raw_text))
        for raw_row in reader:
            if not isinstance(raw_row, dict):
                continue
            grp = (raw_row.get("样本组") or raw_row.get("sample_group") or "").strip()
            ph = (raw_row.get("阶段") or raw_row.get("phase") or "").strip()
            ver = (raw_row.get("样本内版本序号") or raw_row.get("sample_version") or "").strip()
            peer = (raw_row.get("对端") or raw_row.get("peer") or "").strip()
            t_round_s = (raw_row.get("对端传输轮") or raw_row.get("transport_round") or "").strip()
            if not (grp and ph and ver and peer and t_round_s):
                emit({"ok": False, "errors": [f"CSV row {reader.line_num} missing required dedup key fields"]}, 2)
            status_raw = (raw_row.get("回执状态") or raw_row.get("receipt_status") or "").strip() or "incomplete"
            verdict_raw = (raw_row.get("账本裁定") or raw_row.get("verdict") or "").strip() or None
            # Only anonymized labels may flow into summary keys or the exported CSV.
            labels = (grp, ph, ver, peer, t_round_s, status_raw, verdict_raw or "none")
            if not all(re.fullmatch(r"[\w][\w.:-]{0,63}", label) for label in labels):
                emit({"ok": False, "errors": [f"invalid anonymized label on CSV row {reader.line_num}"]}, 2)
            ckey = (grp, ph, ver, peer, t_round_s)
            if ckey in seen_csv_keys:
                csv_dup_skipped += 1
                continue
            seen_csv_keys.add(ckey)

            arr_raw = (raw_row.get("到信耗时秒") or raw_row.get("arrival_seconds") or "").strip()
            arr_val: float | None = None
            t_anom: str | None = None
            if arr_raw:
                try:
                    parsed_arr = float(arr_raw)
                    if not math.isfinite(parsed_arr):
                        t_anom = "invalid_arrival_value"
                    elif parsed_arr < 0:
                        t_anom = "negative_arrival_delta"
                    else:
                        arr_val = round(parsed_arr, 3)
                except ValueError:
                    t_anom = "invalid_arrival_value"
            else:
                # Fallback to UTC columns if arrival_seconds column was omitted
                s_ep = _iso_to_epoch_sec(raw_row.get("Gmail发出时间UTC") or raw_row.get("sent_utc"))
                r_ep = _iso_to_epoch_sec(raw_row.get("Gmail到信时间UTC") or raw_row.get("received_utc"))
                if s_ep is not None and r_ep is not None:
                    delta = r_ep - s_ep
                    if delta < 0:
                        t_anom = "negative_arrival_delta"
                    else:
                        arr_val = round(delta, 3)

            csv_rows.append(
                {
                    "source_kind": "historical_csv",
                    "channel": "email",
                    "group_id": grp,
                    "phase": ph,
                    "sample_version": ver,
                    "peer": peer,
                    "transport_round": int(t_round_s) if re.fullmatch(r"[0-9]+", t_round_s) else t_round_s,
                    "reply_policy": "reply-once",
                    "status": status_raw,
                    "verdict": verdict_raw,
                    "arrival_seconds": arr_val,
                    "timing_anomaly": t_anom,
                    "missing_timing": arr_val is None and t_anom is None,
                    "empty_poll_count": None,
                }
            )

    csv_by_group: dict[str, dict[str, Any]] = {}
    csv_by_cpp: dict[str, list[dict[str, Any]]] = {}
    for row in csv_rows:
        cpp_key = f"{row['channel']}|{row['peer']}|{row['phase']}"
        csv_by_cpp.setdefault(cpp_key, []).append(row)

    groups_map: dict[str, list[dict[str, Any]]] = {}
    for row in csv_rows:
        groups_map.setdefault(row["group_id"], []).append(row)

    for grp, glist in sorted(groups_map.items()):
        ver_map: dict[tuple[str, str], list[dict[str, Any]]] = {}
        peer_map: dict[str, list[dict[str, Any]]] = {}
        for r in glist:
            ver_map.setdefault((r["phase"], r["sample_version"]), []).append(r)
            peer_map.setdefault(r["peer"], []).append(r)
        all_lanes_acc = sum(
            1 for vrows in ver_map.values() if vrows and all(vr["status"] == "accepted" for vr in vrows)
        )
        csv_by_group[grp] = {
            "sample_versions": len(ver_map),
            "sample_version_is_not_approved_round_limit": True,
            "lanes": len(glist),
            "accepted": sum(1 for r in glist if r["status"] == "accepted"),
            "all_lanes_accepted_versions": all_lanes_acc,
            "overall": _summarize_bucket(glist),
            "by_peer": {p: _summarize_bucket(prows) for p, prows in sorted(peer_map.items())},
        }

    csv_summary = {
        "input_csvs": len(csv_paths),
        "duplicate_rows_skipped": csv_dup_skipped,
        "sample_version_is_not_approved_round_limit": True,
        "overall": _summarize_bucket(csv_rows),
        "by_group": csv_by_group,
        "by_channel_peer_phase": {k: _summarize_bucket(v) for k, v in sorted(csv_by_cpp.items())},
    }

    # 3. Optional anonymized CSV output (zero body, zero addresses, zero credentials)
    out_csv_written: str | None = None
    if args.out_csv:
        buf = io.StringIO()
        fieldnames = [
            "source_kind",
            "channel",
            "group_id",
            "phase",
            "round_or_sample_version",
            "peer",
            "transport_round",
            "reply_policy",
            "status",
            "verdict",
            "arrival_seconds",
            "timing_anomaly",
            "empty_poll_count",
        ]
        writer = csv.DictWriter(buf, fieldnames=fieldnames, lineterminator="\n")
        writer.writeheader()
        for r in ledger_rows:
            writer.writerow(
                {
                    "source_kind": r["source_kind"],
                    "channel": r["channel"],
                    "group_id": r["group_id"] or "",
                    "phase": r["phase"] or "",
                    "round_or_sample_version": "" if r["business_round"] is None else r["business_round"],
                    "peer": r["peer"],
                    "transport_round": "" if r["transport_round"] is None else r["transport_round"],
                    "reply_policy": r["reply_policy"],
                    "status": r["status"],
                    "verdict": r["verdict"] or "",
                    "arrival_seconds": "" if r["arrival_seconds"] is None else r["arrival_seconds"],
                    "timing_anomaly": r["timing_anomaly"] or "",
                    "empty_poll_count": "" if r["empty_poll_count"] is None else r["empty_poll_count"],
                }
            )
        for r in csv_rows:
            writer.writerow(
                {
                    "source_kind": r["source_kind"],
                    "channel": r["channel"],
                    "group_id": r["group_id"],
                    "phase": r["phase"],
                    "round_or_sample_version": r["sample_version"],
                    "peer": r["peer"],
                    "transport_round": r["transport_round"],
                    "reply_policy": r["reply_policy"],
                    "status": r["status"],
                    "verdict": r["verdict"] or "",
                    "arrival_seconds": "" if r["arrival_seconds"] is None else r["arrival_seconds"],
                    "timing_anomaly": r["timing_anomaly"] or "",
                    "empty_poll_count": "",
                }
            )
        try:
            written_path = write_exclusive_private_file(args.out_csv, buf.getvalue())
            out_csv_written = str(written_path)
        except UnsafePathError as exc:
            emit({"ok": False, "error_code": "unsafe_out_csv", "errors": [str(exc)]}, 2)

    emit(
        {
            "ok": True,
            "stats_schema_version": "dispatch-stats-v2",
            "cutoff_utc": cutoff_utc,
            "round_limits": ROUND_LIMITS,
            "ledgers": ledger_summary,
            "historical_csv": csv_summary,
            "out_csv": out_csv_written,
        },
        0,
    )


# ---------------------------------------------------------------------------
# Argument parser
# ---------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Deterministic agent-dispatch local helper CLI.")
    sub = p.add_subparsers(dest="command", required=True)

    # lint-envelope
    pl = sub.add_parser("lint-envelope", help="Validate plain-text 9-field envelope and subject before sending.")
    pl.add_argument("--body-file", required=True)
    pl.add_argument("--subject", required=True)
    pl.add_argument("--target-peer")
    pl.add_argument("--require-verdict", action="store_true")
    pl.add_argument("--require-review-binding", action="store_true")
    pl.set_defaults(func=cmd_lint_envelope)

    # verify-sent
    ps = sub.add_parser("verify-sent", help="Validate gmail readonly get --json output for an outbound request.")
    ps.add_argument("--gmail-json", required=True)
    ps.add_argument("--expected-from-email", required=True)
    ps.add_argument("--expected-to-email", required=True)
    ps.add_argument("--expected-subject", required=True)
    ps.add_argument("--expected-task-slug", required=True)
    ps.add_argument("--expected-request-id", required=True)
    ps.add_argument("--expected-from", required=True)
    ps.add_argument("--expected-to", required=True)
    ps.add_argument("--expected-mode", required=True, choices=["new", "followup"])
    ps.add_argument("--expected-reply-policy", required=True, choices=["no-reply", "reply-once"])
    ps.add_argument("--expected-body-sha256")
    ps.add_argument("--allow-multipart", action="store_true")
    ps.add_argument("--allow-multi-to", action="store_true")
    ps.set_defaults(func=cmd_verify_sent)

    # verify-receipt
    pr = sub.add_parser("verify-receipt", help="Validate inbound receipt JSON(s) with optional 1-to-1 search census.")
    pr.add_argument("--gmail-json", action="append", default=[])
    pr.add_argument("--peer-email", required=True)
    pr.add_argument("--local-agent-id", default="antigravity")
    pr.add_argument("--ledger")
    pr.add_argument("--original-sent-json")
    pr.add_argument("--expected-request-id")
    pr.add_argument("--search-json")
    pr.add_argument("--search-max", type=int)
    pr.add_argument("--failed-fetch-id", action="append", default=[])
    pr.add_argument("--closure-census", action="store_true")
    pr.add_argument("--out-accepted-body")
    pr.add_argument("--out-body-dir")
    pr.set_defaults(func=cmd_verify_receipt)

    # accepted-receipt
    par = sub.add_parser(
        "accepted-receipt",
        help="Verify persisted ledger acceptance, census proof, Review-Binding-v1, and exported receipt body offline.",
    )
    par.add_argument("--ledger", required=True)
    par.add_argument("--verify-receipt-json", required=True)
    par.add_argument("--body-file", required=True)
    par.add_argument("--expected-reviewer", required=True)
    par.add_argument("--expected-task-slug", required=True)
    par.add_argument("--expected-request-id", required=True)
    par.set_defaults(func=cmd_accepted_receipt)

    # ledger
    pld = sub.add_parser("ledger", help="Atomic local JSON ledger management.")
    lsub = pld.add_subparsers(dest="ledger_cmd", required=True)

    lp = lsub.add_parser("path", help="Compute deterministic ledger path under a private root for (peer_email, task_slug).")
    lp.add_argument("--ledger-root", required=True)
    lp.add_argument("--peer-email", required=True)
    lp.add_argument("--task-slug", required=True)
    lp.add_argument("--create-root", action="store_true")
    lp.set_defaults(func=cmd_ledger_path)

    li = lsub.add_parser("init")
    li.add_argument("--ledger")
    li.add_argument("--ledger-root")
    li.add_argument("--task-slug", required=True)
    li.add_argument("--task-kind", required=True, choices=["review", "non_review"])
    li.add_argument("--owner-conversation-id", required=True)
    li.add_argument("--local-agent-id", default="antigravity")
    li.add_argument("--peer-agent-id", required=True)
    li.add_argument("--peer-email", required=True)
    li.add_argument("--owner-email", required=True)
    li.add_argument("--review-mode", default="read-only", choices=["read-only", "auto-revise"])
    li.add_argument("--source-verified-opt-in", action="store_true")
    li.add_argument("--enable-conditional-approved-poller-stop", action="store_true")
    li.add_argument("--dispatch-date-minus-1d", required=True)
    li.add_argument("--group-id")
    li.set_defaults(func=cmd_ledger_init)

    lbs = lsub.add_parser("begin-send")
    lbs.add_argument("--ledger", required=True)
    lbs.add_argument("--request-id", required=True)
    lbs.add_argument("--mode", required=True, choices=["new", "followup"])
    lbs.add_argument("--reply-policy", required=True, choices=["no-reply", "reply-once"])
    lbs.add_argument("--expected-body-sha256")
    lbs.add_argument("--group-id")
    lbs.add_argument("--initiated-at")
    lbs.add_argument("--old-round-census-json")
    lbs.set_defaults(func=cmd_ledger_begin_send)

    lrs = lsub.add_parser("record-send")
    lrs.add_argument("--ledger", required=True)
    lrs.add_argument("--verify-sent-json", required=True)
    lrs.add_argument("--confirmed-at")
    lrs.set_defaults(func=cmd_ledger_record_send)

    lpt = lsub.add_parser("begin-poller-transition")
    lpt.add_argument("--ledger", required=True)
    lpt.add_argument("--state", required=True, choices=["pending_mount", "pending_kill"])
    lpt.add_argument("--purpose", required=True, choices=["initial_delay", "recurring_cron", "early_approved_stop", "followup_handoff"])
    lpt.add_argument("--target-phase", choices=["initial_delay", "recurring_cron"])
    lpt.add_argument("--target-poller-id")
    lpt.add_argument("--verify-receipt-json")
    lpt.set_defaults(func=cmd_ledger_begin_poller_transition)

    lcp = lsub.add_parser("commit-poller")
    lcp.add_argument("--ledger", required=True)
    lcp.add_argument("--action", required=True, choices=["mounted", "killed", "mount_not_found", "stage_a_skipped_approved", "failed"])
    lcp.add_argument("--poller-task-id")
    lcp.add_argument("--poller-phase", choices=["initial_delay", "recurring_cron"])
    lcp.add_argument("--max-iterations", type=int)
    lcp.add_argument("--bind-conditional-approved-stop", action="store_true")
    lcp.add_argument("--verify-receipt-json")
    lcp.set_defaults(func=cmd_ledger_commit_poller)

    lct = lsub.add_parser("check-tick")
    lct.add_argument("--ledger", required=True)
    lct.add_argument("--owner-conversation-id", required=True)
    lct.add_argument("--poller-task-id", required=True)
    lct.add_argument("--generation", required=True, type=int)
    lct.add_argument("--round", required=True, type=int)
    lct.add_argument("--expected-request-id", required=True)
    lct.add_argument("--poller-phase", required=True, choices=["initial_delay", "recurring_cron"])
    lct.set_defaults(func=cmd_ledger_check_tick)

    lrr = lsub.add_parser("record-receipt")
    lrr.add_argument("--ledger", required=True)
    lrr.add_argument("--verify-receipt-json", required=True)
    lrr.add_argument("--poll-id")
    lrr.add_argument("--observed-at")
    lrr.set_defaults(func=cmd_ledger_record_receipt)

    lbc = lsub.add_parser("begin-closure")
    lbc.add_argument("--ledger", required=True)
    lbc.add_argument("--closure-kind", default="approved_review", choices=["approved_review", "non_review_or_r5_p5"])
    lbc.add_argument("--notice-state", required=True, choices=["pending", "awaiting_authorization", "skipped_by_user", "not_applicable"])
    lbc.add_argument("--closure-request-id")
    lbc.add_argument("--closure-census-json")
    lbc.set_defaults(func=cmd_ledger_begin_closure)

    lcn = lsub.add_parser("record-closure-notice")
    lcn.add_argument("--ledger", required=True)
    lcn.add_argument("--state", required=True, choices=["pending", "awaiting_confirmation", "sent", "skipped_by_user", "unknown"])
    lcn.add_argument("--closure-request-id")
    lcn.add_argument("--verify-sent-json")
    lcn.set_defaults(func=cmd_ledger_record_closure_notice)

    lfc = lsub.add_parser("finalize-closure")
    lfc.add_argument("--ledger", required=True)
    lfc.set_defaults(func=cmd_ledger_finalize_closure)

    lbx = lsub.add_parser("begin-cancel")
    lbx.add_argument("--ledger", required=True)
    lbx.set_defaults(func=cmd_ledger_begin_cancel)

    lfx = lsub.add_parser("finalize-cancel")
    lfx.add_argument("--ledger", required=True)
    lfx.set_defaults(func=cmd_ledger_finalize_cancel)

    for writer in (lbs, lrs, lpt, lcp, lrr, lbc, lcn, lfc, lbx, lfx):
        writer.add_argument("--owner-conversation-id", help="Required on new shared (--ledger-root) ledgers")

    lsh = lsub.add_parser("show")
    lsh.add_argument("--ledger", required=True)
    lsh.set_defaults(func=cmd_ledger_show)

    # stats
    pst = sub.add_parser(
        "stats",
        help="Offline read-only anonymized dispatch statistics across ledgers and optional historical CSVs.",
    )
    pst.add_argument("--ledger", action="append", default=[])
    pst.add_argument("--csv", action="append", default=[])
    pst.add_argument("--out-csv")
    pst.add_argument("--cutoff-utc", help="Optional inclusive UTC ISO-8601 cutoff to freeze the event snapshot.")
    pst.set_defaults(func=cmd_stats)

    return p


def main() -> None:
    parser = build_parser()
    args = parser.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
