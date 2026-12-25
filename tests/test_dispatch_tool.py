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

        # early_approved_stop MUST fail if accepted receipt not yet persisted!
        rc, out = self.run_cli(
            "ledger", "begin-poller-transition", "--ledger", ledger, "--state", "pending_kill", "--purpose", "early_approved_stop"
        )
        self.assertEqual(rc, 2)

        # Clean approved receipt -> persist receipt FIRST -> pending_kill (early_approved_stop) -> killed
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
            "ledger", "begin-poller-transition", "--ledger", ledger, "--state", "pending_kill", "--purpose", "early_approved_stop"
        )
        self.assertEqual(rc, 0, pt)
        self.assertEqual(pt["poller_transition"]["purpose"], "early_approved_stop")
        rc, _ = self.run_cli("ledger", "commit-poller", "--ledger", ledger, "--action", "killed")
        self.assertEqual(rc, 0)
        rc, st = self.run_cli("ledger", "show", "--ledger", ledger)
        self.assertEqual(st["ledger"]["poller"]["poller_stop_reason"], "approved_awaiting_user")
        self.assertEqual(st["ledger"]["task_state"], "active")

        # Continuing mode=followup from approved_awaiting_user requires --old-round-census-json!
        rc, _ = self.run_cli(
            "ledger", "begin-send", "--ledger", ledger, "--request-id", REQ2, "--mode", "followup", "--reply-policy", "reply-once"
        )
        self.assertEqual(rc, 2)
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
        rc, _ = self.run_cli("ledger", "record-receipt", "--ledger", ledger, "--verify-receipt-json", vr_path)
        self.assertEqual(rc, 0)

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


if __name__ == "__main__":
    unittest.main()
