"""T-7197: gh_ci_log reads a failed CI job's log through the credential proxy (redirect followed without auth)."""

from __future__ import annotations

import unittest

from tools import gh_ci_log as g


class ArgparserTests(unittest.TestCase):
    def test_help_builds_parser_without_error(self):
        import contextlib
        import io
        with contextlib.redirect_stdout(io.StringIO()) as out, self.assertRaises(SystemExit) as cm:
            g.main(["--help"])
        self.assertEqual(cm.exception.code, 0)
        self.assertIn("--repo", out.getvalue())

    def test_registered_repo_accepted_unknown_refused(self):
        from unittest import mock
        with mock.patch.object(g.gm, "_set_proxy_context", side_effect=RuntimeError("stop")):
            with self.assertRaises(RuntimeError):
                g.main(["--repo", "pantheon-config", "--job", "1"])
            with contextlib_stderr(), self.assertRaises(SystemExit) as cm:
                g.main(["--repo", "no-such-repo", "--job", "1"])
            self.assertEqual(cm.exception.code, 2)


def contextlib_stderr():
    import contextlib
    import io
    return contextlib.redirect_stderr(io.StringIO())


class ParseResponseTests(unittest.TestCase):
    def test_status_headers_and_body_are_split(self):
        raw = b"HTTP/1.1 302 Found\r\nLocation: https://x.actions.githubusercontent.com/a?sig=1\r\nX-A: b\r\n\r\nbody"
        status, headers, body = g.parse_response(raw)
        self.assertEqual(status, 302)
        self.assertEqual(headers["location"], "https://x.actions.githubusercontent.com/a?sig=1")
        self.assertEqual(body, b"body")

    def test_garbage_is_status_zero(self):
        self.assertEqual(g.parse_response(b"nonsense")[0], 0)


class RedirectHostTests(unittest.TestCase):
    def test_github_log_storage_hosts_are_allowed(self):
        for url in (
            "https://pipelines.actions.githubusercontent.com/abc/_apis/x?sig=1",
            "https://productionresultssa0.blob.core.windows.net/actions-results/x?sv=1",
            "https://results-receiver.actions.githubusercontent.com/x",
        ):
            with self.subTest(url=url):
                self.assertTrue(g.redirect_allowed(url))

    def test_anything_else_is_refused(self):
        for url in (
            "http://pipelines.actions.githubusercontent.com/x",       # not https
            "https://evil.example/x",
            "https://actions.githubusercontent.com.evil.example/x",  # suffix trick
            "https://blob.core.windows.net.evil/x",
            "https://api.github.com/repos/x",                        # never re-enter the API unproxied
            "",
        ):
            with self.subTest(url=url):
                self.assertFalse(g.redirect_allowed(url))


class FailureLinesTests(unittest.TestCase):
    LOG = "\n".join(
        [
            "2026-11-24T10:00:00.0000000Z ok line",
            "2026-11-24T10:00:01.0000000Z FAILED tools/test_x.py::T::test_a - AssertionError",
            "2026-11-24T10:00:02.0000000Z ##[error]Process completed with exit code 1.",
            "2026-11-24T10:00:03.0000000Z another ok",
            "2026-11-24T10:00:04.0000000Z E       assert 1 == 2",
        ]
    )

    def test_failure_markers_are_selected_with_timestamps_stripped(self):
        lines = g.failure_lines(self.LOG)
        self.assertEqual(
            lines,
            [
                "FAILED tools/test_x.py::T::test_a - AssertionError",
                "##[error]Process completed with exit code 1.",
                "E       assert 1 == 2",
            ],
        )

    def test_no_markers_gives_empty(self):
        self.assertEqual(g.failure_lines("2026-11-24T10:00:00.0000000Z fine"), [])


