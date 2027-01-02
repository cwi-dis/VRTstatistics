import io
import threading
import unittest
from contextlib import redirect_stderr
from unittest.mock import Mock, patch

import requests
from VRTrun.runner import RunnerServerPort

from VRTrun import Runner, Session, SessionConfig


def response(status, body=b""):
    result = requests.Response()
    result.status_code = status
    result._content = body
    return result


class SessionWaitTests(unittest.TestCase):
    def setUp(self):
        self.session = Session(SessionConfig(), None, ".")
        self.session.orchestrator = Mock()
        self.session.runners = [Runner(host, host) for host in ("one", "two", "three")]
        for runner in self.session.runners:
            runner.running = Mock()
            runner.running.is_alive.side_effect = [True, False]

    @patch("VRTrun.runner.requests.post")
    def test_interrupt_attempts_every_kill_despite_errors(self, post):
        self.session.runners[0].running.join.side_effect = KeyboardInterrupt
        post.side_effect = [
            requests.Timeout("timed out"),
            response(500),
            response(400, b"400: kill: no process"),
        ]
        with redirect_stderr(io.StringIO()) as errors, self.assertRaises(KeyboardInterrupt):
            self.session.wait()

        self.assertEqual(
            [call.args[0] for call in post.call_args_list],
            [f"http://{r.host}:{RunnerServerPort}/kill" for r in self.session.runners],
        )
        for call in post.call_args_list:
            self.assertGreater(call.kwargs["timeout"], 0)
        self.assertNotIn("400", errors.getvalue())
        self.assertIn("500", errors.getvalue())
        self.assertIn("timed out", errors.getvalue())
        self.session.orchestrator.stop.assert_called_once_with()

    def test_blocked_run_cannot_keep_the_client_alive(self):
        runner = Runner("one", "one")
        release = threading.Event()
        with patch.object(runner, "_run_server_thread", release.wait):
            runner.run()
            try:
                self.assertTrue(runner.running.daemon)
            finally:
                release.set()
                runner.running.join()

    @patch("VRTrun.runner.requests.post")
    def test_interrupt_does_not_rejoin_a_stalled_run(self, post):
        first = self.session.runners[0]
        first.running.join.side_effect = KeyboardInterrupt
        post.return_value = response(200)
        with redirect_stderr(io.StringIO()), self.assertRaises(KeyboardInterrupt):
            self.session.wait()
        self.assertEqual(post.call_count, len(self.session.runners))
        first.running.join.assert_called_once()
        self.assertGreater(first.running.join.call_args.kwargs["timeout"], 0)

    @patch("VRTrun.runner.requests.post")
    def test_standalone_runner_still_stops_on_interrupt(self, post):
        runner = self.session.runners[0]
        runner.running.join.side_effect = KeyboardInterrupt
        post.return_value = response(200)
        with self.assertRaises(KeyboardInterrupt):
            runner.wait()
        post.assert_called_once()

    @patch("VRTrun.runner.requests.post")
    def test_interrupt_skips_completed_runners(self, post):
        first, second, third = self.session.runners
        first.status_code = 0
        second.running.join.side_effect = KeyboardInterrupt
        third.status_code = 503
        post.return_value = response(200)
        with redirect_stderr(io.StringIO()), self.assertRaises(KeyboardInterrupt):
            self.session.wait()
        self.assertEqual(post.call_count, 1)
        self.assertEqual(post.call_args.args[0], f"http://two:{RunnerServerPort}/kill")

    @patch("VRTrun.runner.requests.post")
    def test_normal_wait_preserves_last_failure(self, post):
        for runner, status in zip(self.session.runners, (500, 503, 0)):
            runner.status_code = status
        with redirect_stderr(io.StringIO()):
            self.assertEqual(self.session.wait(), 503)
        post.assert_not_called()
        self.session.orchestrator.stop.assert_called_once_with()
