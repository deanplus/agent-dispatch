#!/usr/bin/env python3
"""Static cross-file consistency and byte-exact frozen-baseline checker for agent-dispatch."""

from __future__ import annotations

import hashlib
import re
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent

# Byte-exact SHA-256 baselines captured from main @ e37d16e1819d7cb4a274b2974a1e3ab4e3de942d
FROZEN_FILES: dict[str, str] = {
    "skills/agent-dispatch/references/agents/gemini-app.md": "90dfea6dd8f046d4965931b65e2fa3217c602453809e509e8875e514fe92d8ee",
    "skills/agent-dispatch/references/agents/grok.md": "303a457a4ad69f4396248a450479448e74e4c9c2b91b51cc82bc355438e5937d",
    "skills/agent-dispatch/references/agents/duet.md": "242babd5003b236cda5e237ccfefd882e6c0a829ddaaaba23a3386fe45baf445",
    "skills/agent-dispatch/references/agents/_template.md": "9a91da3c626e4a79e0ad6ec32cc40b35ab7404730180815cdd1634ac20b84100",
    "skills/agent-dispatch/assets/templates/envelope-email-plain.txt": "582aaf1261744bd02a9ddb17052f56a927058d7e9e1c8cb741592e154fe63ced",
    "skills/agent-dispatch/assets/templates/envelope-file-drop.md": "1bd5d26975438c0d468735e80b44c76f56c4b487ed87a5d1850aedeaee597864",
}

FROZEN_INBOUND_SECTIONS: dict[str, str] = {
    "header_through_1.1": "ea65180f9d7acf4ae4fdf7c90b3cc4b05f860b30e65608a203660a8e86e4ea14",
    "section_1": "6afa68930655580229a11d10fa33c76e29f378e3a4cea4b619fc2b124826dd01",
    "section_1_1": "a3a976fe52e94fc7d01b0be641a323bef4094eb02c4ac8d302a4aab3a9f716f5",
    "section_2": "2bab14de78a134417f58eecf6ea984ab152aa8dbd909c57494032571f64f8174",
    "section_3": "0b5c6de57c6d80f8f49f1b03016d1e195bfe910827430610a11b65ab7a37ddfa",
}