class JobLogEndToEndTests(unittest.TestCase):
    """A fake proxy 302 is followed with no credential headers, and a second redirect is refused."""

    def _run(self, location, *, second_redirect=False):
        from unittest import mock
        sent = {}

        class FakeResp:
            def __init__(self, body): self.body = body
            def read(self, n=-1): return self.body
            def __enter__(self): return self
            def __exit__(self, *a): return False

        class FakeOpener:
            def open(self, req, timeout=None):
                sent["url"] = req.full_url
                sent["headers"] = {k.lower(): v for k, v in req.header_items()}
                if second_redirect:
                    raise g.urllib.error.HTTPError(req.full_url, 302, "refusing a second redirect", {}, None)
                return FakeResp(b"2026-11-24T10:00:01.0000000Z FAILED tools/test_x.py::t - boom\n")

        with mock.patch.object(g, "_proxy_get_raw", return_value=(302, {"location": location}, b"")), \
             mock.patch.object(g.urllib.request, "build_opener", return_value=FakeOpener()):
            return g.job_log("pantheon-config", 1), sent

    def test_redirect_is_followed_without_any_credential_header(self):
        text, sent = self._run("https://results-receiver.actions.githubusercontent.com/x?sig=1")
        self.assertIn("FAILED tools/test_x.py::t", text)
        self.assertEqual(sent["url"], "https://results-receiver.actions.githubusercontent.com/x?sig=1")
        for h in ("authorization", "x-pantheon-cred", "cookie"):
            self.assertNotIn(h, sent["headers"])

    def test_a_disallowed_redirect_host_is_never_contacted(self):
        with self.assertRaises(SystemExit):
            self._run("https://evil.example/x")

    def test_a_second_redirect_is_refused(self):
        with self.assertRaises(g.urllib.error.HTTPError):
            self._run("https://results-receiver.actions.githubusercontent.com/x", second_redirect=True)

    def test_the_real_opener_refuses_redirects(self):
        handler = g._NoRedirect()
        with self.assertRaises(g.urllib.error.HTTPError):
            handler.redirect_request(g.urllib.request.Request("https://a.actions.githubusercontent.com/x"), None, 302, "Found", {}, "https://evil.example/")


class FailedStepTests(unittest.TestCase):
    LOG = "\n".join([
        "2026-11-24T10:00:00.0000000Z ##[group]Run python -m pytest tools/",
        "2026-11-24T10:00:01.0000000Z 22747 passed",
        "2026-11-24T10:00:02.0000000Z ##[endgroup]",
        "2026-11-24T10:00:03.0000000Z ##[group]Run python tools/check_suite_outcome_floor.py x.xml",
        "2026-11-24T10:00:04.0000000Z ##[endgroup]",
        "2026-11-24T10:00:05.0000000Z   skipped 553 tests (incl. xfail), over the budget skipped_max=552 (1 over)",
        "2026-11-24T10:00:06.0000000Z ##[error]Process completed with exit code 1.",
        "2026-11-24T10:00:07.0000000Z ##[group]Run actions/checkout@v4 post",
        "2026-11-24T10:00:08.0000000Z Cleaning up orphan processes",
    ])

    def test_the_step_that_ended_in_error_is_returned_whole(self):
        steps = g.failed_steps(self.LOG)
        self.assertEqual(len(steps), 1)
        self.assertTrue(steps[0][0].startswith("##[group]Run python tools/check_suite_outcome_floor.py"))
        self.assertIn("  skipped 553 tests (incl. xfail), over the budget skipped_max=552 (1 over)", steps[0])
        self.assertEqual(steps[0][-1], "##[error]Process completed with exit code 1.")
        self.assertFalse(any("Cleaning up" in ln for ln in steps[0]))

    def test_no_error_means_no_failed_step(self):
        self.assertEqual(g.failed_steps("2026-11-24T10:00:00.0000000Z ##[group]Run x\nok"), [])


class LongStepTests(unittest.TestCase):
    def test_failure_markers_cut_off_by_the_step_window_are_still_printed(self):
        lines = ["2026-11-24T10:00:00.0000000Z ##[group]Run python -m pytest tools/"]
        lines.append("2026-11-24T10:00:01.0000000Z FAILED tools/test_early.py::t - boom")
        lines += [f"2026-11-24T10:00:02.0000000Z noise {i}" for i in range(100)]
        lines.append("2026-11-24T10:00:03.0000000Z ##[error]Process completed with exit code 1.")
        out = g.render_failed_step(g.failed_steps("\n".join(lines))[0])
        self.assertIn("FAILED tools/test_early.py::t - boom", out)
        self.assertIn("##[error]Process completed with exit code 1.", out)
        self.assertIn("noise 99", out)
        self.assertNotIn("noise 5\n", out)


if __name__ == "__main__":
    unittest.main()
