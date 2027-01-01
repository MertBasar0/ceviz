"""A turn must explain a dead Gateway, keep credentials off buttons, and keep its conversation."""
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

BACKEND_DIR = Path(__file__).resolve().parents[1] / "backend"
sys.path.insert(0, str(BACKEND_DIR))

import main  # noqa: E402
from openclaw_client import OpenClawClient  # noqa: E402
from router_plugin import RouteChoice  # noqa: E402

GATEWAY_DOWN_LOG = (
    "Gateway agent call connection closed; the Gateway may still be running this turn.\n"
    '{"ok": false, "error": {"type": "cli_error", "message": "Gateway not reachable at ws://127.0.0.1:20110 (ECONNREFUSED)."}}\n'
    "Gateway not reachable at ws://127.0.0.1:20110 (ECONNREFUSED).\n"
)
CONFIG_INVALID_LOG = (
    "OpenClaw config is invalid\nProblem:\n  - openclaw.json:199 — tools.sessions: Unrecognized key\n"
)


class Base(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.client = OpenClawClient(runtime_dir=self.tmp.name)

    def log(self, text: str) -> str:
        path = Path(self.tmp.name) / "run.log"
        path.write_text(text, encoding="utf-8")
        return str(path)


class GatewayFailureTests(Base):
    def test_refused_connection_says_the_gateway_is_down_and_nothing_ran(self) -> None:
        summary, detail = self.client.parse_failure(self.log(GATEWAY_DOWN_LOG), return_code=1, locale="tr_TR")
        self.assertIn("Gateway kapalı", summary)
        self.assertIn("komut çalışmadı", summary)
        self.assertIn("openclaw config validate", detail)
        self.assertNotIn("Model yanıt üretememiş", detail)
        summary, _ = self.client.parse_failure(self.log(GATEWAY_DOWN_LOG), return_code=1, locale="en_US")
        self.assertIn("Gateway is down", summary)

    def test_invalid_configuration_is_named(self) -> None:
        summary, _ = self.client.parse_failure(self.log(CONFIG_INVALID_LOG), return_code=78, locale="tr_TR")
        self.assertIn("yapılandırması geçersiz", summary)

    def test_other_failures_keep_their_message(self) -> None:
        path = self.log("something else went wrong\n")
        self.assertFalse(self.client.gateway_unavailable(path))
        summary, _ = self.client.parse_failure(path, return_code=1, locale="tr_TR")
        self.assertIn("kod: 1", summary)

    def test_failed_job_asks_for_the_gateway_not_for_a_duplicate_check(self) -> None:
        path = self.log(GATEWAY_DOWN_LOG)
        process = mock.Mock()
        process.poll.return_value = 1
        job = {
            "id": "job-x", "status": "running", "created_at": 1.0, "locale": "tr_TR",
            "invocation": {"process": process, "log_path": path, "command": ["openclaw"], "started_at": 1.0},
        }
        with mock.patch.object(main, "openclaw_client", self.client):
            main._sync_job_status_impl(job, 2.0)
        self.assertEqual(job["status"], "failed")
        self.assertEqual(job["outcome"], "blocked")
        self.assertIn("Gateway", job["next_action"])
        self.assertNotIn("tekrarlamamak", job["next_action"])


class AgentRuleTests(Base):
    def test_a_set_offering_a_credential_becomes_a_free_answer(self) -> None:
        for offered in ("Zoho şifresini sana ileteyim", "Secrets ile güvenli paylaşayım", "Send my API key"):
            self.assertEqual(self.client._clean_choices([offered, "Kendim kurayım"]), ())
        self.assertEqual(self.client._clean_choices(["Evet, sil", "Hayır, bırak"]), ("Evet, sil", "Hayır, bırak"))

    def test_prompt_requires_validating_config_and_forbids_asking_for_secrets(self) -> None:
        with mock.patch.object(self.client, "collect_live_status", return_value=[]):
            prompt = self.client._build_prompt({"transcript": "merhaba"})
        self.assertIn("openclaw config validate", prompt)
        self.assertIn("anahtar uydurma", prompt)
        self.assertIn("Kullanıcıdan parola veya token İSTEME", prompt)


class UnstructuredReplyTests(Base):
    def test_lone_marker_never_reaches_the_watch(self) -> None:
        text = f"{self.client.REPORT_START}\n**Araştırma yapıyorum.** Sonuç hazır."
        path = Path(self.tmp.name) / "reply.json"
        path.write_text(json.dumps({"result": {"payloads": [{"text": text}]}}), encoding="utf-8")
        result = self.client.extract_result(str(path), locale="tr_TR")
        self.assertNotIn("watch_ceviz", result.watch_summary)
        self.assertNotIn("**", result.watch_summary)
        self.assertNotIn("watch_ceviz", result.phone_report)


class EscalatedTurnContextTests(Base):
    def invoke(self, choice):
        payload = {"transcript": "yanlış anladın", "_recent_context": "- 3 dk önce, kullanıcı: kod mavi"}
        with (
            mock.patch.object(self.client, "_assert_source_runtime_ready"),
            mock.patch.object(self.client, "collect_live_status", return_value=[]),
            mock.patch.object(self.client.router, "choose", return_value=choice),
            mock.patch("openclaw_client.subprocess.Popen", return_value=mock.Mock()) as popen,
        ):
            self.client.invoke_watch_command(payload)
        command = popen.call_args.args[0]
        return command[command.index("--message") + 1]

    def test_another_model_gets_the_conversation_in_its_prompt(self) -> None:
        choice = RouteChoice(model="anthropic/claude-sonnet-5", thinking="medium", reason="test", router="pusula", latency_ms=1)
        message = self.invoke(choice)
        self.assertIn("SON KONUŞMA", message)
        self.assertIn("kod mavi", message)
        self.assertIn("yeni bir onay değildir", message)

    def test_the_agents_own_session_keeps_its_prompt_small(self) -> None:
        self.assertNotIn("SON KONUŞMA", self.invoke(None))
        self.assertNotIn("SON KONUŞMA", self.invoke(RouteChoice(model=None, thinking="high", reason="test", router="pusula", latency_ms=1)))

    def test_recent_context_is_bounded_and_redacted(self) -> None:
        now = 100_000.0
        jobs = {
            f"job-{i}": {
                "status": "completed", "created_at": now - 600 + i, "transcript": f"komut {i}",
                "watch_summary": f"özet {i}", "phone_report": f"rapor {i} " + "x" * 3000,
            }
            for i in range(7)
        }
        jobs["old"] = {"status": "completed", "created_at": now - 3 * 3600, "transcript": "eski"}
        jobs["busy"] = {"status": "running", "created_at": now - 5, "transcript": "sürüyor"}
        jobs["job-6"]["transcript"] = "token=abcdefghijklmnopqrstuvwxyz123456"
        with mock.patch.dict(main.jobs_db, jobs, clear=True):
            context = main.recent_conversation_context(now)
        self.assertEqual(context.count("kullanıcı:"), main.RECENT_CONTEXT_JOBS)
        self.assertNotIn("komut 0", context)
        self.assertNotIn("eski", context)
        self.assertNotIn("sürüyor", context)
        self.assertIn("özet 2", context)
        self.assertIn("rapor 6", context)
        self.assertNotIn("rapor 5", context)
        self.assertNotIn("abcdefghijklmnopqrstuvwxyz123456", context)
        self.assertLess(len(context), 3000)


class ElapsedTimeTests(unittest.TestCase):
    def job(self, status: str, elapsed: int) -> dict:
        return {"id": "job-time", "status": status, "created_at": 1000.0, "elapsed_seconds": elapsed}

    def test_finished_job_keeps_its_duration(self) -> None:
        for status in ("completed", "failed"):
            job = self.job(status, 42)
            with mock.patch.object(main.time, "time", return_value=1000.0 + 5 * 86400):
                main.sync_job_status(job)
            self.assertEqual(job["elapsed_seconds"], 42, status)

    def test_running_job_counts_and_stops_at_its_end(self) -> None:
        process = mock.Mock()
        process.poll.return_value = None
        job = self.job("running", 0)
        job["invocation"] = {"process": process, "log_path": "/nonexistent", "started_at": 1000.0}
        with mock.patch.object(main.time, "time", return_value=1030.0):
            main.sync_job_status(job)
        self.assertEqual(job["elapsed_seconds"], 30)

        def finish(target: dict, _now: float) -> None:
            target["status"] = "completed"

        with mock.patch.object(main, "_sync_job_status_impl", side_effect=finish), mock.patch.object(main, "save_jobs"):
            with mock.patch.object(main.time, "time", return_value=1031.0):
                main.sync_job_status(job)
            with mock.patch.object(main.time, "time", return_value=9000.0):
                main.sync_job_status(job)
        self.assertEqual(job["elapsed_seconds"], 31)


if __name__ == "__main__":
    unittest.main()
