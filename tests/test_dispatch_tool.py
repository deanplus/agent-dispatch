"""Unit tests for skills/agent-dispatch/scripts/dispatch_tool.py.

All fixtures are 100% synthetic (zero private Gmail message IDs or personal secrets).

Scope boundary:
- Covered here (CLI scope): F1-F5, F7 (ledger mode=followup unique match & round-5 cap), F8 (Gate C 5-way & bound
  sent evidence), RFC 5322 From/To, RFC 8601 topmost mx.google.com auth, MIME ancestor attachment/rfc822 inheritance,
  strict base64url/UTF-8, 1-to-1 search-ID census reconciliation, B1 pre-auth, B3 task_kind/auth/census separation,
  B4 poller_transition & 6-field stale-tick guard, B5 closure ordering & independent cancel_task.
- Out of CLI scope (host-runtime acceptance): F6 live outbound receipt interruption when Antigravity serves inbound
  kind: request, and F9 out-of-bounds local filesystem traversal.
"""

from __future__ import annotations

import base64
import hashlib
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
TOOL = REPO_ROOT / "skills/agent-dispatch/scripts/dispatch_tool.py"

OWNER_EMAIL = "owner@example.com"
PEER_EMAIL = "reviewer@dotmail.com"
TASK_SLUG = "demo_review_task"
REQ1 = "demo_r1_a1b2c3"
REQ2 = "demo_r2_d4e5f6"
CLOSE_REQ = "demo_close_99aa88"
CONV_ID = "conv-synthetic-0001"


def b64url(text: str) -> str:
    return base64.urlsafe_b64encode(text.encode("utf-8")).decode("ascii").rstrip("=")


def make_request_body(
    *,
    slug: str = TASK_SLUG,
    request_id: str = REQ1,
    from_agent: str = "antigravity",
    to_agent: str = "dot",
    mode: str = "new",
    reply_policy: str = "reply-once",
    prose: str = "Review Target: ~/projects/demo/spec.md\nOutput Requirements: Return receipt.",
) -> str:
    return (
        f"protocol: agent-dispatch/v1\n"
        f"kind: request\n"
        f"task_slug: {slug}\n"
        f"request_id: {request_id}\n"
        f"in_reply_to: none\n"
        f"from: {from_agent}\n"
        f"to: {to_agent}\n"
        f"mode: {mode}\n"
        f"reply_policy: {reply_policy}\n\n"
        f"{prose}\n"
    )


def make_receipt_body(
    *,
    slug: str = TASK_SLUG,
    request_id: str = "demo_r1_a1b2c3_receipt",
    in_reply_to: str = REQ1,
    from_agent: str = "dot",
    to_agent: str = "antigravity",
    mode: str = "new",
    reply_policy: str = "no-reply",
    verdict_line: str = "review_verdict: approved",
    prose: str = "1. Must-Fix Issues\nNone.\n2. Suggested Improvements\nNone.\n3. Verified Clean\nAll checks passed.",
) -> str:
    body_tail = f"{verdict_line}\n\n{prose}\n" if verdict_line else f"{prose}\n"
    return (
        f"protocol: agent-dispatch/v1\n"
        f"kind: receipt\n"
        f"task_slug: {slug}\n"
        f"request_id: {request_id}\n"
        f"in_reply_to: {in_reply_to}\n"
        f"from: {from_agent}\n"
        f"to: {to_agent}\n"
        f"mode: {mode}\n"
        f"reply_policy: {reply_policy}\n\n"
        f"{body_tail}"
    )


def make_sent_gmail_json(
    msg_id: str,
    subject: str,
    body_text: str,
    *,
    from_hdr: str = f"Owner <{OWNER_EMAIL}>",
    to_hdr: str = PEER_EMAIL,
    labels: list[str] | None = None,
    multipart: bool = False,
) -> dict:
    hdrs = [
        {"name": "From", "value": from_hdr},
        {"name": "To", "value": to_hdr},
        {"name": "Subject", "value": subject},
        {"name": "Content-Type", "value": "text/plain; charset=utf-8"},
    ]
    if multipart:
        payload = {
            "mimeType": "multipart/alternative",
            "headers": hdrs,
            "parts": [
                {"mimeType": "text/plain", "body": {"data": b64url(body_text)}},
                {"mimeType": "text/html", "body": {"data": b64url("<p>html</p>")}},
            ],
        }
    else:
        payload = {
            "mimeType": "text/plain",
            "headers": hdrs,
            "body": {"data": b64url(body_text)},
        }
    return {
        "id": msg_id,
        "threadId": msg_id,
        "labelIds": ["SENT"] if labels is None else labels,
        "payload": payload,
    }


def make_receipt_gmail_json(
    msg_id: str,
    subject: str,
    body_text: str,
    *,
    from_hdr: str = f"Dot <{PEER_EMAIL}>",
    extra_from_hdr: str | None = None,
    auth_results: list[str] | None = None,
    labels: list[str] | None = None,
    crlf: bool = True,
    extra_parts: list[dict] | None = None,
    raw_plain_b64: str | None = None,
) -> dict:
    if auth_results is None:
        auth_results = [
            "mx.google.com; "
            "dkim=pass header.i=@dotmail.com header.s=cf-bounce header.b=SYNTH1; "
            "dkim=pass header.i=@cloudflare-smtp.com header.s=cf2024 header.b=SYNTH2; "
            "spf=pass (google.com: domain of bounce@cf-bounce.dotmail.com designates 198.51.100.1 as permitted sender) "
            "smtp.mailfrom=bounce@cf-bounce.dotmail.com; "
            "dmarc=pass (p=REJECT sp=REJECT dis=NONE) header.from=dotmail.com"
        ]
    hdrs = [{"name": "Authentication-Results", "value": v} for v in auth_results]
    hdrs.extend(
        [
            {"name": "From", "value": from_hdr},
            {"name": "To", "value": OWNER_EMAIL},
            {"name": "Subject", "value": subject},
        ]
    )
    if extra_from_hdr is not None:
        hdrs.append({"name": "From", "value": extra_from_hdr})

    wire_body = body_text.replace("\n", "\r\n") if crlf else body_text
    plain_data = raw_plain_b64 if raw_plain_b64 is not None else b64url(wire_body)
    parts: list[dict] = [
        {
            "partId": "0",
            "mimeType": "text/plain",
            "headers": [{"name": "Content-Type", "value": "text/plain; charset=utf-8"}],
            "body": {"data": plain_data},
        },
        {
            "partId": "1",
            "mimeType": "text/html",
            "headers": [{"name": "Content-Type", "value": "text/html; charset=utf-8"}],
            "body": {"data": b64url("<div>html mirror</div>")},
        },
    ]
    if extra_parts:
        parts.extend(extra_parts)
    return {
        "id": msg_id,
        "threadId": msg_id,
        "labelIds": ["INBOX", "UNREAD"] if labels is None else labels,
        "payload": {
            "mimeType": "multipart/alternative",
            "headers": hdrs,
            "parts": parts,
        },
    }


class DispatchToolTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def write_json(self, name: str, obj: object) -> str:
        p = self.root / name
        p.write_text(json.dumps(obj, indent=2), encoding="utf-8")
        return str(p)

    def write_text(self, name: str, text: str) -> str:
        p = self.root / name
        p.write_text(text, encoding="utf-8")
        return str(p)

    def run_cli(self, *args: str) -> tuple[int, dict]:
        proc = subprocess.run(
            [sys.executable, str(TOOL), *args],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertTrue(proc.stdout.strip(), f"empty stdout; stderr={proc.stderr}")
        return proc.returncode, json.loads(proc.stdout)

    def init_and_send_r1(
        self,
        *,
        ledger_name: str = "ledger.json",
        task_kind: str = "review",
        review_mode: str | None = None,
        opt_in: bool = False,
        enable_cond_stop: bool = True,
        mount_poller: bool = True,
    ) -> tuple[str, str, str]:
        ledger = str(self.root / ledger_name)
        init_args = [
            "ledger",
            "init",
            "--ledger",
            ledger,
            "--task-slug",
            TASK_SLUG,
            "--task-kind",
            task_kind,
            "--owner-conversation-id",
            CONV_ID,
            "--peer-agent-id",
            "dot",
            "--peer-email",
            PEER_EMAIL,
            "--owner-email",
            OWNER_EMAIL,
            "--dispatch-date-minus-1d",
            "2026/12/24",
        ]
        if review_mode is not None:
            init_args.extend(["--review-mode", review_mode])
        if opt_in:
            init_args.append("--source-verified-opt-in")
        if enable_cond_stop:
            init_args.append("--enable-conditional-approved-poller-stop")
        rc, out = self.run_cli(*init_args)
        self.assertEqual(rc, 0, out)

        rc, out = self.run_cli(
            "ledger", "begin-send", "--ledger", ledger, "--request-id", REQ1, "--mode", "new", "--reply-policy", "reply-once"
        )
        self.assertEqual(rc, 0, out)

        subj = f"[DISPATCH][{TASK_SLUG}] Round 1 review"
        body = make_request_body()
        sent_path = self.write_json("sent_r1.json", make_sent_gmail_json("msg_sent_r1", subj, body))
        rc, vs = self.run_cli(
            "verify-sent",
            "--gmail-json",
            sent_path,
            "--expected-from-email",
            OWNER_EMAIL,
            "--expected-to-email",
            PEER_EMAIL,
            "--expected-subject",
            subj,
            "--expected-task-slug",
            TASK_SLUG,
            "--expected-request-id",
            REQ1,
            "--expected-from",
            "antigravity",
            "--expected-to",
            "dot",
            "--expected-mode",
            "new",
            "--expected-reply-policy",
            "reply-once",
            "--expected-body-sha256",
            hashlib.sha256(body.encode("utf-8")).hexdigest(),
        )
        self.assertEqual(rc, 0, vs)
        vs_path = self.write_json("vs_r1.json", vs)
        rc, out = self.run_cli("ledger", "record-send", "--ledger", ledger, "--verify-sent-json", vs_path)
        self.assertEqual(rc, 0, out)

        if mount_poller:
            rc, out = self.run_cli(
                "ledger", "begin-poller-transition", "--ledger", ledger, "--state", "pending_mount", "--purpose", "initial_delay"
            )
            self.assertEqual(rc, 0, out)
            rc, out = self.run_cli(
                "ledger",
                "commit-poller",
                "--ledger",
                ledger,
                "--action",
                "mounted",
                "--poller-task-id",
                "task-stage-a-1",
                "--poller-phase",
                "initial_delay",
            )
            self.assertEqual(rc, 0, out)
        return ledger, sent_path, subj

    # ------------------------------------------------------------------
    # 1. lint-envelope (F1, F3, formatting, path-leak, Grok <=20 cap)
    # ------------------------------------------------------------------

    def test_manual_codex_directions_and_permissions(self) -> None:
        subject = f"[DISPATCH][{TASK_SLUG}] Review"
        for src, dst, kind, expected in [
            ("codex", "dot", "request", 0), ("dot", "codex", "receipt", 0),
            ("dot", "codex", "request", 2), ("codex", "dot", "receipt", 2),
            ("codex", "gemini_app", "request", 2), ("other", "codex", "receipt", 2),
        ]:
            receipt = kind == "receipt"
            body = (make_receipt_body if receipt else make_request_body)(from_agent=src, to_agent=dst)
            rc, result = self.run_cli("lint-envelope", "--body-file", self.write_text("check.txt", body),
                                      "--subject", subject + (" [receipt]" if receipt else ""))
            self.assertEqual(rc, expected, result)
            if expected == 0:
                self.assertFalse(result["warnings"])

        args = ["ledger", "init", "--ledger-root", str(self.root / "mail"), "--task-slug", TASK_SLUG,
                "--task-kind", "review", "--local-agent-id", "codex", "--peer-agent-id", "dot",
                "--peer-email", PEER_EMAIL, "--owner-email", OWNER_EMAIL, "--dispatch-date-minus-1d", "2026/12/24",
                "--owner-conversation-id"]
        for opts in ([" "], [" padded"], [CONV_ID, "--source-verified-opt-in"],
                     [CONV_ID, "--review-mode", "auto-revise"], [CONV_ID, "--enable-conditional-approved-poller-stop"]):
            self.assertEqual(self.run_cli(*args, *opts)[0], 2)
        rc, res = self.run_cli(*args, CONV_ID)
        self.assertEqual(rc, 0, res)
        rc, error = self.run_cli("ledger", "begin-poller-transition", "--ledger", res["ledger_path"],
                                 "--owner-conversation-id", CONV_ID, "--state", "pending_mount", "--purpose", "initial_delay")
        self.assertEqual(rc, 2)
        self.assertIn("manual codex dispatch cannot mount a poller", error["errors"])

    def test_shared_owner_transition_conflict_and_cleanup(self) -> None:
        # Seed a real SENT and Stage A, then exercise the shared mutation contract.
        ledger, _, subject = self.init_and_send_r1()
        state = json.loads(Path(ledger).read_text())
        state["require_owner_check"] = True
        path = Path(self.write_json("shared.json", state))

        def mutate(cmd, *args, expected=0):
            rc, out = self.run_cli("ledger", cmd, "--ledger", str(path), "--owner-conversation-id", CONV_ID, *args)
            self.assertEqual(rc, expected, out)
            return out

        def scan(*ids, closure=False):
            args = ["verify-receipt", "--ledger", str(path), "--peer-email", PEER_EMAIL, "--search-max", "50",
                    "--search-json", self.write_json("ids.json", [{"id": i} for i in ids])]
            for mid in ids:
                msg = make_receipt_gmail_json(mid, subject + " [receipt]", make_receipt_body())
                args.extend(["--gmail-json", self.write_json(mid + ".json", msg)])
            rc, result = self.run_cli(*args, *(["--closure-census"] if closure else []))
            self.assertEqual(rc, 2 if len(ids) > 1 else 0, result)
            return self.write_json("scan_" + str(len(ids)) + ("_closure" if closure else "") + ".json", result)

        original = path.read_bytes()
        for cmd, opts in [
            ("begin-send", ["--request-id", REQ2, "--reply-policy", "reply-once", "--mode", "followup"]),
            ("record-send", ["--verify-sent-json", "absent"]),
            ("begin-poller-transition", ["--state", "pending_mount", "--purpose", "recurring_cron"]),
            ("commit-poller", ["--action", "failed"]), ("record-receipt", ["--verify-receipt-json", "absent"]),
            ("begin-closure", ["--notice-state", "skipped_by_user"]), ("record-closure-notice", ["--state", "pending"]),
            ("finalize-closure", []), ("begin-cancel", []), ("finalize-cancel", []),
        ]:
            for owner in ([], ["--owner-conversation-id", "general"]):
                rc, result = self.run_cli("ledger", cmd, "--ledger", str(path), *opts, *owner)
                self.assertEqual((rc, result.get("error_code")), (2, "owner_mismatch"), result)
                self.assertEqual(path.read_bytes(), original)

        mutate("begin-poller-transition", "--state", "pending_mount", "--purpose", "recurring_cron")
        stale = scan("first")
        mutate("record-receipt", "--verify-receipt-json", stale, expected=2)
        mutate("commit-poller", "--action", "mount_not_found")
        mutate("record-receipt", "--verify-receipt-json", stale, expected=2)
        clean = scan("first")
        for trust, auth in [("source_verified", True), ("other", False), ("correlated_only", 1)]:
            data = json.loads(Path(clean).read_text())
            for item in [data["sole_receipt"], *data["messages"]]:
                item.update(source_trust=trust, transport_auth_passed=auth)
            mutate("record-receipt", "--verify-receipt-json", self.write_json("upgrade.json", data), expected=2)
        recorded = mutate("record-receipt", "--verify-receipt-json", clean, "--poll-id", "hit")
        self.assertTrue(recorded["newly_accepted"])
        self.assertIsNone(recorded["receipt"]["first_observed_at_utc"])
        self.assertEqual(recorded["receipt"]["empty_poll_count"], 0)
        empty = mutate("record-receipt", "--verify-receipt-json", scan(), "--poll-id", "empty")
        self.assertFalse(empty["newly_accepted"])
        self.assertEqual(empty["receipt"]["empty_poll_count"], 1)
        mutate("begin-closure", "--notice-state", "skipped_by_user", "--closure-census-json", scan("first", closure=True))
        mutate("record-receipt", "--verify-receipt-json", clean, expected=2)
        late = scan("first", "second")
        mutate("commit-poller", "--action", "killed")
        mutate("record-receipt", "--verify-receipt-json", late, expected=2)
        conflict = mutate("record-receipt", "--verify-receipt-json", scan("first", "second"))
        self.assertTrue(conflict["has_conflict"])
        self.assertFalse(conflict["newly_accepted"])
        mutate("finalize-closure", expected=2)
        mutate("begin-cancel")
        self.assertTrue(mutate("finalize-cancel")["has_conflict_preserved"])
        self.assertEqual(json.loads(Path(ledger).read_text())["task_state"], "active")

    def test_lint_envelope_positive_and_negative(self) -> None:
        subj = f"[DISPATCH][{TASK_SLUG}] Plan review"
        ok_body = self.write_text("ok_req.txt", make_request_body())
        rc, out = self.run_cli("lint-envelope", "--body-file", ok_body, "--subject", subj, "--target-peer", "dot")
        self.assertEqual(rc, 0, out)
        self.assertTrue(out["ok"])

        # F1: hyphen in task_slug
        bad_slug = self.write_text("bad_slug.txt", make_request_body(slug="bad-slug"))
        rc, out = self.run_cli("lint-envelope", "--body-file", bad_slug, "--subject", "[DISPATCH][bad-slug] X")
        self.assertEqual(rc, 2)

        # F1: mid-subject [DISPATCH] and trailing [receipt] on request
        rc, out = self.run_cli("lint-envelope", "--body-file", ok_body, "--subject", f"Re: [DISPATCH][{TASK_SLUG}] X")
        self.assertEqual(rc, 2)
        rc, out = self.run_cli("lint-envelope", "--body-file", ok_body, "--subject", f"[DISPATCH][{TASK_SLUG}] X [receipt]")
        self.assertEqual(rc, 2)

        # Path leak & decorative Markdown & embedded control header
        for label, prose in [
            ("abs_home", "File: /Users/alice/projects/demo.md"),
            ("bold", "Check **important** section"),
            ("fenced", "```python\nprint(1)\n```"),
            ("heading", "# Heading not allowed"),
            ("dup_hdr", "protocol: agent-dispatch/v1"),
        ]:
            fp = self.write_text(f"bad_{label}.txt", make_request_body(prose=prose))
            rc, out = self.run_cli("lint-envelope", "--body-file", fp, "--subject", subj)
            self.assertEqual(rc, 2, f"expected lint failure for {label}: {out}")

        # Grok <= 20 char request_id cap
        long_grok = self.write_text("long_grok.txt", make_request_body(to_agent="grok", request_id="grok_long_request_id_a1b2c3"))
        rc, out = self.run_cli("lint-envelope", "--body-file", long_grok, "--subject", subj)
        self.assertEqual(rc, 2)
        short_grok = self.write_text("short_grok.txt", make_request_body(to_agent="grok", request_id="grok_r1_a1b2c3"))
        rc, out = self.run_cli("lint-envelope", "--body-file", short_grok, "--subject", subj)
        self.assertEqual(rc, 0, out)

        # Verdict on line 2 rejected when --require-verdict is set
        bad_v = self.write_text("bad_v.txt", make_receipt_body(verdict_line="Summary first\nreview_verdict: approved"))
        rc, out = self.run_cli(
            "lint-envelope",
            "--body-file",
            bad_v,
            "--subject",
            f"[DISPATCH][{TASK_SLUG}] Done [receipt]",
            "--require-verdict",
        )
        self.assertEqual(rc, 2)

    # ------------------------------------------------------------------
    # 2. verify-sent negative gates
    # ------------------------------------------------------------------

    def test_verify_sent_rejects_missing_sent_multipart_and_spoofed_from(self) -> None:
        subj = f"[DISPATCH][{TASK_SLUG}] Round 1"
        body = make_request_body()
        for label, kwargs in [
            ("no_sent_label", {"labels": ["DRAFT"]}),
            ("multipart", {"multipart": True}),
            ("multi_from", {"from_hdr": f"{OWNER_EMAIL}, other@example.com"}),
            ("group_from", {"from_hdr": f"Team: {OWNER_EMAIL};"}),
        ]:
            fp = self.write_json(f"sent_{label}.json", make_sent_gmail_json("m1", subj, body, **kwargs))
            rc, out = self.run_cli(
                "verify-sent",
                "--gmail-json",
                fp,
                "--expected-from-email",
                OWNER_EMAIL,
                "--expected-to-email",
                PEER_EMAIL,
                "--expected-subject",
                subj,
                "--expected-task-slug",
                TASK_SLUG,
                "--expected-request-id",
                REQ1,
                "--expected-from",
                "antigravity",
                "--expected-to",
                "dot",
                "--expected-mode",
                "new",
                "--expected-reply-policy",
                "reply-once",
            )
            self.assertEqual(rc, 2, f"expected verify-sent failure for {label}: {out}")

    # ------------------------------------------------------------------
    # 3. Auth, RFC 5322 From, MIME ancestor inheritance & base64url (F2/F3/F8)
    # ------------------------------------------------------------------

    def test_auth_from_mime_and_base64_gates(self) -> None:
        ledger, _, _ = self.init_and_send_r1(opt_in=True)
        r_subj = f"[DISPATCH][{TASK_SLUG}] Round 1 review [receipt]"
        r_body = make_receipt_body()
        search_path = self.write_json("search1.json", [{"id": "rcpt_1", "threadId": "rcpt_1"}])

        # Positive opt-in source_verified
        good_p = self.write_json("good.json", make_receipt_gmail_json("rcpt_1", r_subj, r_body))
        rc, out = self.run_cli(
            "verify-receipt",
            "--ledger",
            ledger,
            "--peer-email",
            PEER_EMAIL,
            "--search-json",
            search_path,
            "--search-max",
            "50",
            "--gmail-json",
            good_p,
        )
        self.assertEqual(rc, 0, out)
        self.assertEqual(out["sole_receipt"]["source_trust"], "source_verified")
        self.assertTrue(out["early_poller_stop_eligible"])

        # Lower-only mx.google.com header ignored -> transport_auth_passed False, stays correlated_only
        lower_auth = self.write_json(
            "lower_auth.json",
            make_receipt_gmail_json(
                "rcpt_1",
                r_subj,
                r_body,
                auth_results=[
                    "attacker.example; dkim=pass header.i=@dotmail.com; dmarc=pass header.from=dotmail.com",
                    "mx.google.com; dkim=pass header.i=@dotmail.com; dmarc=pass header.from=dotmail.com",
                ],
            ),
        )
        rc, out = self.run_cli(
            "verify-receipt",
            "--ledger",
            ledger,
            "--peer-email",
            PEER_EMAIL,
            "--search-json",
            search_path,
            "--search-max",
            "50",
            "--gmail-json",
            lower_auth,
        )
        self.assertEqual(rc, 0, out)
        self.assertFalse(out["sole_receipt"]["transport_auth_passed"])
        self.assertEqual(out["sole_receipt"]["source_trust"], "correlated_only")
        self.assertFalse(out["early_poller_stop_eligible"])

        # Misaligned subdomain / conflicting dkim=fail / domainless dkim=fail / dmarc=fail
        for label, ah in [
            ("subdom", "mx.google.com; dkim=pass header.i=@sub.dotmail.com; dmarc=pass header.from=dotmail.com"),
            (
                "dkim_conflict",
                "mx.google.com; dkim=pass header.i=@dotmail.com; dkim=fail header.i=@dotmail.com; dmarc=pass header.from=dotmail.com",
            ),
            (
                "dkim_domainless_fail",
                "mx.google.com; dkim=pass header.i=@dotmail.com; dkim=fail; dmarc=pass header.from=dotmail.com",
            ),
            ("dmarc_fail", "mx.google.com; dkim=pass header.i=@dotmail.com; dmarc=fail header.from=dotmail.com"),
        ]:
            fp = self.write_json(f"auth_{label}.json", make_receipt_gmail_json("rcpt_1", r_subj, r_body, auth_results=[ah]))
            rc, out = self.run_cli(
                "verify-receipt",
                "--ledger",
                ledger,
                "--peer-email",
                PEER_EMAIL,
                "--search-json",
                search_path,
                "--search-max",
                "50",
                "--gmail-json",
                fp,
            )
            self.assertEqual(rc, 0, out)
            self.assertFalse(out["sole_receipt"]["transport_auth_passed"], label)
            self.assertEqual(out["sole_receipt"]["source_trust"], "correlated_only", label)

        # Admission rejections: SPAM, TRASH, multi-From, duplicate From header, group From, wrong to
        for label, kwargs, custom_body in [
            ("spam", {"labels": ["INBOX", "SPAM"]}, r_body),
            ("trash", {"labels": ["TRASH"]}, r_body),
            ("multi_from", {"from_hdr": f"{PEER_EMAIL}, evil@example.com"}, r_body),
            ("dup_from", {"extra_from_hdr": PEER_EMAIL}, r_body),
            ("group_from", {"from_hdr": f"Bots: {PEER_EMAIL};"}, r_body),
            ("wrong_to", {}, make_receipt_body(to_agent="gemini_app")),
            ("bad_b64", {"raw_plain_b64": "not+valid/b64url!"}, r_body),
            ("bad_utf8", {"raw_plain_b64": base64.urlsafe_b64encode(b"\xff\xfe\xfd").decode("ascii")}, r_body),
        ]:
            fp = self.write_json(f"rej_{label}.json", make_receipt_gmail_json("rcpt_1", r_subj, custom_body, **kwargs))
            rc, out = self.run_cli(
                "verify-receipt",
                "--ledger",
                ledger,
                "--peer-email",
                PEER_EMAIL,
                "--search-json",
                search_path,
                "--search-max",
                "50",
                "--gmail-json",
                fp,
            )
            self.assertEqual(out["dedup_status"], "none", f"expected rejected for {label}: {out}")
            self.assertFalse(out["early_poller_stop_eligible"], label)

        # MIME ancestor inheritance: nested text/plain inside attachment or message/rfc822 is ignored;
        # second inline text/plain is rejected!
        att_nested = {
            "mimeType": "multipart/mixed",
            "headers": [{"name": "Content-Disposition", "value": "attachment; filename=wrapped.eml"}],
            "parts": [{"mimeType": "text/plain", "body": {"data": b64url("attachment text")}}],
        }
        rfc822_nested = {
            "mimeType": "message/rfc822",
            "parts": [{"mimeType": "text/plain", "body": {"data": b64url("forwarded text")}}],
        }
        ok_with_excluded = self.write_json(
            "mime_ok_excl.json",
            make_receipt_gmail_json("rcpt_1", r_subj, r_body, extra_parts=[att_nested, rfc822_nested]),
        )
        rc, out = self.run_cli(
            "verify-receipt",
            "--ledger",
            ledger,
            "--peer-email",
            PEER_EMAIL,
            "--search-json",
            search_path,
            "--search-max",
            "50",
            "--gmail-json",
            ok_with_excluded,
        )
        self.assertEqual(rc, 0, out)
        self.assertEqual(out["dedup_status"], "new")

        double_inline = self.write_json(
            "mime_double.json",
            make_receipt_gmail_json(
                "rcpt_1",
                r_subj,
                r_body,
                extra_parts=[{"mimeType": "text/plain", "body": {"data": b64url("second inline plain")}}],
            ),
        )
        rc, out = self.run_cli(
            "verify-receipt",
            "--ledger",
            ledger,
            "--peer-email",
            PEER_EMAIL,
            "--search-json",
            search_path,
            "--search-max",
            "50",
            "--gmail-json",
            double_inline,
        )
        self.assertEqual(out["dedup_status"], "none")
        self.assertFalse(out["early_poller_stop_eligible"])

    # ------------------------------------------------------------------
    # 4. B2 1-to-1 Search Census, Truncation, Extra/Contradictory GET, Gate C
    # ------------------------------------------------------------------

    def test_b2_census_reconciliation_and_gate_c_evidence(self) -> None:
        ledger, _, _ = self.init_and_send_r1()
        r_subj = f"[DISPATCH][{TASK_SLUG}] Round 1 review [receipt]"
        r_body = make_receipt_body()
        m1 = self.write_json("m1.json", make_receipt_gmail_json("rcpt_1", r_subj, r_body))

        # Single-message debug (no --search-json) -> uncertain, NOT clean, cannot be accepted by ledger record-receipt
        rc, dbg = self.run_cli("verify-receipt", "--ledger", ledger, "--peer-email", PEER_EMAIL, "--gmail-json", m1)
        self.assertEqual(rc, 0, dbg)
        self.assertEqual(dbg["census_status"], "uncertain")
        self.assertFalse(dbg["early_poller_stop_eligible"])
        dbg_path = self.write_json("dbg.json", dbg)
        rc, rr = self.run_cli("ledger", "record-receipt", "--ledger", ledger, "--verify-receipt-json", dbg_path)
        self.assertEqual(rc, 2, rr)

        # Omitted --search-max -> uncertain
        s1 = self.write_json("s1.json", [{"id": "rcpt_1", "threadId": "rcpt_1"}])
        rc, out = self.run_cli(
            "verify-receipt", "--ledger", ledger, "--peer-email", PEER_EMAIL, "--search-json", s1, "--gmail-json", m1
        )
        self.assertEqual(rc, 2)
        self.assertEqual(out["census_status"], "uncertain")
        self.assertIn("missing_or_invalid_search_max", out["census_reasons"])

        # Truncated search (len == search_max) -> uncertain, NOT permanent conflict
        rc, out = self.run_cli(
            "verify-receipt",
            "--ledger",
            ledger,
            "--peer-email",
            PEER_EMAIL,
            "--search-json",
            s1,
            "--search-max",
            "1",
            "--gmail-json",
            m1,
        )
        self.assertEqual(rc, 2)
        self.assertEqual(out["census_status"], "uncertain")
        self.assertNotEqual(out["dedup_status"], "conflict")

        # Search returned 2 IDs, only 1 GET passed -> uncertain
        s2 = self.write_json("s2.json", [{"id": "rcpt_1", "threadId": "rcpt_1"}, {"id": "rcpt_2", "threadId": "rcpt_2"}])
        rc, out = self.run_cli(
            "verify-receipt",
            "--ledger",
            ledger,
            "--peer-email",
            PEER_EMAIL,
            "--search-json",
            s2,
            "--search-max",
            "50",
            "--gmail-json",
            m1,
        )
        self.assertEqual(rc, 2)
        self.assertEqual(out["census_status"], "uncertain")
        self.assertTrue(any("missing_search_ids_not_fetched" in r for r in out["census_reasons"]))

        # Extra GET ID absent from --search-json -> uncertain
        m_extra = self.write_json("m_extra.json", make_receipt_gmail_json("rcpt_extra", r_subj, r_body))
        rc, out = self.run_cli(
            "verify-receipt",
            "--ledger",
            ledger,
            "--peer-email",
            PEER_EMAIL,
            "--search-json",
            s1,
            "--search-max",
            "50",
            "--gmail-json",
            m1,
            "--gmail-json",
            m_extra,
        )
        self.assertEqual(rc, 2)
        self.assertEqual(out["census_status"], "uncertain")
        self.assertTrue(any("extra_gmail_json_not_in_search" in r for r in out["census_reasons"]))

        # Contradictory duplicate GET ID -> uncertain + error
        m1_alt = self.write_json("m1_alt.json", make_receipt_gmail_json("rcpt_1", r_subj, make_receipt_body(prose="Altered.")))
        rc, out = self.run_cli(
            "verify-receipt",
            "--ledger",
            ledger,
            "--peer-email",
            PEER_EMAIL,
            "--search-json",
            s1,
            "--search-max",
            "50",
            "--gmail-json",
            m1,
            "--gmail-json",
            m1_alt,
        )
        self.assertEqual(rc, 2)
        self.assertEqual(out["census_status"], "uncertain")
        self.assertTrue(any("contradictory_duplicate_gmail_json" in r for r in out["census_reasons"]))

        # --failed-fetch-id -> uncertain
        rc, out = self.run_cli(
            "verify-receipt",
            "--ledger",
            ledger,
            "--peer-email",
            PEER_EMAIL,
            "--search-json",
            s1,
            "--search-max",
            "50",
            "--gmail-json",
            m1,
            "--failed-fetch-id",
            "rcpt_999",
        )
        self.assertEqual(rc, 2)
        self.assertEqual(out["census_status"], "uncertain")

        # Tampered ledger sent evidence (bare boolean without bound headers/digest) rejected (Gate C / F8)
        tampered = json.loads(Path(ledger).read_text(encoding="utf-8"))
        tampered["sent_requests"][REQ1] = {"verified_sent": True}
        t_path = self.write_json("tampered_ledger.json", tampered)
        rc, out = self.run_cli(
            "verify-receipt",
            "--ledger",
            t_path,
            "--peer-email",
            PEER_EMAIL,
            "--search-json",
            s1,
            "--search-max",
            "50",
            "--gmail-json",
            m1,
        )
        self.assertEqual(rc, 2)
        self.assertFalse(out["ok"])
        self.assertFalse(out["early_poller_stop_eligible"])

    # ------------------------------------------------------------------
    # 5. B1 & B3: task_kind, pre-auth, non-fabricating A->B rebind, auth-failing competitor
    # ------------------------------------------------------------------

    def test_b1_b3_separation_and_auth_failing_competitor(self) -> None:
        r_subj = f"[DISPATCH][{TASK_SLUG}] Round 1 review [receipt]"
        r_body = make_receipt_body()
        s1 = self.write_json("s1.json", [{"id": "rcpt_1", "threadId": "rcpt_1"}])
        m1 = self.write_json("m1.json", make_receipt_gmail_json("rcpt_1", r_subj, r_body))

        # (a) non_review task NEVER qualifies for early_poller_stop_eligible even with approved
        ledger_nr, _, _ = self.init_and_send_r1(ledger_name="ledger_nr.json", task_kind="non_review", enable_cond_stop=True)
        rc, out = self.run_cli(
            "verify-receipt",
            "--ledger",
            ledger_nr,
            "--peer-email",
            PEER_EMAIL,
            "--search-json",
            s1,
            "--search-max",
            "50",
            "--gmail-json",
            m1,
        )
        self.assertEqual(rc, 0, out)
        self.assertFalse(out["early_poller_stop_eligible"])
        self.assertIn("task_kind_not_review:non_review", out["early_stop_reasons"])

        # (b) missing conditional_approved_poller_stop_auth -> NOT eligible, and Stage A->B does NOT fabricate it
        ledger_noauth, _, _ = self.init_and_send_r1(
            ledger_name="ledger_noauth.json", task_kind="review", enable_cond_stop=False
        )
        rc, _ = self.run_cli(
            "ledger", "begin-poller-transition", "--ledger", ledger_noauth, "--state", "pending_mount", "--purpose", "recurring_cron"
        )
        self.assertEqual(rc, 0)
        rc, _ = self.run_cli(
            "ledger",
            "commit-poller",
            "--ledger",
            ledger_noauth,
            "--action",
            "mounted",
            "--poller-task-id",
            "task-stage-b-1",
            "--poller-phase",
            "recurring_cron",
            "--max-iterations",
            "15",
        )
        self.assertEqual(rc, 0)
        rc, out = self.run_cli(
            "verify-receipt",
            "--ledger",
            ledger_noauth,
            "--peer-email",
            PEER_EMAIL,
            "--search-json",
            s1,
            "--search-max",
            "50",
            "--gmail-json",
            m1,
        )
        self.assertEqual(rc, 0, out)
        self.assertEqual(out["sole_receipt"]["source_trust"], "correlated_only")
        self.assertFalse(out["early_poller_stop_eligible"])
        self.assertIn("missing_conditional_approved_poller_stop_auth", out["early_stop_reasons"])

        # (c) Gate B/C-valid receipt failing mx.google.com auth stays correlated_only AND triggers conflict with m1!
        ledger_ok, _, _ = self.init_and_send_r1(ledger_name="ledger_ok.json", task_kind="review", enable_cond_stop=True)
        m2_unauth = self.write_json(
            "m2_unauth.json",
            make_receipt_gmail_json(
                "rcpt_2",
                r_subj,
                make_receipt_body(request_id="demo_r1_a1b2c3_receipt_2", verdict_line="review_verdict: changes_requested"),
                auth_results=["mx.google.com; dkim=fail header.i=@dotmail.com; dmarc=fail header.from=dotmail.com"],
            ),
        )
        s2 = self.write_json("s2.json", [{"id": "rcpt_1", "threadId": "rcpt_1"}, {"id": "rcpt_2", "threadId": "rcpt_2"}])
        rc, out = self.run_cli(
            "verify-receipt",
            "--ledger",
            ledger_ok,
            "--peer-email",
            PEER_EMAIL,
            "--search-json",
            s2,
            "--search-max",
            "50",
            "--gmail-json",
            m1,
            "--gmail-json",
            m2_unauth,
        )
        self.assertEqual(rc, 2)
        self.assertEqual(out["dedup_status"], "conflict")
        self.assertFalse(out["early_poller_stop_eligible"])

        # (d) changes_requested alone is NEVER early_poller_stop_eligible (user decision: approved only)
        s_cr = self.write_json("s_cr.json", [{"id": "rcpt_cr", "threadId": "rcpt_cr"}])
        m_cr = self.write_json(
            "m_cr.json",
            make_receipt_gmail_json("rcpt_cr", r_subj, make_receipt_body(verdict_line="review_verdict: changes_requested")),
        )
        rc, out = self.run_cli(
            "verify-receipt",
            "--ledger",
            ledger_ok,
            "--peer-email",
            PEER_EMAIL,
            "--search-json",
            s_cr,
            "--search-max",
            "50",
            "--gmail-json",
            m_cr,
        )
        self.assertEqual(rc, 0, out)
        self.assertFalse(out["early_poller_stop_eligible"])
        self.assertIn("verdict_not_approved:changes_requested", out["early_stop_reasons"])

    # ------------------------------------------------------------------
    # 6. B4 & F7: 6-field stale-tick guard, Stage A->B rebind, pre-kill receipt persistence, cross-round & R5 cap
    # ------------------------------------------------------------------

    def test_b4_f7_stale_tick_transitions_and_round5_cap(self) -> None:
        ledger, _, _ = self.init_and_send_r1(task_kind="review", enable_cond_stop=True)

        # Stage A -> Stage B transition rebinds existing conditional auth
        rc, _ = self.run_cli(
            "ledger", "begin-poller-transition", "--ledger", ledger, "--state", "pending_mount", "--purpose", "recurring_cron"
        )
        self.assertEqual(rc, 0)
        rc, _ = self.run_cli(
            "ledger",
            "commit-poller",
            "--ledger",
            ledger,
            "--action",
            "mounted",
            "--poller-task-id",
            "task-stage-b-1",
            "--poller-phase",
            "recurring_cron",
            "--max-iterations",
            "15",
        )
        self.assertEqual(rc, 0)

        # Late Stage A tick on SAME (generation=1, round=1, request_id=REQ1) MUST be rejected by check-tick!
        rc, tick_old = self.run_cli(
            "ledger",
            "check-tick",
            "--ledger",
            ledger,
            "--owner-conversation-id",
            CONV_ID,
            "--poller-task-id",
            "task-stage-a-1",
            "--generation",
            "1",
            "--round",
            "1",
            "--expected-request-id",
            REQ1,
            "--poller-phase",
            "initial_delay",
        )
        self.assertEqual(rc, 2)
        self.assertFalse(tick_old["valid_tick"])

        # Current Stage B tick passes
        rc, tick_cur = self.run_cli(
            "ledger",
            "check-tick",
            "--ledger",
            ledger,
            "--owner-conversation-id",
            CONV_ID,
            "--poller-task-id",
            "task-stage-b-1",
            "--generation",
            "1",
            "--round",
            "1",
            "--expected-request-id",
            REQ1,
            "--poller-phase",
            "recurring_cron",
        )
        self.assertEqual(rc, 0, tick_cur)
        self.assertTrue(tick_cur["valid_tick"])

        cancel = self.write_json("cancelling.json", json.loads(Path(ledger).read_text()))
        self.assertEqual(self.run_cli("ledger", "begin-cancel", "--ledger", cancel)[0], 0)
        rc, tick = self.run_cli(
            "ledger", "check-tick", "--ledger", cancel, "--owner-conversation-id", CONV_ID,
            "--poller-task-id", "task-stage-b-1", "--generation", "1", "--round", "1",
            "--expected-request-id", REQ1, "--poller-phase", "recurring_cron",
        )
        self.assertEqual(rc, 2)
        self.assertIn("cancel_requested", tick["reasons"])

        # early_approved_stop MUST fail if accepted receipt not yet persisted!
        rc, out = self.run_cli(
            "ledger", "begin-poller-transition", "--ledger", ledger, "--state", "pending_kill", "--purpose", "early_approved_stop"
        )
        self.assertEqual(rc, 2)

        # Clean approved receipt -> persist receipt FIRST -> pending_kill (early_approved_stop with bound vr) -> killed
        r_subj = f"[DISPATCH][{TASK_SLUG}] Round 1 review [receipt]"
        s1 = self.write_json("s1.json", [{"id": "rcpt_1", "threadId": "rcpt_1"}])
        m1 = self.write_json("m1.json", make_receipt_gmail_json("rcpt_1", r_subj, make_receipt_body()))
        rc, vr = self.run_cli(
            "verify-receipt",
            "--ledger",
            ledger,
            "--peer-email",
            PEER_EMAIL,
            "--search-json",
            s1,
            "--search-max",
            "50",
            "--gmail-json",
            m1,
        )
        self.assertEqual(rc, 0, vr)
        self.assertTrue(vr["early_poller_stop_eligible"])
        vr_path = self.write_json("vr1.json", vr)
        rc, _ = self.run_cli("ledger", "record-receipt", "--ledger", ledger, "--verify-receipt-json", vr_path)
        self.assertEqual(rc, 0)
        rc, pt = self.run_cli(
            "ledger",
            "begin-poller-transition",
            "--ledger",
            ledger,
            "--state",
            "pending_kill",
            "--purpose",
            "early_approved_stop",
            "--verify-receipt-json",
            vr_path,
        )
        self.assertEqual(rc, 0, pt)
        self.assertEqual(pt["poller_transition"]["purpose"], "early_approved_stop")
        rc, _ = self.run_cli("ledger", "commit-poller", "--ledger", ledger, "--action", "killed")
        self.assertEqual(rc, 0)
        rc, st = self.run_cli("ledger", "show", "--ledger", ledger)
        self.assertEqual(st["ledger"]["poller"]["poller_stop_reason"], "approved_awaiting_user")
        self.assertEqual(st["ledger"]["task_state"], "active")

        # Continuing mode=followup from approved_awaiting_user requires fresh bound --closure-census JSON!
        rc, _ = self.run_cli(
            "ledger", "begin-send", "--ledger", ledger, "--request-id", REQ2, "--mode", "followup", "--reply-policy", "reply-once"
        )
        self.assertEqual(rc, 2)
        # Non-closure-census vr1 MUST be rejected as --old-round-census-json!
        rc, _ = self.run_cli(
            "ledger",
            "begin-send",
            "--ledger",
            ledger,
            "--request-id",
            REQ2,
            "--mode",
            "followup",
            "--reply-policy",
            "reply-once",
            "--old-round-census-json",
            vr_path,
        )
        self.assertEqual(rc, 2)
        rc, cc_old = self.run_cli(
            "verify-receipt",
            "--ledger",
            ledger,
            "--peer-email",
            PEER_EMAIL,
            "--search-json",
            s1,
            "--search-max",
            "50",
            "--gmail-json",
            m1,
            "--closure-census",
        )
        self.assertEqual(rc, 0, cc_old)
        cc_old_path = self.write_json("cc_old.json", cc_old)
        rc, _ = self.run_cli(
            "ledger",
            "begin-send",
            "--ledger",
            ledger,
            "--request-id",
            REQ2,
            "--mode",
            "followup",
            "--reply-policy",
            "reply-once",
            "--old-round-census-json",
            cc_old_path,
        )
        self.assertEqual(rc, 0)

        # Cross-round record-send is idempotent (recovery when SENT already persisted before pending_kill)
        subj2 = f"[DISPATCH][{TASK_SLUG}] Round 2 review"
        body2 = make_request_body(request_id=REQ2, mode="followup")
        s2_path = self.write_json("sent_r2.json", make_sent_gmail_json("msg_sent_r2", subj2, body2))
        rc, vs2 = self.run_cli(
            "verify-sent",
            "--gmail-json",
            s2_path,
            "--expected-from-email",
            OWNER_EMAIL,
            "--expected-to-email",
            PEER_EMAIL,
            "--expected-subject",
            subj2,
            "--expected-task-slug",
            TASK_SLUG,
            "--expected-request-id",
            REQ2,
            "--expected-from",
            "antigravity",
            "--expected-to",
            "dot",
            "--expected-mode",
            "followup",
            "--expected-reply-policy",
            "reply-once",
        )
        self.assertEqual(rc, 0, vs2)
        vs2_path = self.write_json("vs2.json", vs2)
        rc, r2_out = self.run_cli("ledger", "record-send", "--ledger", ledger, "--verify-sent-json", vs2_path)
        self.assertEqual(rc, 0, r2_out)
        rc, r2_idem = self.run_cli("ledger", "record-send", "--ledger", ledger, "--verify-sent-json", vs2_path)
        self.assertEqual(rc, 0, r2_idem)
        self.assertTrue(r2_idem["idempotent"])

        # Round 5 cap blocks Round 6 (F7)
        raw = json.loads(Path(ledger).read_text(encoding="utf-8"))
        raw["current_round"] = 5
        raw["poller"]["poller_stop_reason"] = "none"
        Path(ledger).write_text(json.dumps(raw), encoding="utf-8")
        rc, out = self.run_cli(
            "ledger",
            "begin-send",
            "--ledger",
            ledger,
            "--request-id",
            "demo_r6_112233",
            "--mode",
            "followup",
            "--reply-policy",
            "reply-once",
        )
        self.assertEqual(rc, 2)
        self.assertTrue(any("round cap reached" in e for e in out["errors"]))

    # ------------------------------------------------------------------
    # 7. B5: Strict Closure Ordering, awaiting_authorization, & Independent cancel_task
    # ------------------------------------------------------------------

    def test_auto_revise_and_legacy_receipt_stages(self) -> None:
        ledger, _, subject = self.init_and_send_r1(review_mode="auto-revise", mount_poller=False)
        msg = make_receipt_gmail_json("r1", subject + " [receipt]", make_receipt_body())
        scan = ["verify-receipt", "--peer-email", PEER_EMAIL, "--search-max", "50",
                "--search-json", self.write_json("ids.json", [{"id": "r1"}]), "--gmail-json", self.write_json("r1.json", msg)]
        rc, vr = self.run_cli(*scan, "--ledger", ledger)
        self.assertEqual(rc, 0, vr)
        rc, result = self.run_cli("ledger", "record-receipt", "--ledger", ledger,
                                  "--verify-receipt-json", self.write_json("vr.json", vr))
        self.assertEqual(rc, 0, result)
        stages = result["receipt"]["effect_stages"]
        self.assertEqual(len(stages), 7)
        self.assertEqual(stages["local_write_state"], "pending")

        # Old read-only ledgers had the same nested stages as auto-revise.
        legacy = json.loads(Path(ledger).read_text())
        legacy["review_mode"] = "read-only"
        for path in (ledger, self.write_json("legacy.json", legacy)):
            rc, cc = self.run_cli(*scan, "--ledger", path, "--closure-census")
            self.assertEqual(rc, 0, cc)
            rc, result = self.run_cli("ledger", "begin-closure", "--ledger", path, "--notice-state",
                                      "awaiting_authorization", "--closure-census-json", self.write_json("cc.json", cc))
            self.assertEqual(rc, 0, result)
            self.assertEqual(json.loads(Path(path).read_text())["receipts"][REQ1]["effect_stages"],
                             {**stages, "closure_notice_state": "awaiting_authorization"})
            rc, result = self.run_cli("ledger", "record-closure-notice", "--ledger", path, "--state", "skipped_by_user")
            self.assertEqual(rc, 0, result)
            self.assertEqual(json.loads(Path(path).read_text())["receipts"][REQ1]["effect_stages"],
                             {**stages, "closure_notice_state": "skipped_by_user"})

    def test_b5_closure_ordering_interruption_and_independent_cancel(self) -> None:
        ledger, _, _ = self.init_and_send_r1(task_kind="review", enable_cond_stop=False)
        r_subj = f"[DISPATCH][{TASK_SLUG}] Round 1 review [receipt]"
        s1 = self.write_json("s1.json", [{"id": "rcpt_1", "threadId": "rcpt_1"}])
        m1 = self.write_json("m1.json", make_receipt_gmail_json("rcpt_1", r_subj, make_receipt_body()))
        rc, vr = self.run_cli(
            "verify-receipt",
            "--ledger",
            ledger,
            "--peer-email",
            PEER_EMAIL,
            "--search-json",
            s1,
            "--search-max",
            "50",
            "--gmail-json",
            m1,
        )
        self.assertEqual(rc, 0, vr)
        vr_path = self.write_json("vr1.json", vr)
        rc, recorded = self.run_cli("ledger", "record-receipt", "--ledger", ledger, "--verify-receipt-json", vr_path)
        self.assertEqual(rc, 0, recorded)
        self.assertNotIn("effect_stages", recorded["receipt"])

        # Fresh closure census must verify exact accepted (message_id, digest)
        rc, cc = self.run_cli(
            "verify-receipt",
            "--ledger",
            ledger,
            "--peer-email",
            PEER_EMAIL,
            "--search-json",
            s1,
            "--search-max",
            "50",
            "--gmail-json",
            m1,
            "--closure-census",
        )
        self.assertEqual(rc, 0, cc)
        self.assertTrue(cc["closure_census_clean"])
        cc_path = self.write_json("cc1.json", cc)

        # Swapped receipt fails --closure-census
        s_swap = self.write_json("s_swap.json", [{"id": "rcpt_other", "threadId": "rcpt_other"}])
        m_swap = self.write_json("m_swap.json", make_receipt_gmail_json("rcpt_other", r_subj, make_receipt_body()))
        rc, cc_bad = self.run_cli(
            "verify-receipt",
            "--ledger",
            ledger,
            "--peer-email",
            PEER_EMAIL,
            "--search-json",
            s_swap,
            "--search-max",
            "50",
            "--gmail-json",
            m_swap,
            "--closure-census",
        )
        self.assertEqual(rc, 2)
        self.assertFalse(cc_bad["closure_census_clean"])

        # Step 3 BEFORE Step 4 kill: begin-closure with awaiting_authorization (confirm_approved_closure alone!)
        rc, bc = self.run_cli(
            "ledger",
            "begin-closure",
            "--ledger",
            ledger,
            "--closure-kind",
            "approved_review",
            "--notice-state",
            "awaiting_authorization",
            "--closure-census-json",
            cc_path,
        )
        self.assertEqual(rc, 0, bc)
        self.assertEqual(bc["listener_cleanup_state"], "active")  # persisted BEFORE kill!
        self.assertNotIn("effect_stages", json.loads(Path(ledger).read_text())["receipts"][REQ1])

        # Cannot send notice or finalize before poller kill
        rc, _ = self.run_cli("ledger", "finalize-closure", "--ledger", ledger)
        self.assertEqual(rc, 2)

        # Kill poller AFTER persisting terminal_closure_intent=pending
        rc, _ = self.run_cli("ledger", "commit-poller", "--ledger", ledger, "--action", "killed")
        self.assertEqual(rc, 0)

        # Still CANNOT send notice or finalize while awaiting_authorization!
        rc, _ = self.run_cli("ledger", "record-closure-notice", "--ledger", ledger, "--state", "awaiting_confirmation")
        self.assertEqual(rc, 2)
        rc, _ = self.run_cli("ledger", "finalize-closure", "--ledger", ledger)
        self.assertEqual(rc, 2)

        # User later grants prepare_closure_notice_card -> pending -> awaiting_confirmation -> sent -> closed
        rc, _ = self.run_cli(
            "ledger", "record-closure-notice", "--ledger", ledger, "--state", "pending", "--closure-request-id", CLOSE_REQ
        )
        self.assertEqual(rc, 0)
        rc, _ = self.run_cli("ledger", "record-closure-notice", "--ledger", ledger, "--state", "awaiting_confirmation")
        self.assertEqual(rc, 0)

        c_subj = f"[DISPATCH][{TASK_SLUG}] Closure Notice"
        c_body = make_request_body(request_id=CLOSE_REQ, mode="followup", reply_policy="no-reply", prose="Closure notice.")
        c_sent = self.write_json("sent_close.json", make_sent_gmail_json("msg_close", c_subj, c_body))
        rc, vcs = self.run_cli(
            "verify-sent",
            "--gmail-json",
            c_sent,
            "--expected-from-email",
            OWNER_EMAIL,
            "--expected-to-email",
            PEER_EMAIL,
            "--expected-subject",
            c_subj,
            "--expected-task-slug",
            TASK_SLUG,
            "--expected-request-id",
            CLOSE_REQ,
            "--expected-from",
            "antigravity",
            "--expected-to",
            "dot",
            "--expected-mode",
            "followup",
            "--expected-reply-policy",
            "no-reply",
        )
        self.assertEqual(rc, 0, vcs)
        vcs_path = self.write_json("vcs.json", vcs)
        rc, _ = self.run_cli(
            "ledger", "record-closure-notice", "--ledger", ledger, "--state", "sent", "--verify-sent-json", vcs_path
        )
        self.assertEqual(rc, 0)
        rc, fin = self.run_cli("ledger", "finalize-closure", "--ledger", ledger)
        self.assertEqual(rc, 0, fin)
        self.assertEqual(fin["task_state"], "closed")
        closed = json.loads(Path(ledger).read_text())
        self.assertEqual(closed["closure_notice_state"], "sent")
        self.assertEqual(closed["poller"]["listener_cleanup_state"], "deleted")
        self.assertNotIn("effect_stages", closed["receipts"][REQ1])

        # Independent cancel_task works with 0 receipts AND works under conflict fence (preserving conflict evidence)!
        l_cancel = str(self.root / "ledger_cancel.json")
        rc, _ = self.run_cli(
            "ledger",
            "init",
            "--ledger",
            l_cancel,
            "--task-slug",
            "cancel_demo_task",
            "--task-kind",
            "review",
            "--owner-conversation-id",
            CONV_ID,
            "--peer-agent-id",
            "dot",
            "--peer-email",
            PEER_EMAIL,
            "--owner-email",
            OWNER_EMAIL,
            "--dispatch-date-minus-1d",
            "2026/12/24",
        )
        self.assertEqual(rc, 0)
        # Simulate conflict flag + active poller, zero receipts required for cancel_task
        raw_c = json.loads(Path(l_cancel).read_text(encoding="utf-8"))
        raw_c["has_conflict"] = True
        raw_c["poller"]["poller_task_id"] = "task-cancel-me"
        raw_c["poller"]["listener_cleanup_state"] = "active"
        Path(l_cancel).write_text(json.dumps(raw_c), encoding="utf-8")

        rc, bcx = self.run_cli("ledger", "begin-cancel", "--ledger", l_cancel)
        self.assertEqual(rc, 0, bcx)
        self.assertTrue(bcx["has_conflict_preserved"])
        # Cannot finalize-cancel before killing poller
        rc, _ = self.run_cli("ledger", "finalize-cancel", "--ledger", l_cancel)
        self.assertEqual(rc, 2)
        rc, _ = self.run_cli("ledger", "commit-poller", "--ledger", l_cancel, "--action", "killed")
        self.assertEqual(rc, 0)
        rc, fcx = self.run_cli("ledger", "finalize-cancel", "--ledger", l_cancel)
        self.assertEqual(rc, 0, fcx)
        self.assertEqual(fcx["task_state"], "cancelled")
        self.assertTrue(fcx["has_conflict_preserved"])

    # ------------------------------------------------------------------
    # 8. Cross-Command Regression Tests (Dot Impl R1 B1-B4 Counterexamples)
    # ------------------------------------------------------------------

    def test_cross_command_regressions_b1_b2_b3_b4(self) -> None:
        r_subj = f"[DISPATCH][{TASK_SLUG}] Round 1 review [receipt]"

        # [B1] Unauthenticated approved receipt: verify-receipt -> record-receipt -> early_approved_stop & stage_a_skipped_approved MUST FAIL
        l_b1, _, _ = self.init_and_send_r1(ledger_name="l_b1.json", task_kind="review", enable_cond_stop=True)
        s1 = self.write_json("b1_s1.json", [{"id": "rcpt_unauth", "threadId": "rcpt_unauth"}])
        m_unauth = self.write_json(
            "b1_unauth.json",
            make_receipt_gmail_json(
                "rcpt_unauth",
                r_subj,
                make_receipt_body(verdict_line="review_verdict: approved"),
                auth_results=["mx.google.com; dkim=fail header.i=@dotmail.com; dmarc=fail header.from=dotmail.com"],
            ),
        )
        rc, vr_unauth = self.run_cli(
            "verify-receipt",
            "--ledger",
            l_b1,
            "--peer-email",
            PEER_EMAIL,
            "--search-json",
            s1,
            "--search-max",
            "50",
            "--gmail-json",
            m_unauth,
        )
        self.assertEqual(rc, 0, vr_unauth)
        self.assertFalse(vr_unauth["sole_receipt"]["transport_auth_passed"])
        self.assertFalse(vr_unauth["early_poller_stop_eligible"])
        vr_unauth_p = self.write_json("vr_unauth.json", vr_unauth)
        rc, _ = self.run_cli("ledger", "record-receipt", "--ledger", l_b1, "--verify-receipt-json", vr_unauth_p)
        self.assertEqual(rc, 0)
        # Stage A skip MUST fail!
        rc, _ = self.run_cli(
            "ledger", "commit-poller", "--ledger", l_b1, "--action", "stage_a_skipped_approved", "--verify-receipt-json", vr_unauth_p
        )
        self.assertEqual(rc, 2)
        # Transition to Stage B, then early_approved_stop pending_kill MUST ALSO fail!
        rc, _ = self.run_cli(
            "ledger", "begin-poller-transition", "--ledger", l_b1, "--state", "pending_mount", "--purpose", "recurring_cron"
        )
        self.assertEqual(rc, 0)
        rc, _ = self.run_cli(
            "ledger",
            "commit-poller",
            "--ledger",
            l_b1,
            "--action",
            "mounted",
            "--poller-task-id",
            "task-b1-cron",
            "--poller-phase",
            "recurring_cron",
            "--max-iterations",
            "15",
        )
        self.assertEqual(rc, 0)
        rc, _ = self.run_cli(
            "ledger",
            "begin-poller-transition",
            "--ledger",
            l_b1,
            "--state",
            "pending_kill",
            "--purpose",
            "early_approved_stop",
            "--verify-receipt-json",
            vr_unauth_p,
        )
        self.assertEqual(rc, 2)

        # [B2a] Full --search-json WITHOUT --ledger MUST return uncertain (never clean)
        _, sent_r1_path, _ = self.init_and_send_r1(ledger_name="l_b2a_ref.json")
        m_good = self.write_json("b2_good.json", make_receipt_gmail_json("rcpt_g1", r_subj, make_receipt_body()))
        s_g1 = self.write_json("b2_sg1.json", [{"id": "rcpt_g1", "threadId": "rcpt_g1"}])
        rc, no_ledger = self.run_cli(
            "verify-receipt",
            "--peer-email",
            PEER_EMAIL,
            "--original-sent-json",
            sent_r1_path,
            "--expected-request-id",
            REQ1,
            "--search-json",
            s_g1,
            "--search-max",
            "50",
            "--gmail-json",
            m_good,
        )
        self.assertEqual(rc, 2)
        self.assertEqual(no_ledger["census_status"], "uncertain")
        self.assertIn("missing_trusted_ledger_for_full_census", no_ledger["census_reasons"])

        # [B2b] Stub GET {id, threadId} without payload MUST fail closure census as uncertain!
        l_b2b, _, _ = self.init_and_send_r1(ledger_name="l_b2b.json")
        rc, vr_g1 = self.run_cli(
            "verify-receipt",
            "--ledger",
            l_b2b,
            "--peer-email",
            PEER_EMAIL,
            "--search-json",
            s_g1,
            "--search-max",
            "50",
            "--gmail-json",
            m_good,
        )
        self.assertEqual(rc, 0, vr_g1)
        rc, _ = self.run_cli(
            "ledger", "record-receipt", "--ledger", l_b2b, "--verify-receipt-json", self.write_json("vr_g1.json", vr_g1)
        )
        self.assertEqual(rc, 0)
        m_stub = self.write_json("b2_stub.json", {"id": "rcpt_stub", "threadId": "rcpt_stub"})
        s_stub = self.write_json(
            "b2_sstub.json", [{"id": "rcpt_g1", "threadId": "rcpt_g1"}, {"id": "rcpt_stub", "threadId": "rcpt_stub"}]
        )
        rc, cc_stub = self.run_cli(
            "verify-receipt",
            "--ledger",
            l_b2b,
            "--peer-email",
            PEER_EMAIL,
            "--search-json",
            s_stub,
            "--search-max",
            "50",
            "--gmail-json",
            m_good,
            "--gmail-json",
            m_stub,
            "--closure-census",
        )
        self.assertEqual(rc, 2)
        self.assertEqual(cc_stub["census_status"], "uncertain")
        self.assertFalse(cc_stub["closure_census_clean"])

        # [B2c] Search returns 3 IDs, only 2 competing GETs passed -> uncertain (NOT conflict), record-receipt MUST NOT persist has_conflict!
        l_b2c, _, _ = self.init_and_send_r1(ledger_name="l_b2c.json")
        m_comp2 = self.write_json(
            "b2_comp2.json",
            make_receipt_gmail_json("rcpt_g2", r_subj, make_receipt_body(request_id="demo_r1_a1b2c3_receipt_2", prose="Alt.")),
        )
        s_3 = self.write_json(
            "b2_s3.json",
            [
                {"id": "rcpt_g1", "threadId": "rcpt_g1"},
                {"id": "rcpt_g2", "threadId": "rcpt_g2"},
                {"id": "rcpt_g3_missing", "threadId": "rcpt_g3_missing"},
            ],
        )
        rc, vr_unc = self.run_cli(
            "verify-receipt",
            "--ledger",
            l_b2c,
            "--peer-email",
            PEER_EMAIL,
            "--search-json",
            s_3,
            "--search-max",
            "50",
            "--gmail-json",
            m_good,
            "--gmail-json",
            m_comp2,
        )
        self.assertEqual(rc, 2)
        self.assertEqual(vr_unc["census_status"], "uncertain")
        self.assertEqual(vr_unc["dedup_status"], "uncertain")
        self.assertTrue(vr_unc["competing_candidates_observed"])
        rc, rr_unc = self.run_cli(
            "ledger", "record-receipt", "--ledger", l_b2c, "--verify-receipt-json", self.write_json("vr_unc.json", vr_unc)
        )
        self.assertEqual(rc, 2)
        rc, st_b2c = self.run_cli("ledger", "show", "--ledger", l_b2c)
        self.assertFalse(st_b2c["ledger"]["has_conflict"])

        # [B3] Wrong-ledger closure census rejected by begin-closure; review R1 zero-receipt non_review_or_r5_p5 rejected; begin-cancel -> finalize-closure rejected!
        l_b3_other, _, _ = self.init_and_send_r1(ledger_name="l_b3_other.json")
        rc, vr_other = self.run_cli(
            "verify-receipt",
            "--ledger",
            l_b3_other,
            "--peer-email",
            PEER_EMAIL,
            "--search-json",
            s_g1,
            "--search-max",
            "50",
            "--gmail-json",
            m_good,
        )
        self.assertEqual(rc, 0)
        rc, _ = self.run_cli(
            "ledger", "record-receipt", "--ledger", l_b3_other, "--verify-receipt-json", self.write_json("vr_oth.json", vr_other)
        )
        self.assertEqual(rc, 0)
        rc, cc_other = self.run_cli(
            "verify-receipt",
            "--ledger",
            l_b3_other,
            "--peer-email",
            PEER_EMAIL,
            "--search-json",
            s_g1,
            "--search-max",
            "50",
            "--gmail-json",
            m_good,
            "--closure-census",
        )
        self.assertEqual(rc, 0)
        # Mutate cc_other to pretend it came from a different request_id
        cc_wrong = dict(cc_other)
        cc_wrong["target_request_id"] = "other_req_001122"
        cc_wrong["ledger_binding"] = dict(cc_other["ledger_binding"], expected_request_id="other_req_001122")
        cc_wrong_p = self.write_json("cc_wrong.json", cc_wrong)
        rc, _ = self.run_cli(
            "ledger",
            "begin-closure",
            "--ledger",
            l_b2b,
            "--closure-kind",
            "approved_review",
            "--notice-state",
            "skipped_by_user",
            "--closure-census-json",
            cc_wrong_p,
        )
        self.assertEqual(rc, 2)

        # R1 review task with 0 receipts attempting non_review_or_r5_p5 MUST fail!
        l_r1_zero, _, _ = self.init_and_send_r1(ledger_name="l_r1_zero.json")
        rc, _ = self.run_cli(
            "ledger",
            "begin-closure",
            "--ledger",
            l_r1_zero,
            "--closure-kind",
            "non_review_or_r5_p5",
            "--notice-state",
            "not_applicable",
        )
        self.assertEqual(rc, 2)

        # begin-cancel followed by finalize-closure MUST fail!
        rc, _ = self.run_cli("ledger", "begin-cancel", "--ledger", l_r1_zero)
        self.assertEqual(rc, 0)
        rc, _ = self.run_cli("ledger", "commit-poller", "--ledger", l_r1_zero, "--action", "killed")
        self.assertEqual(rc, 0)
        rc, _ = self.run_cli("ledger", "finalize-closure", "--ledger", l_r1_zero)
        self.assertEqual(rc, 2)
        rc, _ = self.run_cli("ledger", "finalize-cancel", "--ledger", l_r1_zero)
        self.assertEqual(rc, 0)

        # [B4a] R1 active timer with NO R2 sent: followup_handoff MUST fail!
        l_b4, _, _ = self.init_and_send_r1(ledger_name="l_b4.json")
        rc, _ = self.run_cli(
            "ledger", "begin-poller-transition", "--ledger", l_b4, "--state", "pending_kill", "--purpose", "followup_handoff"
        )
        self.assertEqual(rc, 2)

        # [B4b] no-reply request MUST NOT mount a poller!
        l_nr_pol = str(self.root / "l_nr_pol.json")
        rc, _ = self.run_cli(
            "ledger",
            "init",
            "--ledger",
            l_nr_pol,
            "--task-slug",
            "oneway_task",
            "--task-kind",
            "non_review",
            "--owner-conversation-id",
            CONV_ID,
            "--peer-agent-id",
            "dot",
            "--peer-email",
            PEER_EMAIL,
            "--owner-email",
            OWNER_EMAIL,
            "--dispatch-date-minus-1d",
            "2026/12/24",
        )
        self.assertEqual(rc, 0)
        nr_req = "oneway_r1_aa11bb"
        rc, _ = self.run_cli(
            "ledger", "begin-send", "--ledger", l_nr_pol, "--request-id", nr_req, "--mode", "new", "--reply-policy", "no-reply"
        )
        self.assertEqual(rc, 0)
        nr_subj = "[DISPATCH][oneway_task] One-way task"
        nr_body = make_request_body(slug="oneway_task", request_id=nr_req, mode="new", reply_policy="no-reply")
        nr_sent = self.write_json("nr_sent.json", make_sent_gmail_json("msg_nr_1", nr_subj, nr_body))
        rc, vs_nr = self.run_cli(
            "verify-sent",
            "--gmail-json",
            nr_sent,
            "--expected-from-email",
            OWNER_EMAIL,
            "--expected-to-email",
            PEER_EMAIL,
            "--expected-subject",
            nr_subj,
            "--expected-task-slug",
            "oneway_task",
            "--expected-request-id",
            nr_req,
            "--expected-from",
            "antigravity",
            "--expected-to",
            "dot",
            "--expected-mode",
            "new",
            "--expected-reply-policy",
            "no-reply",
        )
        self.assertEqual(rc, 0, vs_nr)
        rc, _ = self.run_cli(
            "ledger", "record-send", "--ledger", l_nr_pol, "--verify-sent-json", self.write_json("vs_nr.json", vs_nr)
        )
        self.assertEqual(rc, 0)
        rc, _ = self.run_cli(
            "ledger", "begin-poller-transition", "--ledger", l_nr_pol, "--state", "pending_mount", "--purpose", "initial_delay"
        )
        self.assertEqual(rc, 2)

        # [B4c] pending_mount in flight -> begin-cancel -> finalize-cancel MUST block until reconciled; late mounted MUST fail!
        l_inflight, _, _ = self.init_and_send_r1(ledger_name="l_inflight.json", mount_poller=False)
        rc, _ = self.run_cli(
            "ledger", "begin-poller-transition", "--ledger", l_inflight, "--state", "pending_mount", "--purpose", "initial_delay"
        )
        self.assertEqual(rc, 0)
        # Cannot overwrite in-flight pending_mount!
        rc, _ = self.run_cli(
            "ledger", "begin-poller-transition", "--ledger", l_inflight, "--state", "pending_mount", "--purpose", "initial_delay"
        )
        self.assertEqual(rc, 2)
        rc, _ = self.run_cli("ledger", "begin-cancel", "--ledger", l_inflight)
        self.assertEqual(rc, 0)
        # Late mounted during cancel_requested MUST fail!
        rc, _ = self.run_cli(
            "ledger",
            "commit-poller",
            "--ledger",
            l_inflight,
            "--action",
            "mounted",
            "--poller-task-id",
            "task-late-mount",
            "--poller-phase",
            "initial_delay",
        )
        self.assertEqual(rc, 2)
        # finalize-cancel MUST block while pending_mount is unresolved!
        rc, _ = self.run_cli("ledger", "finalize-cancel", "--ledger", l_inflight)
        self.assertEqual(rc, 2)
        # Reconcile via commit-poller killed, then finalize-cancel succeeds; late mounted after cancelled STILL fails!
        rc, _ = self.run_cli("ledger", "commit-poller", "--ledger", l_inflight, "--action", "killed")
        self.assertEqual(rc, 0)
        rc, _ = self.run_cli("ledger", "finalize-cancel", "--ledger", l_inflight)
        self.assertEqual(rc, 0)
        rc, _ = self.run_cli(
            "ledger",
            "commit-poller",
            "--ledger",
            l_inflight,
            "--action",
            "mounted",
            "--poller-task-id",
            "task-late-mount-2",
            "--poller-phase",
            "initial_delay",
        )
        self.assertEqual(rc, 2)

        # [B4d] Stage A conflict -> Stage B read-only observation allowed; new rounds & closure remain blocked!
        l_conf, _, _ = self.init_and_send_r1(ledger_name="l_conf.json")
        s_conf = self.write_json("s_conf.json", [{"id": "rcpt_g1", "threadId": "rcpt_g1"}, {"id": "rcpt_g2", "threadId": "rcpt_g2"}])
        rc, vr_conf = self.run_cli(
            "verify-receipt",
            "--ledger",
            l_conf,
            "--peer-email",
            PEER_EMAIL,
            "--search-json",
            s_conf,
            "--search-max",
            "50",
            "--gmail-json",
            m_good,
            "--gmail-json",
            m_comp2,
        )
        self.assertEqual(rc, 2)
        self.assertEqual(vr_conf["census_status"], "clean")
        self.assertEqual(vr_conf["dedup_status"], "conflict")
        rc, _ = self.run_cli(
            "ledger", "record-receipt", "--ledger", l_conf, "--verify-receipt-json", self.write_json("vr_conf.json", vr_conf)
        )
        self.assertEqual(rc, 0)
        # Stage A -> Stage B read-only observation allowed
        rc, _ = self.run_cli(
            "ledger", "begin-poller-transition", "--ledger", l_conf, "--state", "pending_mount", "--purpose", "recurring_cron"
        )
        self.assertEqual(rc, 0)
        # New round send stays blocked under conflict fence
        rc, _ = self.run_cli(
            "ledger", "begin-send", "--ledger", l_conf, "--request-id", REQ2, "--mode", "followup", "--reply-policy", "reply-once"
        )
        self.assertEqual(rc, 2)

        # [B2d] Unverified seen_message_ids from R1 MUST NOT be skipped in R2 census, while verified R1 accepted receipt IS skippable!
        l_b2d, _, _ = self.init_and_send_r1(ledger_name="l_b2d.json")
        m_r1_cr = self.write_json(
            "b2d_r1_cr.json",
            make_receipt_gmail_json("rcpt_r1_ok", r_subj, make_receipt_body(verdict_line="review_verdict: changes_requested")),
        )
        m_r1_bad = self.write_json(
            "b2d_r1_bad.json",
            make_receipt_gmail_json("rcpt_r1_bad", "[DISPATCH][wrong_slug] Junk [receipt]", make_receipt_body(slug="wrong_slug")),
        )
        s_r1_both = self.write_json(
            "b2d_sr1.json", [{"id": "rcpt_r1_ok", "threadId": "rcpt_r1_ok"}, {"id": "rcpt_r1_bad", "threadId": "rcpt_r1_bad"}]
        )
        rc, vr_r1_both = self.run_cli(
            "verify-receipt",
            "--ledger",
            l_b2d,
            "--peer-email",
            PEER_EMAIL,
            "--search-json",
            s_r1_both,
            "--search-max",
            "50",
            "--gmail-json",
            m_r1_cr,
            "--gmail-json",
            m_r1_bad,
        )
        self.assertEqual(rc, 0, vr_r1_both)
        rc, _ = self.run_cli(
            "ledger", "record-receipt", "--ledger", l_b2d, "--verify-receipt-json", self.write_json("vr_b2d_r1.json", vr_r1_both)
        )
        self.assertEqual(rc, 0)
        # Advance to R2
        rc, _ = self.run_cli(
            "ledger", "begin-send", "--ledger", l_b2d, "--request-id", REQ2, "--mode", "followup", "--reply-policy", "reply-once"
        )
        self.assertEqual(rc, 0)
        subj2 = f"[DISPATCH][{TASK_SLUG}] Round 2 review"
        body2 = make_request_body(request_id=REQ2, mode="followup")
        s2_p = self.write_json("b2d_sent_r2.json", make_sent_gmail_json("msg_b2d_r2", subj2, body2))
        rc, vs2 = self.run_cli(
            "verify-sent",
            "--gmail-json",
            s2_p,
            "--expected-from-email",
            OWNER_EMAIL,
            "--expected-to-email",
            PEER_EMAIL,
            "--expected-subject",
            subj2,
            "--expected-task-slug",
            TASK_SLUG,
            "--expected-request-id",
            REQ2,
            "--expected-from",
            "antigravity",
            "--expected-to",
            "dot",
            "--expected-mode",
            "followup",
            "--expected-reply-policy",
            "reply-once",
        )
        self.assertEqual(rc, 0, vs2)
        rc, _ = self.run_cli(
            "ledger", "record-send", "--ledger", l_b2d, "--verify-sent-json", self.write_json("vs_b2d_r2.json", vs2)
        )
        self.assertEqual(rc, 0)
        # Search in R2 sees [rcpt_r2_ok, rcpt_r1_ok, rcpt_r1_bad]. Passing ONLY rcpt_r2_ok MUST fail (rcpt_r1_bad not skipped!),
        # whereas passing [rcpt_r2_ok, rcpt_r1_bad] skips verified rcpt_r1_ok and succeeds!
        r2_subj = f"[DISPATCH][{TASK_SLUG}] Round 2 review [receipt]"
        m_r2_ok = self.write_json(
            "b2d_r2_ok.json",
            make_receipt_gmail_json("rcpt_r2_ok", r2_subj, make_receipt_body(request_id="demo_r2_d4e5f6_receipt", in_reply_to=REQ2, mode="followup")),
        )
        s_r2_all = self.write_json(
            "b2d_sr2.json",
            [
                {"id": "rcpt_r2_ok", "threadId": "rcpt_r2_ok"},
                {"id": "rcpt_r1_ok", "threadId": "rcpt_r1_ok"},
                {"id": "rcpt_r1_bad", "threadId": "rcpt_r1_bad"},
            ],
        )
        rc, vr_r2_miss = self.run_cli(
            "verify-receipt",
            "--ledger",
            l_b2d,
            "--peer-email",
            PEER_EMAIL,
            "--search-json",
            s_r2_all,
            "--search-max",
            "50",
            "--gmail-json",
            m_r2_ok,
        )
        self.assertEqual(rc, 2)
        self.assertEqual(vr_r2_miss["census_status"], "uncertain")
        self.assertTrue(any("rcpt_r1_bad" in r for r in vr_r2_miss["census_reasons"]))
        rc, vr_r2_ok = self.run_cli(
            "verify-receipt",
            "--ledger",
            l_b2d,
            "--peer-email",
            PEER_EMAIL,
            "--search-json",
            s_r2_all,
            "--search-max",
            "50",
            "--gmail-json",
            m_r2_ok,
            "--gmail-json",
            m_r1_bad,
        )
        self.assertEqual(rc, 0, vr_r2_ok)
        self.assertEqual(vr_r2_ok["census_status"], "clean")

        # [B3 non_review_or_r5_p5 positive] Opt-in source_verified non_review task CAN close cleanly with not_applicable!
        l_nr_sv, _, _ = self.init_and_send_r1(ledger_name="l_nr_sv.json", task_kind="non_review", opt_in=True, enable_cond_stop=False)
        m_nr = self.write_json(
            "b3_nr.json", make_receipt_gmail_json("rcpt_nr", r_subj, make_receipt_body(verdict_line="", prose="PONG OK"))
        )
        s_nr = self.write_json("b3_snr.json", [{"id": "rcpt_nr", "threadId": "rcpt_nr"}])
        rc, vr_nr = self.run_cli(
            "verify-receipt",
            "--ledger",
            l_nr_sv,
            "--peer-email",
            PEER_EMAIL,
            "--search-json",
            s_nr,
            "--search-max",
            "50",
            "--gmail-json",
            m_nr,
        )
        self.assertEqual(rc, 0, vr_nr)
        self.assertEqual(vr_nr["sole_receipt"]["source_trust"], "source_verified")
        rc, _ = self.run_cli(
            "ledger", "record-receipt", "--ledger", l_nr_sv, "--verify-receipt-json", self.write_json("vr_nr.json", vr_nr)
        )
        self.assertEqual(rc, 0)
        rc, cc_nr = self.run_cli(
            "verify-receipt",
            "--ledger",
            l_nr_sv,
            "--peer-email",
            PEER_EMAIL,
            "--search-json",
            s_nr,
            "--search-max",
            "50",
            "--gmail-json",
            m_nr,
            "--closure-census",
        )
        self.assertEqual(rc, 0, cc_nr)
        self.assertEqual(cc_nr["closure_census_kind"], "non_review_or_r5_p5")
        rc, _ = self.run_cli(
            "ledger",
            "begin-closure",
            "--ledger",
            l_nr_sv,
            "--closure-kind",
            "non_review_or_r5_p5",
            "--notice-state",
            "not_applicable",
            "--closure-census-json",
            self.write_json("cc_nr.json", cc_nr),
        )
        self.assertEqual(rc, 0)
        rc, _ = self.run_cli("ledger", "commit-poller", "--ledger", l_nr_sv, "--action", "killed")
        self.assertEqual(rc, 0)
        rc, fin_nr = self.run_cli("ledger", "finalize-closure", "--ledger", l_nr_sv)
        self.assertEqual(rc, 0, fin_nr)
        self.assertEqual(fin_nr["task_state"], "closed")

    # ------------------------------------------------------------------
    # 9. Cross-Command Regression Tests (Dot Impl R2 B1, B4, B3 + Body-Omitted GET)
    # ------------------------------------------------------------------

    def test_cross_command_regressions_r2_b1_b4_b3(self) -> None:
        r_subj = f"[DISPATCH][{TASK_SLUG}] Round 1 review [receipt]"
        m_app = self.write_json("r2_app.json", make_receipt_gmail_json("rcpt_app", r_subj, make_receipt_body()))
        m_cr = self.write_json(
            "r2_cr.json",
            make_receipt_gmail_json(
                "rcpt_cr2",
                r_subj,
                make_receipt_body(request_id="demo_r1_a1b2c3_receipt_2", verdict_line="review_verdict: changes_requested"),
            ),
        )
        s_one = self.write_json("r2_s1.json", [{"id": "rcpt_app", "threadId": "rcpt_app"}])
        s_two = self.write_json(
            "r2_s2.json", [{"id": "rcpt_app", "threadId": "rcpt_app"}, {"id": "rcpt_cr2", "threadId": "rcpt_cr2"}]
        )

        # [R2-B1] Replaying pre-conflict early-stop proof AFTER ledger records has_conflict=true MUST FAIL!
        l_replay, _, _ = self.init_and_send_r1(ledger_name="l_r2_b1.json", task_kind="review", enable_cond_stop=True)
        rc, vr_ok = self.run_cli(
            "verify-receipt",
            "--ledger",
            l_replay,
            "--peer-email",
            PEER_EMAIL,
            "--search-json",
            s_one,
            "--search-max",
            "50",
            "--gmail-json",
            m_app,
        )
        self.assertEqual(rc, 0, vr_ok)
        self.assertTrue(vr_ok["early_poller_stop_eligible"])
        vr_ok_p = self.write_json("r2_vr_ok.json", vr_ok)
        rc, _ = self.run_cli("ledger", "record-receipt", "--ledger", l_replay, "--verify-receipt-json", vr_ok_p)
        self.assertEqual(rc, 0)
        # Competing receipt arrives -> clean census records has_conflict=true
        rc, vr_conf = self.run_cli(
            "verify-receipt",
            "--ledger",
            l_replay,
            "--peer-email",
            PEER_EMAIL,
            "--search-json",
            s_two,
            "--search-max",
            "50",
            "--gmail-json",
            m_app,
            "--gmail-json",
            m_cr,
        )
        self.assertEqual(rc, 2)
        self.assertEqual(vr_conf["dedup_status"], "conflict")
        rc, _ = self.run_cli(
            "ledger", "record-receipt", "--ledger", l_replay, "--verify-receipt-json", self.write_json("r2_vr_conf.json", vr_conf)
        )
        self.assertEqual(rc, 0)
        # Replaying vr_ok_p into stage_a_skipped_approved MUST FAIL!
        rc, out = self.run_cli(
            "ledger", "commit-poller", "--ledger", l_replay, "--action", "stage_a_skipped_approved", "--verify-receipt-json", vr_ok_p
        )
        self.assertEqual(rc, 2)
        self.assertTrue(any("conflict" in e for e in out["errors"]))

        # [R2-B4b] recurring_cron purpose paired with --target-phase initial_delay MUST FAIL!
        l_b4, _, _ = self.init_and_send_r1(ledger_name="l_r2_b4.json", task_kind="review", enable_cond_stop=True)
        rc, out = self.run_cli(
            "ledger",
            "begin-poller-transition",
            "--ledger",
            l_b4,
            "--state",
            "pending_mount",
            "--purpose",
            "recurring_cron",
            "--target-phase",
            "initial_delay",
        )
        self.assertEqual(rc, 2)

        # [R2-B4a] Stage B pending_mount interrupted with 0 timers -> Poll #1 gets approved -> mount_not_found -> stage_a_skipped_approved succeeds!
        rc, _ = self.run_cli(
            "ledger", "begin-poller-transition", "--ledger", l_b4, "--state", "pending_mount", "--purpose", "recurring_cron"
        )
        self.assertEqual(rc, 0)
        rc, vr_b4 = self.run_cli(
            "verify-receipt",
            "--ledger",
            l_b4,
            "--peer-email",
            PEER_EMAIL,
            "--search-json",
            s_one,
            "--search-max",
            "50",
            "--gmail-json",
            m_app,
        )
        self.assertEqual(rc, 0, vr_b4)
        self.assertTrue(vr_b4["early_poller_stop_eligible"])
        vr_b4_p = self.write_json("r2_vr_b4.json", vr_b4)
        rc, _ = self.run_cli("ledger", "record-receipt", "--ledger", l_b4, "--verify-receipt-json", vr_b4_p)
        self.assertEqual(rc, 0)
        # Blocked while pending_mount is unresolved
        rc, _ = self.run_cli(
            "ledger", "commit-poller", "--ledger", l_b4, "--action", "stage_a_skipped_approved", "--verify-receipt-json", vr_b4_p
        )
        self.assertEqual(rc, 2)
        # Host confirms 0 Stage B timers created -> mount_not_found clears unmaterialized intent safely -> stage_a_skipped_approved succeeds!
        rc, _ = self.run_cli("ledger", "commit-poller", "--ledger", l_b4, "--action", "mount_not_found")
        self.assertEqual(rc, 0)
        rc, sk = self.run_cli(
            "ledger", "commit-poller", "--ledger", l_b4, "--action", "stage_a_skipped_approved", "--verify-receipt-json", vr_b4_p
        )
        self.assertEqual(rc, 0, sk)
        self.assertEqual(sk["poller"]["poller_stop_reason"], "approved_awaiting_user")

        # [R2-B3] P3 read-only Round 5 review (and missing-verdict Round 5 auto-revise) MUST NEVER qualify for non_review_or_r5_p5!
        l_r5_ro, _, _ = self.init_and_send_r1(ledger_name="l_r5_ro.json", task_kind="review", opt_in=True, enable_cond_stop=False)
        raw_ro = json.loads(Path(l_r5_ro).read_text(encoding="utf-8"))
        raw_ro["current_round"] = 5
        Path(l_r5_ro).write_text(json.dumps(raw_ro), encoding="utf-8")
        m_noverdict = self.write_json(
            "r2_noverdict.json",
            make_receipt_gmail_json("rcpt_nv", r_subj, make_receipt_body(verdict_line="", prose="Comments without verdict.")),
        )
        s_nv = self.write_json("r2_snv.json", [{"id": "rcpt_nv", "threadId": "rcpt_nv"}])
        rc, vr_nv = self.run_cli(
            "verify-receipt",
            "--ledger",
            l_r5_ro,
            "--peer-email",
            PEER_EMAIL,
            "--search-json",
            s_nv,
            "--search-max",
            "50",
            "--gmail-json",
            m_noverdict,
        )
        self.assertEqual(rc, 0, vr_nv)
        rc, _ = self.run_cli(
            "ledger", "record-receipt", "--ledger", l_r5_ro, "--verify-receipt-json", self.write_json("r2_vr_nv.json", vr_nv)
        )
        self.assertEqual(rc, 0)
        rc, cc_nv = self.run_cli(
            "verify-receipt",
            "--ledger",
            l_r5_ro,
            "--peer-email",
            PEER_EMAIL,
            "--search-json",
            s_nv,
            "--search-max",
            "50",
            "--gmail-json",
            m_noverdict,
            "--closure-census",
        )
        self.assertEqual(rc, 2)
        self.assertFalse(cc_nv["closure_census_clean"])
        # Even with valid changes_requested, read-only Round 5 MUST NOT enter auto P5!
        l_r5_ro2, _, _ = self.init_and_send_r1(ledger_name="l_r5_ro2.json", task_kind="review", opt_in=True, enable_cond_stop=False)
        raw_ro2 = json.loads(Path(l_r5_ro2).read_text(encoding="utf-8"))
        raw_ro2["current_round"] = 5
        Path(l_r5_ro2).write_text(json.dumps(raw_ro2), encoding="utf-8")
        s_cr2 = self.write_json("r2_scr2.json", [{"id": "rcpt_cr2", "threadId": "rcpt_cr2"}])
        rc, vr_cr2 = self.run_cli(
            "verify-receipt",
            "--ledger",
            l_r5_ro2,
            "--peer-email",
            PEER_EMAIL,
            "--search-json",
            s_cr2,
            "--search-max",
            "50",
            "--gmail-json",
            m_cr,
        )
        self.assertEqual(rc, 0, vr_cr2)
        rc, _ = self.run_cli(
            "ledger", "record-receipt", "--ledger", l_r5_ro2, "--verify-receipt-json", self.write_json("r2_vr_cr2.json", vr_cr2)
        )
        self.assertEqual(rc, 0)
        rc, cc_ro2 = self.run_cli(
            "verify-receipt",
            "--ledger",
            l_r5_ro2,
            "--peer-email",
            PEER_EMAIL,
            "--search-json",
            s_cr2,
            "--search-max",
            "50",
            "--gmail-json",
            m_cr,
            "--closure-census",
        )
        self.assertEqual(rc, 2)
        self.assertFalse(cc_ro2["closure_census_clean"])
        # Auto-revise Round 5 with valid changes_requested + source_verified DOES qualify for non_review_or_r5_p5!
        raw_ar5 = json.loads(Path(l_r5_ro2).read_text(encoding="utf-8"))
        raw_ar5["review_mode"] = "auto-revise"
        Path(l_r5_ro2).write_text(json.dumps(raw_ar5), encoding="utf-8")
        rc, cc_ar5 = self.run_cli(
            "verify-receipt",
            "--ledger",
            l_r5_ro2,
            "--peer-email",
            PEER_EMAIL,
            "--search-json",
            s_cr2,
            "--search-max",
            "50",
            "--gmail-json",
            m_cr,
            "--closure-census",
        )
        self.assertEqual(rc, 0, cc_ar5)
        self.assertEqual(cc_ar5["closure_census_kind"], "non_review_or_r5_p5")
        rc, _ = self.run_cli(
            "ledger",
            "begin-closure",
            "--ledger",
            l_r5_ro2,
            "--closure-kind",
            "non_review_or_r5_p5",
            "--notice-state",
            "not_applicable",
            "--closure-census-json",
            self.write_json("r2_cc_ar5.json", cc_ar5),
        )
        self.assertEqual(rc, 0)

        # [R2-Suggestion] Metadata-only GET where text/plain leaf body lacks data MUST fail census as uncertain!
        l_meta, _, _ = self.init_and_send_r1(ledger_name="l_r2_meta.json")
        m_body_omitted = make_receipt_gmail_json("rcpt_meta", r_subj, make_receipt_body())
        m_body_omitted["payload"]["parts"][0]["body"] = {"size": 250}  # no data, no attachmentId
        m_meta_p = self.write_json("r2_meta.json", m_body_omitted)
        s_meta = self.write_json(
            "r2_smeta.json", [{"id": "rcpt_app", "threadId": "rcpt_app"}, {"id": "rcpt_meta", "threadId": "rcpt_meta"}]
        )
        rc, vr_meta = self.run_cli(
            "verify-receipt",
            "--ledger",
            l_meta,
            "--peer-email",
            PEER_EMAIL,
            "--search-json",
            s_meta,
            "--search-max",
            "50",
            "--gmail-json",
            m_app,
            "--gmail-json",
            m_meta_p,
        )
        self.assertEqual(rc, 2)
        self.assertEqual(vr_meta["census_status"], "uncertain")
        self.assertTrue(any("incomplete_gmail_get_payload:rcpt_meta" in r for r in vr_meta["census_reasons"]))

    def test_review_binding_v1_and_expected_body_sha256_gates(self) -> None:
        review_id = "2026-12-26-demo_task-a1b2"
        prop_sha = "a" * 64
        commit_40 = "b" * 40
        commit_64 = "c" * 64

        good_prop_binding = (
            f"Review-Binding-v1 review_id={review_id} phase=proposal round=1 "
            f"target={commit_40} proposal_sha256={prop_sha} required_reviewers=dot,grok"
        )
        good_impl_binding = (
            f"Review-Binding-v1 review_id={review_id} phase=impl round=2 "
            f"target={commit_64} proposal_sha256=none required_reviewers=dot"
        )
        subj = f"[DISPATCH][{TASK_SLUG}] Proposal R1"
        body_prop = make_request_body(
            prose=f"{good_prop_binding}\nReview Target: ~/projects/demo/plan.md\nOutput Requirements: Return receipt."
        )
        bf = self.write_text("rb_prop.txt", body_prop)
        rc, lint_ok = self.run_cli("lint-envelope", "--body-file", bf, "--subject", subj, "--require-review-binding")
        self.assertEqual(rc, 0, lint_ok)
        self.assertEqual(
            lint_ok["review_binding"],
            {
                "review_id": review_id,
                "phase": "proposal",
                "round": 1,
                "target": commit_40,
                "proposal_sha256": prop_sha,
                "required_reviewers": ["dot", "grok"],
            },
        )

        # Valid impl binding with non-git and 64-hex commit
        body_impl = make_request_body(prose=f"{good_impl_binding}\nReview Target: ~/projects/demo")
        bf_impl = self.write_text("rb_impl.txt", body_impl)
        rc, lint_impl = self.run_cli("lint-envelope", "--body-file", bf_impl, "--subject", subj, "--require-review-binding")
        self.assertEqual(rc, 0, lint_impl)
        self.assertEqual(lint_impl["review_binding"]["proposal_sha256"], "none")

        # Negative Review-Binding-v1 cases
        bad_bindings = [
            good_prop_binding.replace("2026", "２０２６"),
            good_impl_binding.replace("phase=impl", "phase=batch1２"),
            good_prop_binding.replace("round=1", "round=" + "1" * 5000),
            # Extra whitespace / tab
            f"Review-Binding-v1  review_id={review_id} phase=proposal round=1 target=non-git proposal_sha256={prop_sha} required_reviewers=dot",
            f"Review-Binding-v1\treview_id={review_id} phase=proposal round=1 target=non-git proposal_sha256={prop_sha} required_reviewers=dot",
            # Reordered keys
            f"Review-Binding-v1 phase=proposal review_id={review_id} round=1 target=non-git proposal_sha256={prop_sha} required_reviewers=dot",
            # Duplicate key
            f"Review-Binding-v1 review_id={review_id} review_id={review_id} phase=proposal round=1 target=non-git proposal_sha256={prop_sha} required_reviewers=dot",
            # Leading zero round
            f"Review-Binding-v1 review_id={review_id} phase=proposal round=01 target=non-git proposal_sha256={prop_sha} required_reviewers=dot",
            # Round exceeds proposal cap 3
            f"Review-Binding-v1 review_id={review_id} phase=proposal round=4 target=non-git proposal_sha256={prop_sha} required_reviewers=dot",
            # Round exceeds impl cap 5
            f"Review-Binding-v1 review_id={review_id} phase=impl round=6 target=non-git proposal_sha256=none required_reviewers=dot",
            # Proposal missing sha256
            f"Review-Binding-v1 review_id={review_id} phase=proposal round=1 target=non-git proposal_sha256=none required_reviewers=dot",
            # Non-proposal with sha256 instead of none
            f"Review-Binding-v1 review_id={review_id} phase=impl round=1 target=non-git proposal_sha256={prop_sha} required_reviewers=dot",
            # Non-ascending required_reviewers
            f"Review-Binding-v1 review_id={review_id} phase=proposal round=1 target=non-git proposal_sha256={prop_sha} required_reviewers=grok,dot",
            # Duplicate reviewer
            f"Review-Binding-v1 review_id={review_id} phase=proposal round=1 target=non-git proposal_sha256={prop_sha} required_reviewers=dot,dot",
            # Recipient 'dot' missing from required_reviewers
            f"Review-Binding-v1 review_id={review_id} phase=proposal round=1 target=non-git proposal_sha256={prop_sha} required_reviewers=codex,grok",
            # Invalid role
            f"Review-Binding-v1 review_id={review_id} phase=proposal round=1 target=non-git proposal_sha256={prop_sha} required_reviewers=dot,duet",
            # Uppercase target
            f"Review-Binding-v1 review_id={review_id} phase=impl round=1 target={'A' * 40} proposal_sha256=none required_reviewers=dot",
        ]
        for idx, bad_line in enumerate(bad_bindings):
            p_bad = self.write_text(f"rb_bad_{idx}.txt", make_request_body(prose=f"{bad_line}\nDetails: test"))
            rc, res_bad = self.run_cli("lint-envelope", "--body-file", p_bad, "--subject", subj)
            self.assertEqual(rc, 2, f"expected failure for case {idx}: {bad_line}")

        # Duplicate Review-Binding prefix later in prose rejected
        dup_prose = make_request_body(prose=f"{good_prop_binding}\nMore text.\n{good_prop_binding}")
        rc, res_dup = self.run_cli("lint-envelope", "--body-file", self.write_text("rb_dup.txt", dup_prose), "--subject", subj)
        self.assertEqual(rc, 2, res_dup)

        # Missing Review-Binding fails when --require-review-binding is set, passes without it
        plain_body = make_request_body()
        p_plain = self.write_text("rb_plain.txt", plain_body)
        rc, _ = self.run_cli("lint-envelope", "--body-file", p_plain, "--subject", subj)
        self.assertEqual(rc, 0)
        rc, _ = self.run_cli("lint-envelope", "--body-file", p_plain, "--subject", subj, "--require-review-binding")
        self.assertEqual(rc, 2)

        # verify-sent extracts review_binding & internal_date_ms; record-send checks expected_body_sha256 & multi-To
        ledger = str(self.root / "rb_ledger.json")
        rc, _ = self.run_cli(
            "ledger", "init", "--ledger", ledger, "--task-slug", TASK_SLUG, "--task-kind", "review",
            "--owner-conversation-id", CONV_ID, "--peer-agent-id", "dot", "--peer-email", PEER_EMAIL,
            "--owner-email", OWNER_EMAIL, "--dispatch-date-minus-1d", "2026/12/24",
        )
        self.assertEqual(rc, 0)
        expected_sha = hashlib.sha256(body_prop.encode("utf-8")).hexdigest()
        rc, bs = self.run_cli(
            "ledger", "begin-send", "--ledger", ledger, "--request-id", REQ1, "--mode", "new",
            "--reply-policy", "reply-once", "--expected-body-sha256", "0" * 64,
            "--initiated-at", "2026-12-25T16:00:00Z",
        )
        self.assertEqual(rc, 0, bs)
        sent_msg = make_sent_gmail_json("msg_rb_1", subj, body_prop)
        sent_msg["internalDate"] = "1766678418000"
        rc, vs = self.run_cli(
            "verify-sent", "--gmail-json", self.write_json("sent_rb.json", sent_msg),
            "--expected-from-email", OWNER_EMAIL, "--expected-to-email", PEER_EMAIL,
            "--expected-subject", subj, "--expected-task-slug", TASK_SLUG, "--expected-request-id", REQ1,
            "--expected-from", "antigravity", "--expected-to", "dot", "--expected-mode", "new",
            "--expected-reply-policy", "reply-once", "--expected-body-sha256", expected_sha,
        )
        self.assertEqual(rc, 0, vs)
        self.assertEqual(vs["internal_date_ms"], 1766678418000)
        self.assertTrue(vs["single_recipient_verified"])
        self.assertEqual(vs["review_binding"]["review_id"], review_id)

        # Mismatched pending expected_body_sha256 MUST fail record-send!
        rc, rs_bad = self.run_cli("ledger", "record-send", "--ledger", ledger, "--verify-sent-json", self.write_json("vs_rb.json", vs))
        self.assertEqual(rc, 2, rs_bad)

        # Multi-To sent evidence MUST fail record-send!
        sent_multi = make_sent_gmail_json("msg_rb_multi", subj, body_prop, to_hdr=f"{PEER_EMAIL}, other@example.com")
        rc, vs_multi = self.run_cli(
            "verify-sent", "--gmail-json", self.write_json("sent_multi.json", sent_multi),
            "--expected-from-email", OWNER_EMAIL, "--expected-to-email", PEER_EMAIL,
            "--expected-subject", subj, "--expected-task-slug", TASK_SLUG, "--expected-request-id", REQ1,
            "--expected-from", "antigravity", "--expected-to", "dot", "--expected-mode", "new",
            "--expected-reply-policy", "reply-once", "--allow-multi-to",
        )
        self.assertEqual(rc, 0, vs_multi)
        self.assertFalse(vs_multi["single_recipient_verified"])
        rc, rs_multi = self.run_cli("ledger", "record-send", "--ledger", ledger, "--verify-sent-json", self.write_json("vs_multi.json", vs_multi))
        self.assertEqual(rc, 2, rs_multi)

    def test_grok_five_line_merged_header_and_safe_export(self) -> None:
        ledger, _, _ = self.init_and_send_r1(ledger_name="grok_export.json", mount_poller=False)
        r_subj = f"[DISPATCH][{TASK_SLUG}] Proposal R1 [receipt]"
        # 5-line merged Grok sample (line 1 merges protocol+kind; line 2 merges slug+req+irt+from) + intact HTML <pre>
        merged_body = (
            "protocol: agent-dispatch/v1 kind: receipt\n"
            f"task_slug: {TASK_SLUG} request_id: g_r1_rcpt in_reply_to: {REQ1} from: dot\n"
            "to: antigravity\n"
            "mode: new\n"
            "reply_policy: no-reply\n"
        )
        m_merged = make_receipt_gmail_json("rcpt_grok5", r_subj, merged_body)
        m_merged["payload"]["parts"][1]["body"]["data"] = b64url("<pre>" + make_receipt_body() + "</pre>")
        m_merged_p = self.write_json("m_merged.json", m_merged)
        s_merged = self.write_json("s_merged.json", [{"id": "rcpt_grok5", "threadId": "rcpt_grok5"}])

        out_file = self.root / "accepted_grok.txt"
        rc, vr_merged = self.run_cli(
            "verify-receipt", "--ledger", ledger, "--peer-email", PEER_EMAIL,
            "--search-json", s_merged, "--search-max", "50",
            "--gmail-json", m_merged_p, "--out-accepted-body", str(out_file),
        )
        # Original ok semantics preserved, file NOT created, line 1 error reported FIRST
        self.assertEqual(rc, 0, vr_merged)
        self.assertEqual(vr_merged["census_status"], "clean")
        self.assertEqual(vr_merged["dedup_status"], "none")
        self.assertIsNone(vr_merged["sole_receipt"])
        self.assertFalse(out_file.exists())
        msg_errs = vr_merged["messages"][0]["errors"]
        self.assertTrue(msg_errs, "expected parse errors on 5-line merged receipt")
        self.assertIn("line 1", msg_errs[0])
        self.assertIn("embedded second control header", msg_errs[0])

        # Mutual exclusion between --out-accepted-body and --out-body-dir
        rc, vr_mutex = self.run_cli(
            "verify-receipt", "--ledger", ledger, "--peer-email", PEER_EMAIL,
            "--search-json", s_merged, "--search-max", "50", "--gmail-json", m_merged_p,
            "--out-accepted-body", str(out_file), "--out-body-dir", str(self.root / "diag"),
        )
        self.assertEqual(rc, 2, vr_mutex)

        # Clean valid receipt exports 0600 file; invalid candidate in same batch suppresses export
        valid_body = make_receipt_body()
        m_valid = make_receipt_gmail_json("rcpt_ok", r_subj, valid_body)
        m_valid_p = self.write_json("m_ok.json", m_valid)
        s_mixed = self.write_json(
            "s_mixed.json", [{"id": "rcpt_ok", "threadId": "rcpt_ok"}, {"id": "rcpt_grok5", "threadId": "rcpt_grok5"}]
        )
        out_mixed = self.root / "accepted_mixed.txt"
        rc, vr_mixed = self.run_cli(
            "verify-receipt", "--ledger", ledger, "--peer-email", PEER_EMAIL,
            "--search-json", s_mixed, "--search-max", "50",
            "--gmail-json", m_valid_p, "--gmail-json", m_merged_p,
            "--out-accepted-body", str(out_mixed),
        )
        self.assertEqual(rc, 0, vr_mixed)
        self.assertFalse(out_mixed.exists(), "invalid candidate in batch must suppress --out-accepted-body")

        s_ok = self.write_json("s_ok.json", [{"id": "rcpt_ok", "threadId": "rcpt_ok"}])
        alternate = make_sent_gmail_json("another_sent", f"[DISPATCH][{TASK_SLUG}] Round 1 review",
                                         make_request_body(prose="Different target"))
        rc, mismatch = self.run_cli(
            "verify-receipt", "--ledger", ledger, "--peer-email", PEER_EMAIL,
            "--search-json", s_ok, "--search-max", "50", "--gmail-json", m_valid_p,
            "--original-sent-json", self.write_json("alternate.json", alternate),
            "--out-accepted-body", str(out_file),
        )
        self.assertEqual(rc, 2, mismatch)
        self.assertFalse(out_file.exists())
        out_ok = self.root / "accepted_ok.txt"
        rc, vr_ok = self.run_cli(
            "verify-receipt", "--ledger", ledger, "--peer-email", PEER_EMAIL,
            "--search-json", s_ok, "--search-max", "50", "--gmail-json", m_valid_p,
            "--out-accepted-body", str(out_ok),
        )
        self.assertEqual(rc, 0, vr_ok)
        self.assertTrue(out_ok.exists())
        self.assertEqual(out_ok.stat().st_mode & 0o777, 0o600)
        self.assertEqual(out_ok.read_text(encoding="utf-8"), valid_body)

        # File reuse rejected (O_EXCL)
        rc, vr_reuse = self.run_cli(
            "verify-receipt", "--ledger", ledger, "--peer-email", PEER_EMAIL,
            "--search-json", s_ok, "--search-max", "50", "--gmail-json", m_valid_p,
            "--out-accepted-body", str(out_ok),
        )
        self.assertEqual(rc, 2, vr_reuse)

        # Non-0700 parent dir rejected
        wide_dir = self.root / "wide_dir"
        wide_dir.mkdir(mode=0o755)
        wide_dir.chmod(0o755)
        rc, vr_wide = self.run_cli(
            "verify-receipt", "--ledger", ledger, "--peer-email", PEER_EMAIL,
            "--search-json", s_ok, "--search-max", "50", "--gmail-json", m_valid_p,
            "--out-accepted-body", str(wide_dir / "body.txt"),
        )
        self.assertEqual(rc, 2, vr_wide)
        self.assertFalse((wide_dir / "body.txt").exists())

        # Symlink target rejected
        link_out = self.root / "link_out.txt"
        link_out.symlink_to(self.root / "nonexistent_target.txt")
        rc, vr_link = self.run_cli(
            "verify-receipt", "--ledger", ledger, "--peer-email", PEER_EMAIL,
            "--search-json", s_ok, "--search-max", "50", "--gmail-json", m_valid_p,
            "--out-accepted-body", str(link_out),
        )
        self.assertEqual(rc, 2, vr_link)

        # --out-body-dir collision rejected (two IDs sanitizing to same filename)
        diag_dir = self.root / "diag_priv"
        diag_dir.mkdir(mode=0o700)
        m_c1 = make_receipt_gmail_json("id/a", r_subj, valid_body)
        m_c2 = make_receipt_gmail_json("id_a", r_subj, valid_body)
        rc, vr_col = self.run_cli(
            "verify-receipt", "--peer-email", PEER_EMAIL, "--original-sent-json",
            self.write_json("orig_col.json", make_sent_gmail_json("s_col", f"[DISPATCH][{TASK_SLUG}] T", make_request_body())),
            "--gmail-json", self.write_json("mc1.json", m_c1), "--gmail-json", self.write_json("mc2.json", m_c2),
            "--out-body-dir", str(diag_dir),
        )
        self.assertEqual(rc, 2, vr_col)
        self.assertEqual(vr_col.get("error_code"), "out_body_dir_collision")

    def test_accepted_receipt_pre_mount_early_stop_round_switch_and_negatives(self) -> None:
        review_id = "2026-12-26-demo_task-c3d4"
        prop_sha = "d" * 64
        r1_binding = (
            f"Review-Binding-v1 review_id={review_id} phase=proposal round=1 "
            f"target=non-git proposal_sha256={prop_sha} required_reviewers=dot,grok"
        )
        r2_binding = (
            f"Review-Binding-v1 review_id={review_id} phase=proposal round=2 "
            f"target=non-git proposal_sha256={'e' * 64} required_reviewers=dot,grok"
        )
        subj = f"[DISPATCH][{TASK_SLUG}] Proposal"
        r_subj = f"[DISPATCH][{TASK_SLUG}] Proposal [receipt]"

        # 1. Pre-mount (generation=0, poller_task_id=None, poller_phase=none) -> accepted-receipt succeeds
        ledger = str(self.root / "ar_premount.json")
        rc, _ = self.run_cli(
            "ledger", "init", "--ledger", ledger, "--task-slug", TASK_SLUG, "--task-kind", "review",
            "--owner-conversation-id", CONV_ID, "--peer-agent-id", "dot", "--peer-email", PEER_EMAIL,
            "--owner-email", OWNER_EMAIL, "--dispatch-date-minus-1d", "2026/12/24",
            "--enable-conditional-approved-poller-stop",
        )
        self.assertEqual(rc, 0)
        body1 = make_request_body(request_id=REQ1, mode="new", prose=f"{r1_binding}\nCheck plan.")
        sha1 = hashlib.sha256(body1.encode("utf-8")).hexdigest()
        rc, _ = self.run_cli(
            "ledger", "begin-send", "--ledger", ledger, "--request-id", REQ1, "--mode", "new",
            "--reply-policy", "reply-once", "--expected-body-sha256", sha1,
            "--initiated-at", "2026-12-25T16:00:00Z",
        )
        self.assertEqual(rc, 0)
        s1_msg = make_sent_gmail_json("sent_r1", subj, body1)
        s1_msg["internalDate"] = "1766678418000"
        rc, vs1 = self.run_cli(
            "verify-sent", "--gmail-json", self.write_json("s1.json", s1_msg),
            "--expected-from-email", OWNER_EMAIL, "--expected-to-email", PEER_EMAIL,
            "--expected-subject", subj, "--expected-task-slug", TASK_SLUG, "--expected-request-id", REQ1,
            "--expected-from", "antigravity", "--expected-to", "dot", "--expected-mode", "new",
            "--expected-reply-policy", "reply-once", "--expected-body-sha256", sha1,
        )
        self.assertEqual(rc, 0, vs1)
        for name in ("Cc", "Bcc"):
            copy = make_sent_gmail_json("sent_copy", subj, body1)
            copy["payload"]["headers"].append({"name": name, "value": "other@example.com"})
            rc, evidence = self.run_cli(
                "verify-sent", "--gmail-json", self.write_json("sent_copy.json", copy),
                "--expected-from-email", OWNER_EMAIL, "--expected-to-email", PEER_EMAIL,
                "--expected-subject", subj, "--expected-task-slug", TASK_SLUG, "--expected-request-id", REQ1,
                "--expected-from", "antigravity", "--expected-to", "dot", "--expected-mode", "new",
                "--expected-reply-policy", "reply-once",
            )
            self.assertFalse(evidence["single_recipient_verified"], name)
            self.assertEqual(rc, 2)
        missing = dict(vs1)
        del missing["single_recipient_verified"]
        rc, _ = self.run_cli("ledger", "record-send", "--ledger", ledger,
                             "--verify-sent-json", self.write_json("missing.json", missing))
        self.assertEqual(rc, 2)
        no_sha = json.loads(Path(ledger).read_text())
        del no_sha["pending_send"]["expected_body_sha256"]
        rc, _ = self.run_cli("ledger", "record-send", "--ledger", self.write_json("no_sha.json", no_sha),
                             "--verify-sent-json", self.write_json("vs1.json", vs1))
        self.assertEqual(rc, 2)
        rc, _ = self.run_cli("ledger", "record-send", "--ledger", ledger, "--verify-sent-json",
                             self.write_json("vs1.json", vs1), "--confirmed-at", "2026-12-25T16:00:22.500Z")
        self.assertEqual(rc, 0)

        # Clean empty poll with poll_id deduplication before receipt arrives
        rc, before = self.run_cli("stats", "--ledger", ledger, "--cutoff-utc", "2026-12-25T16:00:22.499Z")
        self.assertEqual(rc, 0, before)
        self.assertEqual(before["ledgers"]["overall"]["sample_count"], 0)
        self.assertEqual(before["ledgers"]["unconfirmed_pending_sends"], 1)
        s_empty = self.write_json("s_empty.json", [])
        rc, vr_empty = self.run_cli(
            "verify-receipt", "--ledger", ledger, "--peer-email", PEER_EMAIL,
            "--search-json", s_empty, "--search-max", "50",
        )
        self.assertEqual(rc, 0, vr_empty)
        vr_empty_p = self.write_json("vr_empty.json", vr_empty)
        rc, rr_e1 = self.run_cli("ledger", "record-receipt", "--ledger", ledger, "--verify-receipt-json", vr_empty_p, "--poll-id", "poll_1")
        self.assertEqual(rc, 0, rr_e1)
        self.assertFalse(rr_e1["newly_accepted"])
        rc, rr_e2 = self.run_cli("ledger", "record-receipt", "--ledger", ledger, "--verify-receipt-json", vr_empty_p, "--poll-id", "poll_1")
        self.assertEqual(rc, 0, rr_e2)
        self.assertEqual(rr_e2["receipt"]["empty_poll_count"], 1)

        # Reject generation=None in verify-receipt binding
        vr_bad_gen = dict(vr_empty)
        vr_bad_gen["ledger_binding"] = dict(vr_empty["ledger_binding"], generation=None)
        rc, _ = self.run_cli("ledger", "record-receipt", "--ledger", ledger, "--verify-receipt-json", self.write_json("vr_bad_gen.json", vr_bad_gen))
        self.assertEqual(rc, 2)

        # Receipt arrives BEFORE poller mount (generation=0) with negative arrival delta -> still accepted, anomaly flagged!
        rcpt1_body = make_receipt_body(in_reply_to=REQ1, verdict_line="review_verdict: approved")
        m_r1 = make_receipt_gmail_json("rcpt_r1", r_subj, rcpt1_body)
        m_r1["internalDate"] = "1766678410000"  # 8s earlier than sent_internal_date_ms -> negative_arrival_delta
        m_r1_p = self.write_json("m_r1.json", m_r1)
        s_r1 = self.write_json("s_r1.json", [{"id": "rcpt_r1", "threadId": "rcpt_r1"}])
        out_r1 = self.root / "accepted_r1.txt"
        rc, vr1 = self.run_cli(
            "verify-receipt", "--ledger", ledger, "--peer-email", PEER_EMAIL,
            "--search-json", s_r1, "--search-max", "50", "--gmail-json", m_r1_p,
            "--out-accepted-body", str(out_r1),
        )
        self.assertEqual(rc, 0, vr1)
        self.assertEqual(vr1["ledger_binding"]["generation"], 0)
        self.assertIsNone(vr1["ledger_binding"]["poller_task_id"])
        vr1_p = self.write_json("vr1.json", vr1)
        # A poll racing cancellation must never accept late mail, mark conflict, or inflate accepted_count.
        cancelled = self.write_json("cancelled.json", json.loads(Path(ledger).read_text()))
        other_cancel = make_receipt_gmail_json("other_cancel", r_subj, make_receipt_body(in_reply_to=REQ1))
        rc, conflict_vr = self.run_cli(
            "verify-receipt", "--ledger", cancelled, "--peer-email", PEER_EMAIL,
            "--search-json", self.write_json("cancel_conf_s.json", [{"id": "rcpt_r1"}, {"id": "other_cancel"}]),
            "--search-max", "50", "--gmail-json", m_r1_p,
            "--gmail-json", self.write_json("other_cancel.json", other_cancel),
        )
        self.assertEqual(rc, 2)
        self.assertEqual(conflict_vr["dedup_status"], "conflict")
        conflict_vr_p = self.write_json("cancel_conf_vr.json", conflict_vr)
        for operation in ("begin-cancel", "finalize-cancel"):
            self.assertEqual(self.run_cli("ledger", operation, "--ledger", cancelled)[0], 0)
            before = Path(cancelled).read_bytes()
            for vr_path in (vr1_p, conflict_vr_p):
                rc, _ = self.run_cli("ledger", "record-receipt", "--ledger", cancelled, "--verify-receipt-json", vr_path)
                self.assertEqual(rc, 2)
                self.assertEqual(Path(cancelled).read_bytes(), before)
        cancelled_body = self.root / "cancelled.txt"
        rc, _ = self.run_cli(
            "verify-receipt", "--ledger", cancelled, "--peer-email", PEER_EMAIL, "--search-json", s_r1,
            "--search-max", "50", "--gmail-json", m_r1_p, "--out-accepted-body", str(cancelled_body),
        )
        self.assertEqual(rc, 0)
        self.assertFalse(cancelled_body.exists())
        _, stats = self.run_cli("stats", "--ledger", cancelled)
        self.assertEqual(stats["ledgers"]["overall"]["status_breakdown"], {"cancelled": 1})

        # A bad candidate in a formal review must not poison the first clean proof.
        bad = make_receipt_gmail_json("bad", r_subj, "malformed")
        rc, mixed = self.run_cli(
            "verify-receipt", "--ledger", ledger, "--peer-email", PEER_EMAIL,
            "--search-json", self.write_json("mix_s.json", [{"id": "rcpt_r1"}, {"id": "bad"}]),
            "--search-max", "50", "--gmail-json", m_r1_p, "--gmail-json", self.write_json("bad.json", bad),
        )
        self.assertEqual(rc, 0)
        mixed_path = self.write_json("mix_vr.json", mixed)
        rc, held = self.run_cli("ledger", "record-receipt", "--ledger", ledger,
                                "--verify-receipt-json", mixed_path,
                                "--observed-at", "2026-12-25T16:05:00Z", "--poll-id", "mixed")
        self.assertEqual(rc, 0, held)
        self.assertFalse(held["newly_accepted"])
        self.assertEqual(held["status"], "deferred")
        self.assertIsNone(held["receipt"]["accepted_message_id"])
        self.assertNotIn("acceptance_proof", held["receipt"])
        # A different later reply still competes with the deferred candidate.
        fork = self.write_json("deferred.json", json.loads(Path(ledger).read_text()))
        other = make_receipt_gmail_json("other", r_subj, make_receipt_body(in_reply_to=REQ1))
        rc, competing = self.run_cli(
            "verify-receipt", "--ledger", fork, "--peer-email", PEER_EMAIL,
            "--search-json", self.write_json("other_s.json", [{"id": "other"}]),
            "--search-max", "50", "--gmail-json", self.write_json("other.json", other),
        )
        self.assertEqual(rc, 2)
        self.assertEqual(competing["dedup_status"], "conflict")
        rc, result = self.run_cli("ledger", "record-receipt", "--ledger", fork,
                                  "--verify-receipt-json", self.write_json("other_vr.json", competing))
        self.assertTrue(result["has_conflict"])
        rc, clean = self.run_cli(
            "verify-receipt", "--ledger", ledger, "--peer-email", PEER_EMAIL,
            "--search-json", s_r1, "--search-max", "50", "--gmail-json", m_r1_p,
        )
        self.assertEqual(rc, 0)
        self.assertEqual(clean, vr1)
        rc, rr1 = self.run_cli(
            "ledger", "record-receipt", "--ledger", ledger, "--verify-receipt-json", vr1_p,
            "--observed-at", "2026-12-25T16:06:00Z", "--poll-id", "match",
        )
        self.assertEqual(rc, 0, rr1)
        self.assertEqual(rr1["receipt"]["timing_anomaly"], "negative_arrival_delta")
        self.assertEqual(rr1["receipt"]["acceptance_proof"]["recorded_generation"], 0)

        self.assertNotEqual(rr1["receipt"]["accepted_at_utc"], rr1["receipt"]["first_observed_at_utc"])
        self.assertEqual(rr1["receipt"]["accepted_at_utc"], rr1["receipt"]["acceptance_proof"]["accepted_at_utc"])

        # accepted-receipt succeeds at generation=0
        rc, ar1 = self.run_cli(
            "accepted-receipt", "--ledger", ledger, "--verify-receipt-json", vr1_p,
            "--body-file", str(out_r1), "--expected-reviewer", "dot",
            "--expected-task-slug", TASK_SLUG, "--expected-request-id", REQ1,
        )
        self.assertEqual(rc, 0, ar1)
        self.assertEqual(ar1["proof_schema_version"], "accepted-receipt-v1")
        self.assertEqual(ar1["recorded_generation"], 0)
        self.assertEqual(ar1["review_verdict"], "approved")
        self.assertNotIn("peer_email", ar1)
        self.assertNotIn("owner_email", ar1)

        # Even a consistent edited snapshot cannot create a missing trusted opt-in.
        forged = json.loads(Path(ledger).read_text())
        raw = json.loads(Path(vr1_p).read_text())
        entry = forged["receipts"][REQ1]
        proof = entry["acceptance_proof"]
        for item in [entry, proof, raw["sole_receipt"], *raw["messages"]]:
            item["source_trust"] = "source_verified"
        proof["verify_receipt_canonical_sha256"] = hashlib.sha256(
            json.dumps(raw, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()
        ).hexdigest()
        rc, bad_proof = self.run_cli(
            "accepted-receipt", "--ledger", self.write_json("forged.json", forged),
            "--verify-receipt-json", self.write_json("forged_vr.json", raw),
            "--body-file", str(out_r1), "--expected-reviewer", "dot",
            "--expected-task-slug", TASK_SLUG, "--expected-request-id", REQ1,
        )
        self.assertEqual(rc, 2)
        self.assertIn("receipt trust is inconsistent with ledger authorization or authentication", bad_proof["errors"])

        # Invalid --poll-id must fail closed instead of silently dropping poll telemetry.
        rc, bad_pid = self.run_cli(
            "ledger", "record-receipt", "--ledger", ledger, "--verify-receipt-json", vr1_p,
            "--poll-id", "bad poll id",
        )
        self.assertEqual(rc, 2)
        self.assertIn("invalid --poll-id", bad_pid["errors"][0])

        # Subsequent duplicate/empty poll does NOT overwrite first acceptance_proof or timestamps
        rc, _ = self.run_cli(
            "ledger", "record-receipt", "--ledger", ledger, "--verify-receipt-json", vr1_p,
            "--observed-at", "2026-12-25T16:10:00Z", "--poll-id", "again",
        )
        self.assertEqual(rc, 0)
        rc, sh = self.run_cli("ledger", "show", "--ledger", ledger)
        self.assertEqual(sh["ledger"]["receipts"][REQ1]["first_observed_at_utc"], "2026-12-25T16:05:00Z")
        rc, stats = self.run_cli("stats", "--ledger", ledger)
        self.assertEqual(rc, 0, stats)
        totals = stats["ledgers"]["overall"]
        self.assertEqual(totals["total_empty_polls"], 1)
        self.assertEqual(totals["logged_polls"]["distinct_searches"], 4)
        self.assertEqual(totals["logged_polls"]["rejected_candidates"], 1)
        self.assertEqual(totals["logged_polls"]["duplicate_hits"], 1)
        self.assertNotIn("poll_1", json.dumps(stats))
        rc, stats = self.run_cli("stats", "--ledger", ledger, "--cutoff-utc", "2099-01-01T00:00:00Z")
        self.assertEqual(rc, 0, stats)
        self.assertIn("undated_completed_polls", stats["ledgers"]["cutoff_limitations"])
        self.assertIsNone(stats["ledgers"]["overall"]["logged_polls"]["distinct_searches"])

        # 2. Switch to Round 2 (and mount poller -> generation=1); historical Round 1 accepted-receipt STILL succeeds!
        body2 = make_request_body(request_id=REQ2, mode="followup", prose=f"{r2_binding}\nCheck v2.")
        sha2 = hashlib.sha256(body2.encode("utf-8")).hexdigest()
        rc, _ = self.run_cli(
            "ledger", "begin-send", "--ledger", ledger, "--request-id", REQ2, "--mode", "followup",
            "--reply-policy", "reply-once", "--expected-body-sha256", sha2,
            "--initiated-at", "0001-01-01T00:00:00+01:00",
        )
        self.assertEqual(rc, 0)
        self.assertIsNone(json.loads(Path(ledger).read_text())["pending_send"]["initiated_at_utc"])
        s2_msg = make_sent_gmail_json("sent_r2", subj, body2)
        s2_msg["internalDate"] = "1766679000000"
        rc, vs2 = self.run_cli(
            "verify-sent", "--gmail-json", self.write_json("s2.json", s2_msg),
            "--expected-from-email", OWNER_EMAIL, "--expected-to-email", PEER_EMAIL,
            "--expected-subject", subj, "--expected-task-slug", TASK_SLUG, "--expected-request-id", REQ2,
            "--expected-from", "antigravity", "--expected-to", "dot", "--expected-mode", "followup",
            "--expected-reply-policy", "reply-once", "--expected-body-sha256", sha2,
        )
        self.assertEqual(rc, 0, vs2)
        rc, _ = self.run_cli("ledger", "record-send", "--ledger", ledger, "--verify-sent-json", self.write_json("vs2.json", vs2))
        self.assertEqual(rc, 0)
        rc, _ = self.run_cli("ledger", "begin-poller-transition", "--ledger", ledger, "--state", "pending_mount", "--purpose", "initial_delay")
        self.assertEqual(rc, 0)
        rc, _ = self.run_cli("ledger", "commit-poller", "--ledger", ledger, "--action", "mounted", "--poller-task-id", "poller_r2", "--poller-phase", "initial_delay")
        self.assertEqual(rc, 0)

        # Historical Round 1 proof STILL valid after Round 2 switch & gen=1!
        rc, ar1_hist = self.run_cli(
            "accepted-receipt", "--ledger", ledger, "--verify-receipt-json", vr1_p,
            "--body-file", str(out_r1), "--expected-reviewer", "dot",
            "--expected-task-slug", TASK_SLUG, "--expected-request-id", REQ1,
        )
        self.assertEqual(rc, 0, ar1_hist)
        self.assertEqual(ar1_hist["recorded_generation"], 0)
        self.assertEqual(ar1_hist["transport_round"], 1)

        # An accepted R1 must not remain usable after a conflicting late R1 in R2's census.
        fork = self.write_json("late.json", json.loads(Path(ledger).read_text()))
        late = make_receipt_gmail_json("late_r1", r_subj, make_receipt_body(
            in_reply_to=REQ1, verdict_line="review_verdict: changes_requested"))
        for limit, status in (("2", "uncertain"), ("50", "conflict")):
            rc, scan = self.run_cli(
                "verify-receipt", "--ledger", fork, "--peer-email", PEER_EMAIL,
                "--search-json", self.write_json("late_search.json", [{"id": "rcpt_r1"}, {"id": "late_r1"}]),
                "--search-max", limit, "--gmail-json", self.write_json("late_get.json", late),
            )
            self.assertEqual(scan["dedup_status"], status)
            rc, _ = self.run_cli("ledger", "record-receipt", "--ledger", fork,
                                 "--verify-receipt-json", self.write_json("late_scan.json", scan))
            self.assertEqual(rc, 2 if status == "uncertain" else 0)
            rc, _ = self.run_cli("accepted-receipt", "--ledger", fork, "--verify-receipt-json", vr1_p,
                                 "--body-file", str(out_r1), "--expected-reviewer", "dot",
                                 "--expected-task-slug", TASK_SLUG, "--expected-request-id", REQ1)
            self.assertEqual(rc, 0 if status == "uncertain" else 2)
        state = json.loads(Path(fork).read_text())
        self.assertEqual(state["receipts"][REQ1]["status"], "conflict")
        self.assertEqual(state["receipts"][REQ1]["conflicts"][0]["message_id"], "late_r1")
        self.assertNotIn(REQ2, state["receipts"])

        # First-poll competing receipts on an unrecorded current round MUST persist ledger["receipts"][REQ1] with conflicts!
        l_first_conf, _, _ = self.init_and_send_r1(ledger_name="first_poll_conf.json", mount_poller=False)
        m_fc1 = make_receipt_gmail_json("fc_1", r_subj, make_receipt_body(in_reply_to=REQ1, request_id="fc_r1", verdict_line="review_verdict: approved"))
        m_fc2 = make_receipt_gmail_json("fc_2", r_subj, make_receipt_body(in_reply_to=REQ1, request_id="fc_r2", verdict_line="review_verdict: changes_requested"))
        rc, vr_fc = self.run_cli(
            "verify-receipt", "--ledger", l_first_conf, "--peer-email", PEER_EMAIL,
            "--search-json", self.write_json("fc_search.json", [{"id": "fc_1"}, {"id": "fc_2"}]),
            "--search-max", "50",
            "--gmail-json", self.write_json("fc_1.json", m_fc1),
            "--gmail-json", self.write_json("fc_2.json", m_fc2),
        )
        self.assertEqual(rc, 2)
        self.assertEqual(vr_fc["dedup_status"], "conflict")
        rc, _ = self.run_cli("ledger", "record-receipt", "--ledger", l_first_conf, "--verify-receipt-json", self.write_json("vr_fc.json", vr_fc))
        self.assertEqual(rc, 0)
        fc_state = json.loads(Path(l_first_conf).read_text())
        self.assertTrue(fc_state["has_conflict"])
        self.assertIn(REQ1, fc_state["receipts"])
        self.assertEqual(fc_state["receipts"][REQ1]["status"], "conflict")
        self.assertEqual(len(fc_state["receipts"][REQ1]["conflicts"]), 2)

        # Two complete reads can both finish before either writer takes the lock.
        race, _, _ = self.init_and_send_r1(ledger_name="split_poll.json", mount_poller=False)
        scans = []
        for msg in (m_fc1, m_fc2):
            mid = msg["id"]
            rc, scan = self.run_cli(
                "verify-receipt", "--ledger", race, "--peer-email", PEER_EMAIL,
                "--search-json", self.write_json(f"{mid}_search.json", [{"id": mid}]),
                "--search-max", "50", "--gmail-json", self.write_json(f"{mid}.json", msg),
            )
            self.assertEqual(rc, 0, scan)
            self.assertEqual(scan["dedup_status"], "new")
            scans.append(scan)
        for idx, scan in enumerate(scans):
            rc, result = self.run_cli(
                "ledger", "record-receipt", "--ledger", race,
                "--verify-receipt-json", self.write_json(f"split_{idx}.json", scan),
            )
            self.assertEqual(rc, 0, result)
            state = json.loads(Path(race).read_text())
            if idx == 0:
                first_proof = state["receipts"][REQ1]["acceptance_proof"]
        entry = state["receipts"][REQ1]
        self.assertTrue(state["has_conflict"])
        self.assertEqual(entry["status"], "conflict")
        self.assertEqual(entry["acceptance_proof"], first_proof)
        self.assertEqual(entry["conflicts"], [
            {k: scans[1]["sole_receipt"][k] for k in ("message_id", "content_sha256", "source_trust")}
        ])
        self.assertTrue(result["has_conflict"])

        # Round 2 accepted -> early stop (stage_a_skipped_approved) -> closure -> accepted-receipt STILL valid!
        rcpt2_body = make_receipt_body(in_reply_to=REQ2, request_id="r2_rcpt_1", verdict_line="review_verdict: approved")
        m_r2 = make_receipt_gmail_json("rcpt_r2", r_subj, rcpt2_body)
        m_r2["internalDate"] = "1766679200000"
        m_r2_p = self.write_json("m_r2.json", m_r2)
        s_r2 = self.write_json("s_r2.json", [{"id": "rcpt_r1", "threadId": "rcpt_r1"}, {"id": "rcpt_r2", "threadId": "rcpt_r2"}])
        out_r2 = self.root / "accepted_r2.txt"
        rc, vr2 = self.run_cli(
            "verify-receipt", "--ledger", ledger, "--peer-email", PEER_EMAIL,
            "--search-json", s_r2, "--search-max", "50", "--gmail-json", m_r2_p,
            "--out-accepted-body", str(out_r2),
        )
        self.assertEqual(rc, 0, vr2)
        vr2_p = self.write_json("vr2.json", vr2)
        rc, _ = self.run_cli("ledger", "record-receipt", "--ledger", ledger, "--verify-receipt-json", vr2_p)
        self.assertEqual(rc, 0)
        rc, _ = self.run_cli("ledger", "commit-poller", "--ledger", ledger, "--action", "stage_a_skipped_approved", "--verify-receipt-json", vr2_p)
        self.assertEqual(rc, 0)

        # Post-early-stop accepted-receipt for R2 succeeds!
        rc, ar2_early = self.run_cli(
            "accepted-receipt", "--ledger", ledger, "--verify-receipt-json", vr2_p,
            "--body-file", str(out_r2), "--expected-reviewer", "dot",
            "--expected-task-slug", TASK_SLUG, "--expected-request-id", REQ2,
        )
        self.assertEqual(rc, 0, ar2_early)
        self.assertEqual(ar2_early["recorded_generation"], 1)

        # Closure census & finalize-closure -> accepted-receipt STILL succeeds!
        rc, cc2 = self.run_cli(
            "verify-receipt", "--ledger", ledger, "--peer-email", PEER_EMAIL,
            "--search-json", s_r2, "--search-max", "50", "--gmail-json", m_r2_p, "--closure-census",
        )
        self.assertEqual(rc, 0, cc2)
        rc, _ = self.run_cli(
            "ledger", "begin-closure", "--ledger", ledger, "--closure-kind", "approved_review",
            "--notice-state", "skipped_by_user", "--closure-census-json", self.write_json("cc2.json", cc2),
        )
        self.assertEqual(rc, 0)
        rc, _ = self.run_cli("ledger", "finalize-closure", "--ledger", ledger)
        self.assertEqual(rc, 0)
        rc, ar2_closed = self.run_cli(
            "accepted-receipt", "--ledger", ledger, "--verify-receipt-json", vr2_p,
            "--body-file", str(out_r2), "--expected-reviewer", "dot",
            "--expected-task-slug", TASK_SLUG, "--expected-request-id", REQ2,
        )
        self.assertEqual(rc, 0, ar2_closed)

        # Negatives: tampered body, wrong reviewer, tampered vr, legacy ledger missing binding/expected_sha, cancelled ledger
        swapped_body = self.write_text("swapped.txt", rcpt2_body + "tampered\n")
        rc, _ = self.run_cli(
            "accepted-receipt", "--ledger", ledger, "--verify-receipt-json", vr2_p,
            "--body-file", swapped_body, "--expected-reviewer", "dot",
            "--expected-task-slug", TASK_SLUG, "--expected-request-id", REQ2,
        )
        self.assertEqual(rc, 2)
        rc, _ = self.run_cli(
            "accepted-receipt", "--ledger", ledger, "--verify-receipt-json", vr2_p,
            "--body-file", str(out_r2), "--expected-reviewer", "grok",
            "--expected-task-slug", TASK_SLUG, "--expected-request-id", REQ2,
        )
        self.assertEqual(rc, 2)
        vr2_tampered = dict(vr2, census_reasons=["tampered"])
        rc, _ = self.run_cli(
            "accepted-receipt", "--ledger", ledger, "--verify-receipt-json", self.write_json("vr2_t.json", vr2_tampered),
            "--body-file", str(out_r2), "--expected-reviewer", "dot",
            "--expected-task-slug", TASK_SLUG, "--expected-request-id", REQ2,
        )
        self.assertEqual(rc, 2)

        # Legacy ledger without expected_body_sha256 / Review-Binding-v1 rejected by accepted-receipt
        l_leg, _, _ = self.init_and_send_r1(ledger_name="ar_legacy.json", mount_poller=False)
        out_leg = self.root / "accepted_leg.txt"
        rc, vr_leg = self.run_cli(
            "verify-receipt", "--ledger", l_leg, "--peer-email", PEER_EMAIL,
            "--search-json", s_r1, "--search-max", "50", "--gmail-json", m_r1_p,
            "--out-accepted-body", str(out_leg),
        )
        self.assertEqual(rc, 0, vr_leg)
        vr_leg_p = self.write_json("vr_leg.json", vr_leg)
        rc, _ = self.run_cli("ledger", "record-receipt", "--ledger", l_leg, "--verify-receipt-json", vr_leg_p)
        self.assertEqual(rc, 0)
        rc, ar_leg = self.run_cli(
            "accepted-receipt", "--ledger", l_leg, "--verify-receipt-json", vr_leg_p,
            "--body-file", str(out_leg), "--expected-reviewer", "dot",
            "--expected-task-slug", TASK_SLUG, "--expected-request-id", REQ1,
        )
        self.assertEqual(rc, 2, ar_leg)

        # Cancelled ledger rejected by accepted-receipt
        raw_cancelled = json.loads(Path(ledger).read_text(encoding="utf-8"))
        raw_cancelled["cancel_requested"] = True
        raw_cancelled["task_state"] = "cancelled"
        l_canc = self.write_json("ar_cancelled.json", raw_cancelled)
        rc, ar_canc = self.run_cli(
            "accepted-receipt", "--ledger", l_canc, "--verify-receipt-json", vr2_p,
            "--body-file", str(out_r2), "--expected-reviewer", "dot",
            "--expected-task-slug", TASK_SLUG, "--expected-request-id", REQ2,
        )
        self.assertEqual(rc, 2, ar_canc)

    def test_flock_mutual_exclusion_concurrency_and_parallel_ledger_root(self) -> None:
        import fcntl
        import os

        # 1. Parallel --ledger-root maps same task_slug + different peers to distinct ledgers; duplicate key blocked
        lroot = self.root / "parallel_ledgers"
        lroot.mkdir(mode=0o700)
        grok_email = "grok@x.ai"
        rc, init_dot = self.run_cli(
            "ledger", "init", "--ledger-root", str(lroot), "--task-slug", TASK_SLUG, "--task-kind", "review",
            "--owner-conversation-id", CONV_ID, "--peer-agent-id", "dot", "--peer-email", PEER_EMAIL,
            "--owner-email", OWNER_EMAIL, "--dispatch-date-minus-1d", "2026/12/24", "--group-id", "grp_dual_1",
        )
        self.assertEqual(rc, 0, init_dot)
        rc, init_grok = self.run_cli(
            "ledger", "init", "--ledger-root", str(lroot), "--task-slug", TASK_SLUG, "--task-kind", "review",
            "--owner-conversation-id", CONV_ID, "--peer-agent-id", "grok", "--peer-email", grok_email,
            "--owner-email", OWNER_EMAIL, "--dispatch-date-minus-1d", "2026/12/24", "--group-id", "grp_dual_1",
        )
        self.assertEqual(rc, 0, init_grok)
        self.assertNotEqual(init_dot["ledger_path"], init_grok["ledger_path"])

        # Cross-session hijack on same (peer_email, task_slug) rejected
        rc, hijack = self.run_cli(
            "ledger", "init", "--ledger-root", str(lroot), "--task-slug", TASK_SLUG, "--task-kind", "review",
            "--owner-conversation-id", "conv-other-9999", "--peer-agent-id", "dot", "--peer-email", PEER_EMAIL.upper(),
            "--owner-email", OWNER_EMAIL, "--dispatch-date-minus-1d", "2026/12/24",
        )
        self.assertEqual(rc, 2, hijack)

        # ledger path helper matches init ledger_path
        rc, p_out = self.run_cli("ledger", "path", "--ledger-root", str(lroot), "--peer-email", PEER_EMAIL.upper(), "--task-slug", TASK_SLUG)
        self.assertEqual(rc, 0, p_out)
        self.assertEqual(p_out["ledger_path"], init_dot["ledger_path"])

        # 2. Explicit flock contention: LOCK_EX blocks read (show) and write (begin-send) with exit 3 & ledger_busy
        dot_ledger = Path(init_dot["ledger_path"])
        lock_file = dot_ledger.parent / f".{dot_ledger.name}.lock"
        self.assertTrue(lock_file.exists())
        self.assertEqual(lock_file.stat().st_mode & 0o777, 0o600)

        fd = os.open(str(lock_file), os.O_RDWR)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            rc_w, out_w = self.run_cli(
                "ledger", "begin-send", "--owner-conversation-id", CONV_ID, "--ledger", str(dot_ledger), "--request-id", REQ1,
                "--mode", "new", "--reply-policy", "reply-once",
            )
            self.assertEqual(rc_w, 3, out_w)
            self.assertEqual(out_w.get("error_code"), "ledger_busy")

            rc_r, out_r = self.run_cli("ledger", "show", "--ledger", str(dot_ledger))
            self.assertEqual(rc_r, 3, out_r)
            self.assertEqual(out_r.get("error_code"), "ledger_busy")

            # Downgrade to LOCK_SH: read succeeds, write still exits 3 (ledger_busy)
            fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
            rc_r2, out_r2 = self.run_cli("ledger", "show", "--ledger", str(dot_ledger))
            self.assertEqual(rc_r2, 0, out_r2)
            rc_w2, out_w2 = self.run_cli(
                "ledger", "begin-send", "--owner-conversation-id", CONV_ID, "--ledger", str(dot_ledger), "--request-id", REQ1,
                "--mode", "new", "--reply-policy", "reply-once",
            )
            self.assertEqual(rc_w2, 3, out_w2)
            self.assertEqual(out_w2.get("error_code"), "ledger_busy")
        finally:
            os.close(fd)

        # 3. Lock holder abnormal termination (SIGKILL) releases flock automatically
        holder_code = (
            "import fcntl, os, sys, time\n"
            "fd = os.open(sys.argv[1], os.O_RDWR)\n"
            "fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)\n"
            "print('LOCKED', flush=True)\n"
            "time.sleep(30)\n"
        )
        holder = subprocess.Popen(
            [sys.executable, "-c", holder_code, str(lock_file)],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            self.assertEqual(holder.stdout.readline().strip(), "LOCKED")
            rc_busy, _ = self.run_cli("ledger", "show", "--ledger", str(dot_ledger))
            self.assertEqual(rc_busy, 3)
            holder.kill()
            holder.wait(timeout=5)
        finally:
            if holder.poll() is None:
                holder.kill()
                holder.wait(timeout=5)
            if holder.stdout:
                holder.stdout.close()
            if holder.stderr:
                holder.stderr.close()
        rc_after_kill, _ = self.run_cli("ledger", "show", "--ledger", str(dot_ledger))
        self.assertEqual(rc_after_kill, 0)

        # 4. Synchronized two-process race on SAME ledger: one wins, pending_send never overwritten; separate ledgers keep BOTH
        race_script = (
            "import os, subprocess, sys, time\n"
            "ready_file, go_file = sys.argv[1], sys.argv[2]\n"
            "cmd = sys.argv[3:]\n"
            "open(ready_file, 'w').close()\n"
            "while not os.path.exists(go_file):\n"
            "    time.sleep(0.005)\n"
            "p = subprocess.run(cmd, capture_output=True, text=True)\n"
            "sys.stdout.write(p.stdout)\n"
            "sys.exit(p.returncode)\n"
        )
        go_same = self.root / "go_same"
        rdy1, rdy2 = self.root / "rdy1", self.root / "rdy2"
        p1 = subprocess.Popen(
            [
                sys.executable, "-c", race_script, str(rdy1), str(go_same),
                sys.executable, str(TOOL), "ledger", "begin-send", "--owner-conversation-id", CONV_ID, "--ledger", str(dot_ledger),
                "--request-id", "race_a_111111", "--mode", "new", "--reply-policy", "reply-once",
            ],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        p2 = subprocess.Popen(
            [
                sys.executable, "-c", race_script, str(rdy2), str(go_same),
                sys.executable, str(TOOL), "ledger", "begin-send", "--owner-conversation-id", CONV_ID, "--ledger", str(dot_ledger),
                "--request-id", "race_b_222222", "--mode", "new", "--reply-policy", "reply-once",
            ],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        while not (rdy1.exists() and rdy2.exists()):
            pass
        go_same.write_text("go", encoding="utf-8")
        out1, _ = p1.communicate(timeout=10)
        out2, _ = p2.communicate(timeout=10)
        rcs = sorted([p1.returncode, p2.returncode])
        self.assertEqual(rcs[0], 0, f"expected one winner: {out1} / {out2}")
        self.assertIn(rcs[1], {2, 3}, f"expected loser to fail with 2 or 3: {out1} / {out2}")
        winner_req = "race_a_111111" if p1.returncode == 0 else "race_b_222222"
        rc_sh, sh_dot = self.run_cli("ledger", "show", "--ledger", str(dot_ledger))
        self.assertEqual(rc_sh, 0)
        self.assertEqual(sh_dot["ledger"]["pending_send"]["request_id"], winner_req)

        # Control: two separate ledgers (dot already has pending, grok gets its own concurrently) both preserved
        grok_ledger = Path(init_grok["ledger_path"])
        rc_g, _ = self.run_cli(
            "ledger", "begin-send", "--owner-conversation-id", CONV_ID, "--ledger", str(grok_ledger),
            "--request-id", "grok_r1_333333", "--mode", "new", "--reply-policy", "reply-once",
        )
        self.assertEqual(rc_g, 0)
        rc_shg, sh_grok = self.run_cli("ledger", "show", "--ledger", str(grok_ledger))
        self.assertEqual(rc_shg, 0)
        self.assertEqual(sh_grok["ledger"]["pending_send"]["request_id"], "grok_r1_333333")

        # Concurrent init on same key: strictly 1 succeeds
        go_init = self.root / "go_init"
        ir1, ir2 = self.root / "ir1", self.root / "ir2"
        pi1 = subprocess.Popen(
            [
                sys.executable, "-c", race_script, str(ir1), str(go_init),
                sys.executable, str(TOOL), "ledger", "init", "--ledger-root", str(lroot),
                "--task-slug", "concurrent_init_slug", "--task-kind", "review",
                "--owner-conversation-id", CONV_ID, "--peer-agent-id", "dot", "--peer-email", PEER_EMAIL,
                "--owner-email", OWNER_EMAIL, "--dispatch-date-minus-1d", "2026/12/24",
            ],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        pi2 = subprocess.Popen(
            [
                sys.executable, "-c", race_script, str(ir2), str(go_init),
                sys.executable, str(TOOL), "ledger", "init", "--ledger-root", str(lroot),
                "--task-slug", "concurrent_init_slug", "--task-kind", "review",
                "--owner-conversation-id", "conv-other-2", "--peer-agent-id", "dot", "--peer-email", PEER_EMAIL,
                "--owner-email", OWNER_EMAIL, "--dispatch-date-minus-1d", "2026/12/24",
            ],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        while not (ir1.exists() and ir2.exists()):
            pass
        go_init.write_text("go", encoding="utf-8")
        pi1.communicate(timeout=10)
        pi2.communicate(timeout=10)
        init_rcs = sorted([pi1.returncode, pi2.returncode])
        self.assertEqual(init_rcs[0], 0)
        self.assertIn(init_rcs[1], {2, 3})

        # 5. Symlink ledger / symlink lock / bad lock mode rejected
        sym_ledger = self.root / "sym_ledger.json"
        sym_ledger.symlink_to(dot_ledger)
        rc_sym, _ = self.run_cli("ledger", "show", "--ledger", str(sym_ledger))
        self.assertEqual(rc_sym, 2)

        bad_lock_ledger = self.root / "bad_lock.json"
        bad_lock_file = self.root / ".bad_lock.json.lock"
        bad_lock_file.symlink_to(dot_ledger)
        rc_symlock, _ = self.run_cli(
            "ledger", "init", "--ledger", str(bad_lock_ledger), "--task-slug", "bad_lock_slug",
            "--task-kind", "review", "--owner-conversation-id", CONV_ID, "--peer-agent-id", "dot",
            "--peer-email", PEER_EMAIL, "--owner-email", OWNER_EMAIL, "--dispatch-date-minus-1d", "2026/12/24",
        )
        self.assertEqual(rc_symlock, 2)

        # 6. macOS /tmp system alias works while rejecting user symlinks
        if os.path.islink("/tmp") and os.path.realpath("/tmp") == "/private/tmp":
            alias_dir = Path(tempfile.mkdtemp(prefix="ad_alias_", dir="/tmp"))
            try:
                alias_ledger = alias_dir / "alias_l.json"
                rc_al, out_al = self.run_cli(
                    "ledger", "init", "--ledger", str(alias_ledger), "--task-slug", "alias_slug",
                    "--task-kind", "review", "--owner-conversation-id", CONV_ID, "--peer-agent-id", "dot",
                    "--peer-email", PEER_EMAIL, "--owner-email", OWNER_EMAIL, "--dispatch-date-minus-1d", "2026/12/24",
                )
                self.assertEqual(rc_al, 0, out_al)
                rc_al_sh, _ = self.run_cli("ledger", "show", "--ledger", str(alias_ledger))
                self.assertEqual(rc_al_sh, 0)
            finally:
                for child in alias_dir.iterdir():
                    child.unlink()
                alias_dir.rmdir()


if __name__ == "__main__":
    unittest.main()
