"""End-to-end cross-repo integration tests (real dispatch_tool.py + installed agent-review-relay archive) and offline stats tests.

All fixtures are 100% synthetic and run inside an isolated temporary HOME and temporary Git repo,
never touching the user's real archive or sending real mail.
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_dispatch_tool import (
    CONV_ID,
    OWNER_EMAIL,
    PEER_EMAIL,
    TOOL,
    b64url,
    make_receipt_body,
    make_receipt_gmail_json,
    make_request_body,
    make_sent_gmail_json,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
ARCHIVE_CLI = Path.home() / ".agents" / "skills" / "agent-review-relay" / "scripts" / "relay.mts"
GROK_EMAIL = "grok@x.ai"

# Self-contained synthetic copy of the 13-row anonymized benchmark sample
SYNTHETIC_13_CSV = "\n".join(
    [
        "样本组,阶段,样本内版本序号,对端,对端传输轮,Gmail发出时间UTC,Gmail到信时间UTC,到信耗时秒,原始头部行数,回执状态,账本裁定",
        "dual_review,proposal,1,dot,1,2026-12-25T16:00:18Z,2026-12-25T16:04:54Z,276,9,accepted,changes_requested",
        "dual_review,proposal,1,grok,1,2026-12-25T16:00:34Z,2026-12-25T16:07:05Z,391,5,invalid_header,",
        "dual_review,proposal,2,dot,2,2026-12-25T16:11:57Z,2026-12-25T16:15:50Z,233,9,accepted,changes_requested",
        "dual_review,proposal,2,grok,2,2026-12-25T16:11:59Z,2026-12-25T16:15:57Z,238,5,invalid_header,",
        "dual_review,proposal,3,dot,3,2026-12-25T16:19:48Z,2026-12-25T16:22:16Z,148,9,accepted,approved",
        "dual_review,proposal,3,grok,3,2026-12-25T16:19:49Z,2026-12-25T16:24:33Z,284,5,invalid_header,",
        "dual_review,proposal,4,dot,4,2026-12-25T16:29:02Z,2026-12-25T16:31:38Z,156,9,accepted,approved",
        "dual_review,proposal,4,grok,4,2026-12-25T16:29:03Z,2026-12-25T16:33:27Z,264,5,invalid_header,",
        "agent_dispatch,proposal,1,dot,1,2026-12-25T15:35:18Z,2026-12-25T15:39:05Z,227,9,accepted,changes_requested",
        "agent_dispatch,proposal,2,dot,2,2026-12-25T15:43:25Z,2026-12-25T15:46:14Z,169,9,accepted,changes_requested",
        "agent_dispatch,proposal,3,dot,3,2026-12-25T15:49:33Z,2026-12-25T15:51:45Z,132,9,accepted,approved",
        "agent_dispatch,impl,1,dot,1,2026-12-25T16:12:25Z,2026-12-25T16:17:30Z,305,9,accepted,changes_requested",
        "agent_dispatch,impl,2,dot,2,2026-12-25T16:28:21Z,2026-12-25T16:33:00Z,279,9,accepted,approved",
    ]
) + "\n"


def _make_grok_auth(domain: str = "x.ai") -> list[str]:
    return [
        f"mx.google.com; dkim=pass header.i=@{domain} header.s=s1 header.b=SYNTH; "
        f"spf=pass smtp.mailfrom=bounce@{domain}; dmarc=pass header.from={domain}"
    ]


class CrossRepoAndStatsTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.iso_home = self.root / "home"
        self.iso_home.mkdir(mode=0o700)
        self.work_repo = self.root / "work_repo"
        self.work_repo.mkdir(mode=0o700)
        self.scratch = self.root / "scratch"
        self.scratch.mkdir(mode=0o700)

        # Install symlink to real agent-dispatch skill inside isolated HOME
        skills_parent = self.iso_home / ".agents" / "skills"
        skills_parent.mkdir(parents=True, mode=0o700)
        (skills_parent / "agent-dispatch").symlink_to(REPO_ROOT / "skills" / "agent-dispatch")
        # Preserve the caller's installation layout without sharing its private archive.
        relay = Path.home() / ".agents" / "skills" / "agent-review-relay"
        if relay.is_dir():
            (skills_parent / relay.name).symlink_to(relay.resolve(), target_is_directory=True)

        self.env = {
            "HOME": str(self.iso_home),
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_AUTHOR_NAME": "test",
            "GIT_AUTHOR_EMAIL": "test@example.invalid",
            "GIT_COMMITTER_NAME": "test",
            "GIT_COMMITTER_EMAIL": "test@example.invalid",
        }
        subprocess.run(["git", "init", "-q"], cwd=self.work_repo, env=self.env, check=True)
        subprocess.run(["git", "commit", "-qm", "c1", "--allow-empty"], cwd=self.work_repo, env=self.env, check=True)
        self.c1 = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=self.work_repo, env=self.env, text=True).strip()
        subprocess.run(["git", "commit", "-qm", "c2", "--allow-empty"], cwd=self.work_repo, env=self.env, check=True)
        self.c2 = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=self.work_repo, env=self.env, text=True).strip()

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def write_json(self, name: str, obj: object) -> str:
        p = self.scratch / name
        p.write_text(json.dumps(obj, indent=2), encoding="utf-8")
        p.chmod(0o600)
        return str(p)

    def write_text(self, name: str, content: str) -> str:
        p = self.scratch / name
        p.write_text(content, encoding="utf-8")
        p.chmod(0o600)
        return str(p)

    def run_dispatch(self, *args: str) -> tuple[int, dict]:
        proc = subprocess.run(
            [sys.executable, str(TOOL), *args],
            capture_output=True,
            text=True,
            check=False,
            env=self.env,
        )
        self.assertTrue(proc.stdout.strip(), f"empty stdout; stderr={proc.stderr}")
        return proc.returncode, json.loads(proc.stdout)

    def run_archive(self, command: str, arg: str, payload: dict | None = None) -> tuple[int, dict]:
        proc = subprocess.run(
            ["node", "--experimental-strip-types", str(ARCHIVE_CLI.resolve()), "archive", command, arg],
            cwd=self.work_repo,
            env=self.env,
            input=json.dumps(payload) if payload is not None else None,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertTrue(proc.stdout.strip(), f"empty archive stdout; stderr={proc.stderr}")
        return proc.returncode, json.loads(proc.stdout)

    def dispatch_one_lane(
        self,
        *,
        ledger_root: Path,
        slug: str,
        peer_agent: str,
        peer_email: str,
        req_id: str,
        mode: str,
        review_id: str,
        phase: str,
        round_num: int,
        target: str,
        proposal_sha: str,
        required_reviewers: list[str],
        sent_msg_id: str,
        sent_ms: int,
        rcpt_msg_id: str,
        rcpt_ms: int,
        verdict_line: str,
        local: str = "antigravity",
        prev_search_ids: list[str] | None = None,
        initiated_at: str = "2026-12-25T16:00:00Z",
        observed_at: str = "2026-12-25T16:04:00Z",
    ) -> dict:
        rc, lp = self.run_dispatch("ledger", "path", "--ledger-root", str(ledger_root), "--peer-email", peer_email, "--task-slug", slug, "--create-root")
        self.assertEqual(rc, 0, lp)
        ledger = lp["ledger_path"]
        if not Path(ledger).exists():
            rc, init_out = self.run_dispatch(
                "ledger", "init", "--ledger-root", str(ledger_root), "--task-slug", slug, "--task-kind", "review",
                "--local-agent-id", local, "--owner-conversation-id", CONV_ID, "--peer-agent-id", peer_agent, "--peer-email", peer_email,
                "--owner-email", OWNER_EMAIL, "--dispatch-date-minus-1d", "2026/12/24",
            )
            self.assertEqual(rc, 0, init_out)

        revs_csv = ",".join(required_reviewers)
        binding_line = (
            f"Review-Binding-v1 review_id={review_id} phase={phase} round={round_num} "
            f"target={target} proposal_sha256={proposal_sha} required_reviewers={revs_csv}"
        )
        subj = f"[DISPATCH][{slug}] Review {phase} R{round_num}"
        r_subj = f"{subj} [receipt]"
        req_body = make_request_body(from_agent=local, slug=slug, request_id=req_id, to_agent=peer_agent, mode=mode, prose=f"{binding_line}\nInspect target.")
        req_file = self.write_text(f"{req_id}_req.txt", req_body)
        rc, lint = self.run_dispatch("lint-envelope", "--body-file", req_file, "--subject", subj, "--target-peer", peer_agent, "--require-review-binding")
        self.assertEqual(rc, 0, lint)
        req_sha = lint["body_sha256"]

        rc, bs = self.run_dispatch(
            "ledger", "begin-send", "--owner-conversation-id", CONV_ID, "--ledger", ledger, "--request-id", req_id, "--mode", mode,
            "--reply-policy", "reply-once", "--expected-body-sha256", req_sha, "--initiated-at", initiated_at,
        )
        self.assertEqual(rc, 0, bs)

        sent_msg = make_sent_gmail_json(sent_msg_id, subj, req_body, to_hdr=peer_email)
        sent_msg["internalDate"] = str(sent_ms)
        rc, vs = self.run_dispatch(
            "verify-sent", "--gmail-json", self.write_json(f"{sent_msg_id}.json", sent_msg),
            "--expected-from-email", OWNER_EMAIL, "--expected-to-email", peer_email,
            "--expected-subject", subj, "--expected-task-slug", slug, "--expected-request-id", req_id,
            "--expected-from", local, "--expected-to", peer_agent, "--expected-mode", mode,
            "--expected-reply-policy", "reply-once", "--expected-body-sha256", req_sha,
        )
        self.assertEqual(rc, 0, vs)
        rc, rs = self.run_dispatch("ledger", "record-send", "--owner-conversation-id", CONV_ID, "--ledger", ledger, "--verify-sent-json", self.write_json(f"vs_{sent_msg_id}.json", vs))
        self.assertEqual(rc, 0, rs)

        domain = peer_email.rsplit("@", 1)[1]
        rcpt_id_short = f"{peer_agent[0]}_rcpt_{round_num}"
        rcpt_body = make_receipt_body(
            slug=slug, request_id=rcpt_id_short, in_reply_to=req_id, from_agent=peer_agent, to_agent=local,
            verdict_line=verdict_line,
        )
        rcpt_msg = make_receipt_gmail_json(
            rcpt_msg_id, r_subj, rcpt_body, from_hdr=f"Peer <{peer_email}>", auth_results=_make_grok_auth(domain)
        )
        rcpt_msg["internalDate"] = str(rcpt_ms)
        rcpt_json = self.write_json(f"{rcpt_msg_id}.json", rcpt_msg)
        search_entries = [{"id": mid} for mid in (prev_search_ids or [])] + [{"id": rcpt_msg_id}]
        search_json = self.write_json(f"search_{rcpt_msg_id}.json", search_entries)
        exported_body = str(self.scratch / f"exp_{rcpt_msg_id}.txt")
        rc, vr = self.run_dispatch(
            "verify-receipt", "--local-agent-id", local, "--ledger", ledger, "--peer-email", peer_email,
            "--search-json", search_json, "--search-max", "50", "--gmail-json", rcpt_json,
            "--out-accepted-body", exported_body,
        )
        self.assertEqual(rc, 0, vr)
        self.assertTrue(Path(exported_body).exists())
        vr_json = self.write_json(f"vr_{rcpt_msg_id}.json", vr)
        rc, rr = self.run_dispatch("ledger", "record-receipt", "--owner-conversation-id", CONV_ID, "--ledger", ledger, "--verify-receipt-json", vr_json, "--observed-at", observed_at)
        self.assertEqual(rc, 0, rr)
        self.assertTrue(rr["newly_accepted"])
        # Two sessions may have seen the same "new" result before either writer committed.
        for owner, expected in (("general-inbox", 2), (CONV_ID, 0)):
            rc, replay = self.run_dispatch(
                "ledger", "record-receipt", "--owner-conversation-id", owner, "--ledger", ledger,
                "--verify-receipt-json", vr_json,
            )
            self.assertEqual(rc, expected, replay)
            if expected == 0:
                self.assertFalse(replay["newly_accepted"])
            else:
                self.assertEqual(replay["error_code"], "owner_mismatch")
        return {
            "ledger": ledger,
            "vr_json": vr_json,
            "body_file": exported_body,
            "task_slug": slug,
            "request_id": req_id,
            "accepted_message_id": rcpt_msg_id,
        }

    @unittest.skipUnless(ARCHIVE_CLI.exists(), "agent-review-relay Skill not installed")
    def test_real_cross_repo_dual_review_false_pass_prevention_and_replay(self) -> None:
        ledger_root = self.root / "ledger_root"
        ledger_root.mkdir(mode=0o700)
        prop_file = self.write_text("proposal.md", "Design proposal v1.\n")
        prop_sha = hashlib.sha256(Path(prop_file).read_bytes()).hexdigest()

        rc, init_ar = self.run_archive("init", "cross_repo_demo")
        self.assertEqual(rc, 0, init_ar)
        review_id = init_ar["review_id"]
        summary_id = init_ar["summary_id"]

        # 1. Historical 3 false-pass equivalents: 3 Grok 5-line merged-header replies NEVER produce exported body or archive pass
        grok_slug = "xwire_plan"
        rc, g_init = self.run_dispatch(
            "ledger", "init", "--ledger-root", str(ledger_root), "--task-slug", grok_slug, "--task-kind", "review",
            "--owner-conversation-id", CONV_ID, "--peer-agent-id", "grok", "--peer-email", GROK_EMAIL,
            "--owner-email", OWNER_EMAIL, "--dispatch-date-minus-1d", "2026/12/24",
        )
        self.assertEqual(rc, 0, g_init)
        grok_bad_ledger = g_init["ledger_path"]
        for rnum in (1, 2, 3):
            req_id = f"g_r{rnum}_a1b2c{rnum}"
            mode = "new" if rnum == 1 else "followup"
            binding = (
                f"Review-Binding-v1 review_id={review_id} phase=proposal round={rnum} "
                f"target={self.c1} proposal_sha256={prop_sha} required_reviewers=dot,grok"
            )
            subj = f"[DISPATCH][{grok_slug}] Plan R{rnum}"
            rbody = make_request_body(slug=grok_slug, request_id=req_id, to_agent="grok", mode=mode, prose=f"{binding}\nReview.")
            rsha = hashlib.sha256(rbody.encode("utf-8")).hexdigest()
            rc, _ = self.run_dispatch("ledger", "begin-send", "--owner-conversation-id", CONV_ID, "--ledger", grok_bad_ledger, "--request-id", req_id, "--mode", mode, "--reply-policy", "reply-once", "--expected-body-sha256", rsha)
            self.assertEqual(rc, 0)
            smsg = make_sent_gmail_json(f"gs_{rnum}", subj, rbody, to_hdr=GROK_EMAIL)
            rc, vs = self.run_dispatch(
                "verify-sent", "--gmail-json", self.write_json(f"gs_{rnum}.json", smsg),
                "--expected-from-email", OWNER_EMAIL, "--expected-to-email", GROK_EMAIL,
                "--expected-subject", subj, "--expected-task-slug", grok_slug, "--expected-request-id", req_id,
                "--expected-from", "antigravity", "--expected-to", "grok", "--expected-mode", mode,
                "--expected-reply-policy", "reply-once", "--expected-body-sha256", rsha,
            )
            self.assertEqual(rc, 0, vs)
            rc, _ = self.run_dispatch("ledger", "record-send", "--owner-conversation-id", CONV_ID, "--ledger", grok_bad_ledger, "--verify-sent-json", self.write_json(f"gvs_{rnum}.json", vs))
            self.assertEqual(rc, 0)

            merged = (
                "protocol: agent-dispatch/v1 kind: receipt\n"
                f"task_slug: {grok_slug} request_id: gr_{rnum} in_reply_to: {req_id} from: grok\n"
                "to: antigravity\nmode: new\nreply_policy: no-reply\n"
            )
            m_bad = make_receipt_gmail_json(f"gbad_{rnum}", f"{subj} [receipt]", merged, from_hdr=f"Grok <{GROK_EMAIL}>", auth_results=_make_grok_auth("x.ai"))
            m_bad["payload"]["parts"][1]["body"]["data"] = b64url("<pre>review_verdict: approved</pre>")
            exp_bad = self.scratch / f"exp_gbad_{rnum}.txt"
            rc, vr_bad = self.run_dispatch(
                "verify-receipt", "--ledger", grok_bad_ledger, "--peer-email", GROK_EMAIL,
                "--search-json", self.write_json(f"gsrch_{rnum}.json", [{"id": f"gbad_{rnum}"}]),
                "--search-max", "50", "--gmail-json", self.write_json(f"gbad_{rnum}.json", m_bad),
                "--out-accepted-body", str(exp_bad),
            )
            self.assertEqual(rc, 0, vr_bad)
            self.assertFalse(exp_bad.exists(), f"Grok 5-line merged round {rnum} must never export accepted body")
            self.assertIn("line 1", vr_bad["messages"][0]["errors"][0])

            # Attempting to force record into installed agent-review-relay archive with candidate text MUST fail!
            cand_file = self.write_text(f"cand_gbad_{rnum}.txt", merged)
            vr_bad_p = self.write_json(f"gvr_bad_{rnum}.json", vr_bad)
            rc, ar_fail = self.run_archive(
                "record", review_id,
                {
                    "phase": "proposal", "round": 1, "attempt": 1, "reviewer": "grok", "target": self.c1,
                    "session": f"{grok_slug}:gbad_{rnum}", "proposal_source": prop_file,
                    "required_reviewers": ["dot", "grok"], "delivery_status": "delivered",
                    "preservation": "verbatim", "coverage": "complete", "verdict": "pass",
                    "findings_counts": {}, "source": cand_file,
                    "dispatch_proof": {
                        "mode": "ledger", "ledger": grok_bad_ledger, "verify_receipt_json": vr_bad_p,
                        "task_slug": grok_slug, "request_id": req_id, "trusted_session_confirmed": True,
                    },
                },
            )
            self.assertEqual(rc, 1)
            self.assertEqual(ar_fail["error"], "dispatch_proof_rejected")

        # 2. Full real dual-review (same task_slug across dot and grok, out-of-order: grok arrives first, then dot)
        dual_slug = "dual_same_slug"
        grok_lane = self.dispatch_one_lane(
            local="codex",
            ledger_root=ledger_root, slug=dual_slug, peer_agent="grok", peer_email=GROK_EMAIL,
            req_id="g_p1_111111", mode="new", review_id=review_id, phase="proposal", round_num=1,
            target=self.c1, proposal_sha=prop_sha, required_reviewers=["dot", "grok"],
            sent_msg_id="sm_g1", sent_ms=1766678400000, rcpt_msg_id="rm_g1", rcpt_ms=1766678550000,
            verdict_line="review_verdict: approved",
            initiated_at="2026-12-25T16:00:00Z", observed_at="2026-12-25T16:02:30Z",
        )
        dot_lane = self.dispatch_one_lane(
            local="codex",
            ledger_root=ledger_root, slug=dual_slug, peer_agent="dot", peer_email=PEER_EMAIL,
            req_id="d_p1_222222", mode="new", review_id=review_id, phase="proposal", round_num=1,
            target=self.c1, proposal_sha=prop_sha, required_reviewers=["dot", "grok"],
            sent_msg_id="sm_d1", sent_ms=1766678405000, rcpt_msg_id="rm_d1", rcpt_ms=1766678605000,
            verdict_line="review_verdict: approved",
            initiated_at="2026-12-25T16:00:05Z", observed_at="2026-12-25T16:03:25Z",
        )

        # Record Grok first via REAL review-archive.mts -> REAL dispatch_tool.py accepted-receipt
        grok_attempt = {
            "phase": "proposal", "round": 1, "attempt": 1, "reviewer": "grok", "target": self.c1,
            "session": f"{dual_slug}:rm_g1", "proposal_source": prop_file,
            "required_reviewers": ["dot", "grok"], "delivery_status": "delivered",
            "preservation": "verbatim", "coverage": "complete", "verdict": "pass",
            "findings_counts": {}, "source": grok_lane["body_file"],
            "dispatch_proof": {
                "mode": "ledger", "ledger": grok_lane["ledger"], "verify_receipt_json": grok_lane["vr_json"],
                "task_slug": dual_slug, "request_id": "g_p1_111111", "trusted_session_confirmed": True,
            },
        }
        rc, rec_g = self.run_archive("record", review_id, grok_attempt)
        self.assertEqual(rc, 0, rec_g)

        # Publishing with only Grok (missing Dot) MUST fail
        rc, pub_missing = self.run_archive("publish", review_id, {
            "fingerprint": rec_g["fingerprint"], "task": "dual", "author": "mixed", "body": "partial",
            "final_target": self.c1, "required_targets": {"proposal": self.c1},
            "final_verdict": "pass", "final_coverage": "complete",
        })
        self.assertEqual(rc, 1)
        self.assertEqual(pub_missing["error"], "unreviewed_target")

        # Record Dot second -> now both required reviewers passed!
        rc, rec_d = self.run_archive("record", review_id, {
            "phase": "proposal", "round": 1, "attempt": 2, "reviewer": "dot", "target": self.c1,
            "session": f"{dual_slug}:rm_d1", "proposal_source": prop_file,
            "required_reviewers": ["dot", "grok"], "delivery_status": "delivered",
            "preservation": "verbatim", "coverage": "complete", "verdict": "pass",
            "findings_counts": {}, "source": dot_lane["body_file"],
            "dispatch_proof": {
                "mode": "ledger", "ledger": dot_lane["ledger"], "verify_receipt_json": dot_lane["vr_json"],
                "task_slug": dual_slug, "request_id": "d_p1_222222", "trusted_session_confirmed": True,
            },
        })
        self.assertEqual(rc, 0, rec_d)

        # This is a new vote number, not an exact replay. The same Gmail delivery cannot vote twice.
        rc, replay_vote = self.run_archive("record", review_id, dict(grok_attempt, attempt=3))
        self.assertEqual(rc, 1, replay_vote)
        self.assertEqual(replay_vote["error"], "receipt_already_recorded")

        # Impl R1 (native codex -> final gemini) and publish
        rc, rec_i = self.run_archive("record", review_id, {
            "phase": "impl", "round": 1, "attempt": 1, "reviewer": "codex", "target": self.c2,
            "session": "local-codex-1", "delivery_status": "delivered", "preservation": "verbatim",
            "coverage": "complete", "verdict": "pass", "findings_counts": {}, "source": prop_file,
        })
        self.assertEqual(rc, 0, rec_i)
        rc, pub_ok = self.run_archive("publish", review_id, {
            "fingerprint": rec_i["fingerprint"], "task": "dual cross-repo review", "author": "mixed",
            "body": "Verified dual proposal + impl.", "final_target": self.c2,
            "required_targets": {"proposal": self.c1, "impl": self.c2},
            "final_verdict": "pass", "final_coverage": "complete",
        })
        self.assertEqual(rc, 0, pub_ok)
        rc, ver_ok = self.run_archive("verify", review_id)
        self.assertEqual(rc, 0, ver_ok)
        rc, sum_ok = self.run_archive("verify-summary", summary_id)
        self.assertEqual(rc, 0, sum_ok)

        # Verify zero temp paths / emails leaked into archive state or anonymized summary
        summary_text = Path(pub_ok["summary"]).read_text(encoding="utf-8")
        for forbidden in (PEER_EMAIL, GROK_EMAIL, OWNER_EMAIL, str(self.scratch), str(ledger_root)):
            self.assertNotIn(forbidden, summary_text)

        # Post-cleanup exact replay backfill after deleting live ledger & verify_receipt JSON
        Path(grok_lane["ledger"]).unlink()
        Path(grok_lane["vr_json"]).unlink()
        rc, replay_ok = self.run_archive("record", review_id, grok_attempt)
        self.assertEqual(rc, 0, replay_ok)
        self.assertEqual(replay_ok["status"], "archived")

    def test_offline_stats_13_row_replay_and_ledger_aggregation(self) -> None:
        # 1. 13-row anonymized CSV replay (synthetic + real file if present)
        syn_csv = self.write_text("sample_13.csv", SYNTHETIC_13_CSV)
        csv_targets = [syn_csv]
        real_csv = REPO_ROOT / "docs" / "feedback" / "2026-12-26-dispatch-sample.csv"
        if real_csv.is_file():
            csv_targets.append(str(real_csv))

        for target_csv in csv_targets:
            rc, st = self.run_dispatch("stats", "--csv", target_csv)
            self.assertEqual(rc, 0, st)
            dual = st["historical_csv"]["by_group"]["dual_review"]
            self.assertEqual(dual["sample_versions"], 4)
            self.assertEqual(dual["lanes"], 8)
            self.assertEqual(dual["accepted"], 4)
            self.assertEqual(dual["all_lanes_accepted_versions"], 0)
            self.assertEqual(dual["by_peer"]["dot"]["median_arrival_seconds"], 194.5)
            self.assertEqual(dual["by_peer"]["grok"]["median_arrival_seconds"], 274.0)
            self.assertIsNone(dual["by_peer"]["grok"]["accepted_median_arrival_seconds"])
            self.assertEqual(dual["by_peer"]["grok"]["status_breakdown"].get("invalid_header"), 4)

            ad = st["historical_csv"]["by_group"]["agent_dispatch"]
            self.assertEqual(ad["lanes"], 5)
            self.assertEqual(ad["accepted"], 5)
            self.assertEqual(ad["by_peer"]["dot"]["median_arrival_seconds"], 227.0)

        # Deduplication when same CSV passed twice
        rc, st_dup = self.run_dispatch("stats", "--csv", syn_csv, "--csv", syn_csv)
        self.assertEqual(rc, 0, st_dup)
        self.assertEqual(st_dup["historical_csv"]["duplicate_rows_skipped"], 13)
        self.assertEqual(st_dup["historical_csv"]["overall"]["sample_count"], 13)

        header = "sample_group,phase,sample_version,peer,transport_round,arrival_seconds\n"
        unsafe = self.write_text("unsafe.csv", header + "g,impl,1,peer@example.invalid,1,NaN\n")
        output = self.scratch / "rejected.csv"
        rc, error = self.run_dispatch("stats", "--csv", unsafe, "--out-csv", str(output))
        self.assertEqual(rc, 2)
        self.assertNotIn("peer@example.invalid", str(error))
        self.assertFalse(output.exists())
        invalid = self.write_text("invalid.csv", header + "g,impl,1,dot,1,NaN\n")
        rc, result = self.run_dispatch("stats", "--csv", invalid)
        self.assertEqual(rc, 0)
        self.assertIsNone(result["historical_csv"]["overall"]["median_arrival_seconds"])

        # 2. Ledger stats: dual review (2 distinct peers != retry), same-peer retry, missing timing, negative delta,
        # unconfirmed pending_send, no-reply excluded from acceptance denominator, and --out-csv zero PII
        lroot = self.root / "stats_ledgers"
        lroot.mkdir(mode=0o700)
        rid = "2026-12-26-stats_demo-a1b2"
        prop_sha = "e" * 64

        d1 = self.dispatch_one_lane(
            ledger_root=lroot, slug="st_dual", peer_agent="dot", peer_email=PEER_EMAIL,
            req_id="sd_r1_111111", mode="new", review_id=rid, phase="proposal", round_num=1,
            target=self.c1, proposal_sha=prop_sha, required_reviewers=["dot", "grok"],
            sent_msg_id="s_sd1", sent_ms=1766678400000, rcpt_msg_id="r_sd1", rcpt_ms=1766678500000,
            verdict_line="review_verdict: changes_requested",
            initiated_at="2026-12-25T16:00:00Z", observed_at="2026-12-25T16:01:40Z",
        )
        # Same peer (dot) sends a retry in the SAME business round (proposal R1)
        self.dispatch_one_lane(
            ledger_root=lroot, slug="st_dual", peer_agent="dot", peer_email=PEER_EMAIL,
            req_id="sd_r2_222222", mode="followup", review_id=rid, phase="proposal", round_num=1,
            target=self.c1, proposal_sha=prop_sha, required_reviewers=["dot", "grok"],
            sent_msg_id="s_sd2", sent_ms=1766678550000, rcpt_msg_id="r_sd2", rcpt_ms=1766678670000,
            verdict_line="review_verdict: approved", prev_search_ids=["r_sd1"],
            initiated_at="2026-12-25T16:02:30Z", observed_at="2026-12-25T16:04:30Z",
        )
        # Second reviewer (grok) in SAME business round -> NOT a retry!
        g1 = self.dispatch_one_lane(
            ledger_root=lroot, slug="st_dual", peer_agent="grok", peer_email=GROK_EMAIL,
            req_id="sg_r1_333333", mode="new", review_id=rid, phase="proposal", round_num=1,
            target=self.c1, proposal_sha=prop_sha, required_reviewers=["dot", "grok"],
            sent_msg_id="s_sg1", sent_ms=1766678405000, rcpt_msg_id="r_sg1", rcpt_ms=1766678605000,
            verdict_line="review_verdict: changes_requested",
            initiated_at="2026-12-25T16:00:05Z", observed_at="2026-12-25T16:03:25Z",
        )
        # Unconfirmed pending_send on another ledger (must NOT enter acceptance denominator)
        rc, l_pend = self.run_dispatch(
            "ledger", "init", "--ledger-root", str(lroot), "--task-slug", "st_pending", "--task-kind", "non_review",
            "--owner-conversation-id", CONV_ID, "--peer-agent-id", "dot", "--peer-email", PEER_EMAIL,
            "--owner-email", OWNER_EMAIL, "--dispatch-date-minus-1d", "2026/12/24",
        )
        self.assertEqual(rc, 0, l_pend)
        rc, _ = self.run_dispatch(
            "ledger", "begin-send", "--owner-conversation-id", CONV_ID, "--ledger", l_pend["ledger_path"], "--request-id", "sp_1_444444",
            "--mode", "new", "--reply-policy", "reply-once",
        )
        self.assertEqual(rc, 0)

        out_csv = self.scratch / "anon_stats.csv"
        rc, st_all = self.run_dispatch(
            "stats", "--ledger", d1["ledger"], "--ledger", d1["ledger"], "--ledger", g1["ledger"],
            "--ledger", l_pend["ledger_path"], "--csv", syn_csv, "--out-csv", str(out_csv),
        )
        self.assertEqual(rc, 0, st_all)
        ld = st_all["ledgers"]
        # Passing d1 twice skips 2 duplicate observations; total confirmed requests = 3 (dot x2 + grok x1)
        self.assertEqual(ld["duplicate_observations_skipped"], 2)
        self.assertEqual(ld["unconfirmed_pending_sends"], 1)
        self.assertEqual(ld["overall"]["sample_count"], 3)
        self.assertEqual(ld["overall"]["accepted_count"], 3)
        self.assertEqual(ld["same_peer_retries"], 1)
        self.assertEqual(len(ld["group_rounds"]), 1)
        gr = ld["group_rounds"][0]
        self.assertTrue(gr["quorum_complete"])
        self.assertFalse(gr["business_passed"])
        self.assertEqual(gr["completion_status"], "quorum_complete_not_approved")
        self.assertEqual(gr["same_peer_retries"], 1)
        self.assertIsNotNone(gr["parallel_completion_seconds"])

        # Use the real ledger shape, with request IDs deliberately out of transport order.
        dot = json.loads(Path(d1["ledger"]).read_text())
        grok = json.loads(Path(g1["ledger"]).read_text())
        other = dict(dot, peer_email="second@example.invalid")
        rc, separate = self.run_dispatch(
            "stats", "--ledger", d1["ledger"], "--ledger", self.write_json("other.json", other),
        )
        # Changing the recipient cannot create a second owner/provider identity.
        self.assertEqual(rc, 2, separate)
        self.assertIn("inconsistent ledger snapshots", separate["errors"][0])
        self.assertNotIn(other["peer_email"], json.dumps(separate))
        stale = self.write_json("outdated.json", dict(dot, receipts={}))
        for first, second in ((d1["ledger"], stale), (stale, d1["ledger"])):
            rc, mismatch = self.run_dispatch("stats", "--ledger", first, "--ledger", second)
            self.assertEqual(rc, 2)
            self.assertIn("inconsistent ledger snapshots", mismatch["errors"][0])
        invalid_time = json.loads(Path(d1["ledger"]).read_text())
        invalid_time["sent_requests"]["sd_r1_111111"]["sent_internal_date_ms"] = 10 ** 360
        rc, partial = self.run_dispatch("stats", "--ledger", self.write_json("invalid_time.json", invalid_time))
        self.assertEqual(rc, 0, partial)
        self.assertEqual(partial["ledgers"]["overall"]["missing_timing_count"], 1)
        dot["sent_requests"] = dict(reversed(list(dot["sent_requests"].items())))
        grok["receipts"]["sg_r1_333333"]["review_verdict"] = "approved"

        def summary():
            rc, result = self.run_dispatch(
                "stats", "--ledger", self.write_json("dot.json", dot),
                "--ledger", self.write_json("grok.json", grok),
            )
            self.assertEqual(rc, 0, result)
            return result["ledgers"]["group_rounds"][0]

        with self.subTest("wire approval alone cannot certify business pass"):
            row = summary()
            self.assertEqual(row["completion_status"], "quorum_approved")
            self.assertIsNone(row["business_passed"])
        with self.subTest("missing local initiation despite duplicate peer and Gmail dates"):
            grok["sent_requests"]["sg_r1_333333"].pop("initiated_at_utc")
            self.assertIsNone(summary()["parallel_completion_seconds"])
        with self.subTest("latest retry outstanding"):
            pending = dot["receipts"].pop("sd_r2_222222")
            self.assertFalse(summary()["quorum_complete"])
        with self.subTest("different target"):
            dot["receipts"]["sd_r2_222222"] = pending
            grok["sent_requests"]["sg_r1_333333"]["review_binding"]["target"] = self.c2
            row = summary()
            self.assertFalse(row["quorum_complete"])
            self.assertEqual(row["completion_status"], "binding_conflict")

        # CSV output is 0600 and contains zero emails/paths/bodies
        self.assertTrue(out_csv.exists())
        self.assertEqual(out_csv.stat().st_mode & 0o777, 0o600)
        csv_text = out_csv.read_text(encoding="utf-8")
        for forbidden in (PEER_EMAIL, GROK_EMAIL, OWNER_EMAIL, "Inspect target"):
            self.assertNotIn(forbidden, csv_text)

    def test_stats_respects_live_ledger_fences_and_unique_receipts(self) -> None:
        # These are real CLI writes, including a cancellation before teardown.
        root = self.root / "fences"
        root.mkdir(mode=0o700)
        paths = []
        for peer, email in (("dot", PEER_EMAIL), ("grok", GROK_EMAIL)):
            lane = self.dispatch_one_lane(
                ledger_root=root, slug="approval", peer_agent=peer, peer_email=email,
                req_id=peer + "_101010", mode="new", review_id="2026-12-26-fences-aabb",
                phase="proposal", round_num=1, target=self.c1, proposal_sha="a" * 64,
                required_reviewers=["dot", "grok"], sent_msg_id="sent_" + peer,
                sent_ms=1766678402000, rcpt_msg_id="reply_" + peer, rcpt_ms=1766678425000,
                verdict_line="review_verdict: approved",
            )
            paths.append(lane["ledger"])
        dot, grok = paths

        def summary(path):
            rc, result = self.run_dispatch("stats", "--ledger", path, "--ledger", grok)
            self.assertEqual(rc, 0, result)
            return result["ledgers"]["group_rounds"][0]

        self.assertTrue(summary(dot)["quorum_complete"])
        original = json.loads(Path(dot).read_text())
        copies = []
        for path in paths:
            snapshot = json.loads(Path(path).read_text())
            receipt = snapshot["receipts"][snapshot["current_request_id"]]
            receipt["completed_polls"] = {"shared": {"rejected": 0, "duplicate": False, "conflict": False}}
            copies.extend(["--ledger", self.write_json("shared_" + snapshot["peer_agent_id"], snapshot)])
        rc, stats = self.run_dispatch("stats", *copies)
        self.assertEqual(rc, 0, stats)
        counts = stats["ledgers"]["overall"]["logged_polls"]
        self.assertEqual((counts["distinct_searches"], counts["request_observations"]), (1, 2))

        replacement = dict(original, group_id="local_batch", pending_send={
            "request_id": "retry_020202", "next_round_sent_state": "awaiting_confirmation",
            "reply_policy": "reply-once",
        })
        self.assertFalse(summary(self.write_json("replacement.json", replacement))["quorum_complete"])
        rc, _ = self.run_dispatch("ledger", "begin-cancel", "--ledger", dot,
                                  "--owner-conversation-id", CONV_ID)
        self.assertEqual(rc, 0)
        conflict = self.write_json("fenced.json", dict(original, has_conflict=True))
        for path, reason in ((dot, "latest_cancelled:dot"), (conflict, "ledger_conflict:dot")):
            with self.subTest(reason):
                group = summary(path)
                self.assertFalse(group["quorum_complete"])
                self.assertEqual(group["per_send_accepted"], 2)
                self.assertEqual(group["required_lanes_latest_accepted"], 1)
                self.assertIn(reason, group["unresolved_reasons"])
                self.assertIsNone(group["parallel_completion_seconds"])

        # The same owner/provider receipt cannot credit two distinct sends.
        original["receipts"]["dot_101010"]["accepted_message_id"] = "reply_grok"
        reused = summary(self.write_json("reused.json", original))
        self.assertEqual(reused["per_send_accepted"], 0)
        self.assertFalse(reused["quorum_complete"])

    def test_stats_v2_fixture_counterexamples_cutoff_and_segments(self) -> None:
        """Verify approved metrics v2 R2 rules: cutoff snapshots, per-send vs latest-lane,
        duplicate request_id ambiguity, pending replacement, multi-lane ambiguity,
        cancellation after acceptance, and 4-segment timing without clamping.
        """
        rb = {
            "review_id": "2026-12-26-metrics-v2-0001",
            "phase": "proposal",
            "round": 1,
            "target": self.c1,
            "proposal_sha256": "a" * 64,
            "required_reviewers": ["dot", "grok"],
        }
        base_epoch = 1798279200  # 2026-12-26T10:00:00Z

        def iso_at(sec: int) -> str:
            return f"2026-12-26T10:00:{sec:02d}Z"

        def ms_at(sec: int) -> int:
            return (base_epoch + sec) * 1000

        def make_ledger(
            slug: str,
            peer: str,
            email: str,
            sent_reqs: dict,
            receipts: dict,
            *,
            pending: dict | None = None,
            task_state: str = "active",
        ) -> dict:
            return {
                "schema_version": "antigravity-ledger-v1",
                "task_slug": slug,
                "task_kind": "review",
                "owner_conversation_id": CONV_ID,
                "local_agent_id": "antigravity",
                "peer_agent_id": peer,
                "peer_email": email,
                "owner_email": OWNER_EMAIL,
                "review_mode": "read-only",
                "task_state": task_state,
                "has_conflict": False,
                "generation": 0,
                "current_round": len(sent_reqs),
                "current_request_id": list(sent_reqs.keys())[-1] if sent_reqs else None,
                "pending_send": pending,
                "poller": {"poller_task_id": None, "poller_phase": "none", "listener_cleanup_state": "not_mounted"},
                "poller_transition": {"state": "idle"},
                "sent_requests": sent_reqs,
                "receipts": receipts,
            }

        def mk_sent(
            req_id: str,
            msg_id: str,
            peer: str,
            email: str,
            slug: str,
            t_round: int,
            init_s: int,
            sent_s: int,
        ) -> dict:
            return {
                "round": t_round,
                "transport_round": t_round,
                "message_id": msg_id,
                "thread_id": msg_id,
                "sent_label_verified": True,
                "single_recipient_verified": True,
                "from_email": OWNER_EMAIL,
                "to_email": email,
                "subject": f"[DISPATCH][{slug}] R2 Fixture",
                "headers": {
                    "protocol": "agent-dispatch/v1",
                    "kind": "request",
                    "task_slug": slug,
                    "request_id": req_id,
                    "in_reply_to": "none",
                    "from": "antigravity",
                    "to": peer,
                    "mode": "new" if t_round == 1 else "followup",
                    "reply_policy": "reply-once",
                },
                "content_sha256": "b" * 64,
                "review_binding": rb,
                "initiated_at_utc": iso_at(init_s),
                "sent_internal_date_ms": ms_at(sent_s),
            }

        def mk_rcpt(msg_id: str, inbox_s: int, obs_s: int, acc_s: int, verdict: str = "approved") -> dict:
            return {
                "accepted_message_id": msg_id,
                "accepted_digest": "c" * 64,
                "review_verdict": verdict,
                "status": "awaiting_user",
                "received_internal_date_ms": ms_at(inbox_s),
                "first_observed_at_utc": iso_at(obs_s),
                "accepted_at_utc": iso_at(acc_s),
            }

        # 1. Main R2 fixture (t=40) + cutoff snapshots (t=19, t=20, t=21, t=35, t=40)
        l_a = self.write_json(
            "v2_main_a.json",
            make_ledger(
                "fix_main",
                "dot",
                PEER_EMAIL,
                {
                    "a1_000001": mk_sent("a1_000001", "m_a1", "dot", PEER_EMAIL, "fix_main", 1, 0, 2),
                    "a2_000002": mk_sent("a2_000002", "m_a2", "dot", PEER_EMAIL, "fix_main", 2, 20, 21),
                },
                {
                    "a2_000002": mk_rcpt("r_a2", 30, 35, 36),
                },
            ),
        )
        l_b = self.write_json(
            "v2_main_b.json",
            make_ledger(
                "fix_main",
                "grok",
                GROK_EMAIL,
                {
                    "b1_000001": mk_sent("b1_000001", "m_b1", "grok", GROK_EMAIL, "fix_main", 1, 1, 3),
                },
                {
                    "b1_000001": mk_rcpt("r_b1", 12, 16, 17),
                },
            ),
        )
        rc, st40 = self.run_dispatch("stats", "--ledger", l_a, "--ledger", l_b, "--ledger", l_b, "--cutoff-utc", iso_at(40))
        self.assertEqual(rc, 0, st40)
        self.assertEqual(st40["stats_schema_version"], "dispatch-stats-v2")
        self.assertEqual(st40["cutoff_utc"], iso_at(40))
        ov = st40["ledgers"]["overall"]
        self.assertEqual(ov["sample_count"], 3)
        self.assertEqual(ov["accepted_count"], 2)
        self.assertIsNone(ov["total_empty_polls"])
        self.assertEqual(ov["segments"]["initiation_to_sent"]["known_count"], 3)
        self.assertEqual(ov["segments"]["initiation_to_sent"]["eligible_count"], 3)
        self.assertEqual(ov["segments"]["initiation_to_sent"]["median_seconds"], 2.0)
        self.assertEqual(ov["segments"]["sent_to_inbox"]["known_count"], 2)
        self.assertEqual(ov["segments"]["sent_to_inbox"]["median_seconds"], 9.0)
        self.assertEqual(ov["segments"]["inbox_to_observation"]["known_count"], 2)
        self.assertEqual(ov["segments"]["inbox_to_observation"]["median_seconds"], 4.5)
        self.assertEqual(ov["segments"]["observation_to_acceptance"]["known_count"], 2)
        self.assertEqual(ov["segments"]["observation_to_acceptance"]["median_seconds"], 1.0)
        gr = st40["ledgers"]["group_rounds"][0]
        self.assertEqual(gr["per_send_accepted"], 2)
        self.assertEqual(gr["required_lanes_latest_accepted"], 2)
        self.assertEqual(gr["required_lanes_total"], 2)
        self.assertEqual(gr["same_peer_retries"], 1)
        self.assertTrue(gr["quorum_complete"])
        self.assertEqual(gr["parallel_completion_seconds"], 36.0)
        self.assertIsNone(gr["business_passed"])

        # Cutoff t=20: A2 initiated at 20, sent at 21 -> unconfirmed intent at t=20
        rc, st20 = self.run_dispatch("stats", "--ledger", l_a, "--ledger", l_b, "--cutoff-utc", iso_at(20))
        self.assertEqual(rc, 0, st20)
        self.assertEqual(st20["ledgers"]["overall"]["sample_count"], 2)
        self.assertEqual(st20["ledgers"]["overall"]["accepted_count"], 1)
        self.assertEqual(st20["ledgers"]["unconfirmed_pending_sends"], 1)
        self.assertFalse(st20["ledgers"]["group_rounds"][0]["quorum_complete"])
        self.assertEqual(st20["ledgers"]["group_rounds"][0]["same_peer_retries"], 0)

        # Cutoff t=35: A2 confirmed at 21, observed at 35, not accepted until 36 -> 1/3 per-send, 1/2 latest
        rc, st35 = self.run_dispatch("stats", "--ledger", l_a, "--ledger", l_b, "--cutoff-utc", iso_at(35))
        self.assertEqual(rc, 0, st35)
        self.assertEqual(st35["ledgers"]["overall"]["sample_count"], 3)
        self.assertEqual(st35["ledgers"]["overall"]["accepted_count"], 1)
        self.assertEqual(st35["ledgers"]["group_rounds"][0]["required_lanes_latest_accepted"], 1)
        self.assertFalse(st35["ledgers"]["group_rounds"][0]["quorum_complete"])

        # 2. Grok counterexample: A1 accepted, B1 accepted, A2 confirmed & unaccepted -> 2/3 per-send, 1/2 latest
        l_a_grok = self.write_json(
            "v2_grok_ce.json",
            make_ledger(
                "fix_grok_ce",
                "dot",
                PEER_EMAIL,
                {
                    "a1_000001": mk_sent("a1_000001", "mg_a1", "dot", PEER_EMAIL, "fix_grok_ce", 1, 0, 2),
                    "a2_000002": mk_sent("a2_000002", "mg_a2", "dot", PEER_EMAIL, "fix_grok_ce", 2, 20, 21),
                },
                {
                    "a1_000001": mk_rcpt("rg_a1", 8, 9, 10),
                },
            ),
        )
        rc, st_gce = self.run_dispatch("stats", "--ledger", l_a_grok, "--ledger", l_b, "--cutoff-utc", iso_at(40))
        self.assertEqual(rc, 0, st_gce)
        gr_gce = st_gce["ledgers"]["group_rounds"][0]
        self.assertEqual(gr_gce["per_send_accepted"], 2)
        self.assertEqual(gr_gce["dispatched_requests"], 3)
        self.assertEqual(gr_gce["required_lanes_latest_accepted"], 1)
        self.assertFalse(gr_gce["quorum_complete"])
        self.assertEqual(gr_gce["completion_status"], "quorum_incomplete")
        self.assertIsNone(gr_gce["parallel_completion_seconds"])

        # 3. Dot B3 pending replacement: A1 & B1 accepted, A2 unconfirmed replacement blocks completion
        l_a_pend = self.write_json(
            "v2_pend_a.json",
            make_ledger(
                "fix_pend",
                "dot",
                PEER_EMAIL,
                {
                    "a1_000001": mk_sent("a1_000001", "mp_a1", "dot", PEER_EMAIL, "fix_pend", 1, 0, 2),
                },
                {
                    "a1_000001": mk_rcpt("rp_a1", 8, 9, 10),
                },
                pending={
                    "request_id": "a2_000002",
                    "round": 2,
                    "mode": "followup",
                    "reply_policy": "reply-once",
                    "confirm_card_state": "in_flight",
                    "next_round_sent_state": "awaiting_confirmation",
                    "initiated_at_utc": iso_at(20),
                },
            ),
        )
        # At t=19 before A2 intent -> 2/2 complete, 17s
        rc, st_p19 = self.run_dispatch("stats", "--ledger", l_a_pend, "--ledger", l_b, "--cutoff-utc", iso_at(19))
        self.assertEqual(rc, 0, st_p19)
        self.assertTrue(st_p19["ledgers"]["group_rounds"][0]["quorum_complete"])
        self.assertEqual(st_p19["ledgers"]["group_rounds"][0]["parallel_completion_seconds"], 17.0)
        # At t=20 -> A2 pending replacement blocks completion (no phantom retry)
        rc, st_p20 = self.run_dispatch("stats", "--ledger", l_a_pend, "--ledger", l_b, "--cutoff-utc", iso_at(20))
        self.assertEqual(rc, 0, st_p20)
        gr_p20 = st_p20["ledgers"]["group_rounds"][0]
        self.assertEqual(gr_p20["per_send_accepted"], 2)
        self.assertEqual(gr_p20["required_lanes_latest_accepted"], 1)
        self.assertEqual(gr_p20["same_peer_retries"], 0)
        self.assertFalse(gr_p20["quorum_complete"])
        self.assertEqual(gr_p20["completion_status"], "quorum_unresolved")
        self.assertIn("pending_replacement:dot", gr_p20["unresolved_reasons"])
        self.assertIsNone(gr_p20["parallel_completion_seconds"])

        # 4. Dot B2 duplicate request_id across two distinct provider message_ids -> both ambiguous, neither credited
        l_dup1 = self.write_json(
            "v2_dup1.json",
            make_ledger(
                "fix_dup",
                "dot",
                PEER_EMAIL,
                {"a1_000001": mk_sent("a1_000001", "m_dup_1", "dot", PEER_EMAIL, "fix_dup", 1, 0, 2)},
                {"a1_000001": mk_rcpt("r_dup", 8, 9, 10)},
            ),
        )
        l_dup2 = self.write_json(
            "v2_dup2.json",
            make_ledger(
                "fix_dup",
                "dot",
                PEER_EMAIL,
                {"a1_000001": mk_sent("a1_000001", "m_dup_2", "dot", PEER_EMAIL, "fix_dup", 2, 4, 5)},
                {"a1_000001": mk_rcpt("r_dup", 8, 9, 10)},
            ),
        )
        rc, st_dup = self.run_dispatch("stats", "--ledger", l_dup1, "--ledger", l_dup2, "--ledger", l_b)
        self.assertEqual(rc, 0, st_dup)
        self.assertEqual(st_dup["ledgers"]["overall"]["sample_count"], 3)
        self.assertEqual(st_dup["ledgers"]["overall"]["accepted_count"], 1)
        self.assertEqual(st_dup["ledgers"]["overall"]["ambiguous_count"], 2)
        gr_dup = st_dup["ledgers"]["group_rounds"][0]
        self.assertEqual(gr_dup["per_send_accepted"], 1)
        self.assertEqual(gr_dup["required_lanes_latest_accepted"], 1)
        self.assertFalse(gr_dup["quorum_complete"])
        self.assertEqual(gr_dup["completion_status"], "quorum_unresolved")
        self.assertIn("ambiguous_send:dot", gr_dup["unresolved_reasons"])

        # 5. Multi-lane ambiguous order -> retries unknown (None), completion blocked
        l_ml1 = self.write_json(
            "v2_ml1.json",
            make_ledger(
                "fix_ml_1",
                "dot",
                PEER_EMAIL,
                {"a1_000001": mk_sent("a1_000001", "m_ml1", "dot", PEER_EMAIL, "fix_ml_1", 1, 0, 2)},
                {"a1_000001": mk_rcpt("r_ml1", 8, 9, 10)},
            ),
        )
        l_ml2 = self.write_json(
            "v2_ml2.json",
            make_ledger(
                "fix_ml_2",
                "dot",
                PEER_EMAIL,
                {"a2_000002": mk_sent("a2_000002", "m_ml2", "dot", PEER_EMAIL, "fix_ml_2", 1, 5, 6)},
                {"a2_000002": mk_rcpt("r_ml2", 12, 13, 14)},
            ),
        )
        rc, st_ml = self.run_dispatch("stats", "--ledger", l_ml1, "--ledger", l_ml2, "--ledger", l_b)
        self.assertEqual(rc, 0, st_ml)
        self.assertIsNone(st_ml["ledgers"]["same_peer_retries"])
        gr_ml = st_ml["ledgers"]["group_rounds"][0]
        self.assertIsNone(gr_ml["same_peer_retries"])
        self.assertIsNone(gr_ml["same_peer_retries_by_peer"]["dot"])
        self.assertEqual(gr_ml["same_peer_retries_by_peer"]["grok"], 0)
        self.assertFalse(gr_ml["quorum_complete"])
        self.assertEqual(gr_ml["completion_status"], "quorum_unresolved")
        self.assertIn("ambiguous_order:dot", gr_ml["unresolved_reasons"])

        # 6. Cancellation after acceptance: preserves historical 2/3, blocks review completion (1/2 latest)
        l_can = self.write_json(
            "v2_can.json",
            make_ledger(
                "fix_can",
                "dot",
                PEER_EMAIL,
                {
                    "a1_000001": mk_sent("a1_000001", "mc_a1", "dot", PEER_EMAIL, "fix_can", 1, 0, 2),
                    "a2_000002": mk_sent("a2_000002", "mc_a2", "dot", PEER_EMAIL, "fix_can", 2, 20, 21),
                },
                {
                    "a2_000002": mk_rcpt("rc_a2", 30, 35, 36),
                },
                task_state="cancelled",
            ),
        )
        rc, st_can = self.run_dispatch("stats", "--ledger", l_can, "--ledger", l_b, "--cutoff-utc", iso_at(40))
        self.assertEqual(rc, 0, st_can)
        self.assertEqual(st_can["ledgers"]["overall"]["accepted_count"], 2)
        self.assertIn("undated_cancellation", st_can["ledgers"]["cutoff_limitations"])
        gr_can = st_can["ledgers"]["group_rounds"][0]
        self.assertEqual(gr_can["per_send_accepted"], 2)
        self.assertEqual(gr_can["required_lanes_latest_accepted"], 1)
        self.assertFalse(gr_can["quorum_complete"])
        self.assertEqual(gr_can["completion_status"], "quorum_unresolved")
        self.assertIn("latest_cancelled:dot", gr_can["unresolved_reasons"])

        # 7. Reversed segment timestamps flagged without clamping + invalid cutoff rejected
        l_rev = self.write_json(
            "v2_rev.json",
            make_ledger(
                "fix_rev",
                "grok",
                GROK_EMAIL,
                {"b1_000001": mk_sent("b1_000001", "mr_b1", "grok", GROK_EMAIL, "fix_rev", 1, 10, 5)},
                {"b1_000001": mk_rcpt("rr_b1", 3, 2, 1)},
            ),
        )
        rc, st_rev = self.run_dispatch("stats", "--ledger", l_rev)
        self.assertEqual(rc, 0, st_rev)
        segs = st_rev["ledgers"]["overall"]["segments"]
        for sname in ("initiation_to_sent", "sent_to_inbox", "inbox_to_observation", "observation_to_acceptance"):
            self.assertEqual(segs[sname]["known_count"], 0, sname)
            self.assertEqual(segs[sname]["anomaly_count"], 1, sname)
            self.assertIsNone(segs[sname]["median_seconds"], sname)

        # A later confirmation cannot enter the denominator at provider SENT time.
        delayed = json.loads(Path(l_a).read_text())
        retry = delayed["sent_requests"]["a2_000002"]
        retry["send_confirmed_at_utc"] = iso_at(25).replace("Z", ".500Z")
        delayed["receipts"]["a1_000001"] = mk_rcpt("first", 8, 9, 10)
        delayed["receipts"]["a1_000001"]["empty_poll_count"] = 7
        path = self.write_json("delayed.json", delayed)
        for fraction, count in (("499", 2), ("500", 3)):
            cutoff = iso_at(25).replace("Z", f".{fraction}Z")
            rc, result = self.run_dispatch("stats", "--ledger", path, "--ledger", l_b, "--cutoff-utc", cutoff)
            self.assertEqual(rc, 0, result)
            summary = result["ledgers"]
            self.assertEqual(summary["overall"]["sample_count"], count)
            self.assertEqual(summary["unconfirmed_pending_sends"], 3 - count)
            self.assertIsNone(summary["overall"]["total_empty_polls"])
            self.assertFalse(summary["group_rounds"][0]["quorum_complete"])

        # A cutoff must not hide inconsistent observations of the same immutable send.
        other_view = json.loads(Path(path).read_text())
        other_view["sent_requests"]["a2_000002"]["send_confirmed_at_utc"] = iso_at(24)
        rc, result = self.run_dispatch("stats", "--ledger", path, "--ledger",
                                      self.write_json("early.json", other_view), "--cutoff-utc", iso_at(25))
        self.assertEqual(rc, 2, result)

        # Cross-task reuse is still ambiguous, including receipt-derived timing.
        other = json.loads(Path(l_dup2).read_text())
        other["task_slug"] = "another"
        rc, result = self.run_dispatch("stats", "--ledger", l_dup1, "--ledger", self.write_json("cross.json", other))
        self.assertEqual(rc, 0, result)
        self.assertEqual(result["ledgers"]["overall"]["ambiguous_count"], 2)
        self.assertEqual(result["ledgers"]["overall"]["segments"]["sent_to_inbox"]["known_count"], 0)

        # An intent on a new lane may know only the group. A notice cannot replace a request.
        old = json.loads(Path(l_a_pend).read_text())
        intent = old.pop("pending_send")
        intent["group_id"] = rb["review_id"]
        old_path = self.write_json("old.json", old)
        for policy, complete in (("reply-once", False), ("no-reply", True)):
            intent["reply_policy"] = policy
            fresh = make_ledger("fresh", "dot", PEER_EMAIL, {}, {}, pending=intent)
            rc, result = self.run_dispatch("stats", "--ledger", old_path, "--ledger", l_b,
                                           "--ledger", self.write_json("fresh.json", fresh))
            self.assertEqual(rc, 0, result)
            self.assertEqual(result["ledgers"]["group_rounds"][0]["quorum_complete"], complete)

        # A confirmed copy resolves a stale pending view of that exact lane.
        newer = json.loads(Path(l_a_pend).read_text())
        newer["pending_send"] = None
        newer["sent_requests"]["a2_000002"] = mk_sent("a2_000002", "new", "dot", PEER_EMAIL, "fix_pend", 2, 20, 21)
        newer["receipts"]["a2_000002"] = mk_rcpt("new_reply", 30, 35, 36)
        rc, result = self.run_dispatch("stats", "--ledger", l_a_pend, "--ledger", l_b,
                                       "--ledger", self.write_json("newer.json", newer))
        self.assertEqual(rc, 0, result)
        self.assertEqual(result["ledgers"]["unconfirmed_pending_sends"], 0)
        self.assertTrue(result["ledgers"]["group_rounds"][0]["quorum_complete"])

        # Transport sequence numbers cannot order attempts from different owners.
        alternate = make_ledger("fix_pend", "dot", PEER_EMAIL,
                                {"a2_000002": newer["sent_requests"]["a2_000002"]},
                                {"a2_000002": newer["receipts"]["a2_000002"]})
        alternate["owner_email"] = "other@example.invalid"
        rc, result = self.run_dispatch("stats", "--ledger", old_path, "--ledger", l_b,
                                       "--ledger", self.write_json("alternate.json", alternate))
        self.assertEqual(rc, 0, result)
        self.assertIsNone(result["ledgers"]["same_peer_retries"])
        self.assertFalse(result["ledgers"]["group_rounds"][0]["quorum_complete"])

        # Same-second local timestamps and equal provider timestamps cannot establish ordering.
        overlap = make_ledger("equal", "dot", PEER_EMAIL,
                              {"req": mk_sent("req", "msg", "dot", PEER_EMAIL, "equal", 1, 2, 2)},
                              {"req": mk_rcpt("reply", 2, 2, 2)})
        rc, result = self.run_dispatch("stats", "--ledger", self.write_json("equal.json", overlap))
        self.assertEqual(rc, 0, result)
        for segment in result["ledgers"]["overall"]["segments"].values():
            self.assertEqual((segment["known_count"], segment["anomaly_count"]), (0, 1))
        overlap["peer_agent_id"] = PEER_EMAIL
        rc, result = self.run_dispatch("stats", "--ledger", self.write_json("unsafe.json", overlap))
        self.assertEqual(rc, 2)
        self.assertNotIn(PEER_EMAIL, json.dumps(result))

        rc, bad_cut = self.run_dispatch("stats", "--ledger", l_b, "--cutoff-utc", "not-a-timestamp")
        self.assertEqual(rc, 2)
        self.assertIn("invalid --cutoff-utc", bad_cut["errors"][0])


if __name__ == "__main__":
    unittest.main()