REQUIRED_NINE_FIELDS = (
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

REQUIRED_SEVEN_STAGES = (
    "local_write_state",
    "selftest_state",
    "remote_sync_state",
    "confirm_card_state",
    "next_round_sent_state",
    "listener_cleanup_state",
    "closure_notice_state",
)

RE_ABS_HOME = re.compile(r"(/Users/|/home/|[A-Za-z]:\\Users\\)")
RE_PRIVATE_GMAIL_ID = re.compile(r"\b1a2ac[a-f0-9]{11}\b|\b1a2ad[a-f0-9]{11}\b")
RE_MD_LINK = re.compile(r"\[[^\]]+\]\(([^)]+)\)")


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def check_all() -> list[str]:
    errors: list[str] = []

    # 1. Byte-exact SHA-256 verification of frozen files
    for rel, expected_sha in FROZEN_FILES.items():
        path = REPO_ROOT / rel
        if not path.is_file():
            errors.append(f"frozen file missing: {rel}")
            continue
        actual = sha256_bytes(path.read_bytes())
        if actual != expected_sha:
            errors.append(f"frozen file modified ({rel}): actual={actual} expected={expected_sha}")

    # 2. Byte-exact SHA-256 verification of frozen sections in inbound-triggers.md
    it_path = REPO_ROOT / "skills/agent-dispatch/references/inbound-triggers.md"
    it_text = it_path.read_text(encoding="utf-8")
    try:
        i_s1 = it_text.index("## 1. Unified Decision Table")
        i_s11 = it_text.index("## 1.1 Host-Neutral Shared Protocol Contract")
        i_s12 = it_text.index("## 1.2 Host-Neutral Initiator Review-Receipt Contract")
        i_s2 = it_text.index("## 2. OpenAI ChatGPT Dot Live Trigger Configuration")
        i_s3 = it_text.index("## 3. Google Gemini App Watcher Prompt Templates")
        actual_sections = {
            "header_through_1.1": it_text[:i_s12],
            "section_1": it_text[i_s1:i_s11],
            "section_1_1": it_text[i_s11:i_s12],
            "section_2": it_text[i_s2:i_s3],
            "section_3": it_text[i_s3:],
        }
        for name, expected_sha in FROZEN_INBOUND_SECTIONS.items():
            actual = sha256_bytes(actual_sections[name].encode("utf-8"))
            if actual != expected_sha:
                errors.append(
                    f"frozen inbound-triggers.md section {name!r} modified: actual={actual} expected={expected_sha}"
                )
    except ValueError as exc:
        errors.append(f"inbound-triggers.md missing expected section heading: {exc}")

    # 3. Exact skill file count matches README.md
    skill_dir = REPO_ROOT / "skills/agent-dispatch"
    skill_files = sorted(
        p.relative_to(REPO_ROOT).as_posix()
        for p in skill_dir.rglob("*")
        if p.is_file() and "__pycache__" not in p.parts
    )
    readme_text = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
    m_skill_count = re.search(r"`skills/agent-dispatch/` \((\d+) skill files\)", readme_text)
    if not m_skill_count:
        errors.append("README.md missing skill file count declaration")
    elif int(m_skill_count.group(1)) != len(skill_files):
        errors.append(
            f"README.md declares {m_skill_count.group(1)} skill files, but found {len(skill_files)}: {skill_files}"
        )

    m_stage1 = re.search(r"\((\d+) tracked repo files / (\d+) skill files", readme_text)
    if not m_stage1:
        errors.append("README.md Stage 1 missing tracked/skill file counts")
    else:
        if int(m_stage1.group(2)) != len(skill_files):
            errors.append(f"README.md Stage 1 skill count mismatch: {m_stage1.group(2)} != {len(skill_files)}")
        # Count non-gitignored repo files excluding .git and docs/
        proc = subprocess.run(
            ["git", "ls-files", "--cached", "--others", "--exclude-standard"],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode == 0:
            tracked_and_new = [line for line in proc.stdout.splitlines() if line.strip() and "__pycache__" not in line]
            if int(m_stage1.group(1)) != len(tracked_and_new):
                errors.append(
                    f"README.md Stage 1 tracked repo file count mismatch: {m_stage1.group(1)} != {len(tracked_and_new)} ({tracked_and_new})"
                )

    # 4. Relative Markdown links resolve on disk
    root_docs = [REPO_ROOT / name for name in ("README.md", "CHANGELOG.md", "todo.md")]
    for md_path in [*root_docs, *skill_dir.rglob("*.md")]:
        content = md_path.read_text(encoding="utf-8")
        for m in RE_MD_LINK.finditer(content):
            href = m.group(1).strip()
            if href.startswith(("http://", "https://", "#", "mailto:")):
                continue
            target_part = href.split("#", 1)[0]
            if not target_part:
                continue
            resolved = (md_path.parent / target_part).resolve()
            if not resolved.exists():
                errors.append(f"broken relative link in {md_path.relative_to(REPO_ROOT)}: {href}")

    # 5. All 9 header field names & 7 effect-stage names consistent across core docs
    for rel in (
        "skills/agent-dispatch/SKILL.md",
        "skills/agent-dispatch/references/inbound-triggers.md",
        "skills/agent-dispatch/references/agents/antigravity.md",
    ):
        txt = (REPO_ROOT / rel).read_text(encoding="utf-8")
        for field in REQUIRED_NINE_FIELDS:
            if field not in txt:
                errors.append(f"{rel} missing protocol field {field!r}")

    for rel in (
        "skills/agent-dispatch/references/inbound-triggers.md",
        "skills/agent-dispatch/references/agents/antigravity.md",
    ):
        txt = (REPO_ROOT / rel).read_text(encoding="utf-8")
        for stage in REQUIRED_SEVEN_STAGES:
            if stage not in txt:
                errors.append(f"{rel} missing 7-stage field {stage!r}")

    # 6. Zero leaked absolute home paths in docs/scripts/tests & zero private real Gmail IDs in any repo file
    for scan_path in [
        *root_docs,
        *skill_dir.rglob("*.md"),
        *skill_dir.rglob("*.txt"),
        *skill_dir.rglob("*.mts"),
        *skill_dir.rglob("*.mjs"),
        *(REPO_ROOT / "tests").rglob("*.mts"),
        *(REPO_ROOT / "tests").rglob("*.mjs"),
    ]:
        if not scan_path.is_file() or "__pycache__" in scan_path.parts:
            continue
        txt = scan_path.read_text(encoding="utf-8")
        if RE_ABS_HOME.search(txt):
            errors.append(f"absolute home path leaked in {scan_path.relative_to(REPO_ROOT)}")

    for code_or_doc in [
        *root_docs,
        *skill_dir.rglob("*"),
        *(REPO_ROOT / "tests").rglob("*.py"),
        *(REPO_ROOT / "tests").rglob("*.mts"),
        *(REPO_ROOT / "tests").rglob("*.mjs"),
        *(REPO_ROOT / "scripts").rglob("*.py"),
    ]:
        if not code_or_doc.is_file() or "__pycache__" in code_or_doc.parts:
            continue
        if code_or_doc.resolve() == Path(__file__).resolve():
            continue
        txt = code_or_doc.read_text(encoding="utf-8")
        if RE_PRIVATE_GMAIL_ID.search(txt):
            errors.append(f"private Gmail message ID leaked in {code_or_doc.relative_to(REPO_ROOT)}")

    # 7. Honest verification-status consistency between antigravity.md and README.md
    agy_text = (REPO_ROOT / "skills/agent-dispatch/references/agents/antigravity.md").read_text(encoding="utf-8")
    if "multi-round `mode: followup`, `closure-notice` from `antigravity`" in agy_text and "remain pending" in agy_text:
        errors.append("antigravity.md still marks legacy followup/closure-notice as pending")
    for required_pending in ("two-stage", "AGY_UNATTENDED", "F1–F9"):
        if required_pending not in agy_text:
            errors.append(f"antigravity.md missing honest pending boundary note: {required_pending}")
        if required_pending not in readme_text:
            errors.append(f"README.md missing honest pending boundary note: {required_pending}")

    return errors


def main() -> None:
    errs = check_all()
    if errs:
        print("CHECK_DOCS_FAILED:")
        for e in errs:
            print(f"  - {e}")
        sys.exit(1)
    print(
        f"CHECK_DOCS_OK: {len(FROZEN_FILES)} frozen files + {len(FROZEN_INBOUND_SECTIONS)} frozen sections verified byte-exact."
    )


if __name__ == "__main__":
    main()
