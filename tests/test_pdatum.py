"""
The pdatum CLI, with the HTTP session replaced. Nothing here reaches a server.

Run from the repository root:  python -m unittest discover -s tests
"""

import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import requests

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pdatum import cli, config, timespec  # noqa: E402
from pdatum.client import MAX_RETRIES, Client, NotReady, PdatumError  # noqa: E402
from pdatum.output import reader_left, run_quietly  # noqa: E402

KEY = "pdatum_" + "k" * 32


class FakeResponse:
    def __init__(self, status=200, body=None, headers=None, text=None):
        self.status_code = status
        self._body = body
        self.headers = headers or {}
        self.text = text if text is not None else json.dumps(body)

    def json(self):
        if self._body is None:
            raise ValueError("no JSON")
        return self._body

    def iter_content(self, chunk_size=1):
        data = self.text.encode("utf-8")
        for start in range(0, len(data), 7):  # small chunks, so a line can span two
            yield data[start:start + 7]


class FakeSession:
    """Answers from a function of (path, params); records every call."""

    def __init__(self, answer):
        self.answer = answer
        self.headers = {}
        self.calls = []
        self.posted = []
        self.timeouts = []

    def get(self, url, params=None, timeout=None, stream=False):
        path = url.split("/api/v1", 1)[1]
        self.calls.append((path, dict(params or {})))
        self.timeouts.append(timeout)
        return self.answer(path, dict(params or {}))

    def post(self, url, params=None, json=None, timeout=None):
        path = url.split("/api/v1", 1)[1]
        self.calls.append((path, dict(params or {})))
        self.timeouts.append(timeout)
        self.posted.append(json)
        return self.answer(path, dict(params or {}))


def pages_of(records, size):
    """An answer() serving `records` as a paged list, cursor = next offset."""

    def answer(path, params):
        start = int(params.get("cursor") or 0)
        chunk = records[start:start + size]
        more = start + size < len(records)
        return FakeResponse(body={
            "data": chunk, "next_cursor": str(start + size) if more else None,
            "total": len(records),
        })

    return answer


class Isolated(unittest.TestCase):
    """A scratch config file, no key in the environment, no runtime key."""

    def setUp(self):
        self.scratch = tempfile.TemporaryDirectory()
        self.env = patch.dict(os.environ, {
            "PDATUM_CONFIG_PATH": os.path.join(self.scratch.name, "config.json"),
        })
        self.env.start()
        for name in ("PDATUM_API_KEY", "PDATUM_URL", "PDATUM_OUTPUT"):
            os.environ.pop(name, None)
        config.set_runtime_key(None)
        cli.set_json_output(False)

    def tearDown(self):
        config.set_runtime_key(None)
        cli.set_json_output(False)
        self.env.stop()
        self.scratch.cleanup()

    def run_cli(self, *args, answer=None):
        """Run `pdatum <args>` through main(). Returns (exit code, stdout, stderr, session)."""
        session = FakeSession(answer or (lambda path, params: FakeResponse(404, {})))
        out, err = io.StringIO(), io.StringIO()
        code = 0
        with patch("pdatum.client.requests.Session", return_value=session), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                cli.main(["pdatum", *args])
            except SystemExit as e:
                code = e.code or 0
        return code, out.getvalue(), err.getvalue(), session


class TimespecTestCase(unittest.TestCase):

    def test_forms(self):
        self.assertEqual(timespec.parse("1727000000"), 1727000000)
        self.assertEqual(timespec.parse("2026-09-01"), 1788220800)
        self.assertEqual(timespec.parse("2026-09-01T00:00:00Z"), 1788220800)
        self.assertEqual(timespec.parse("2026-09-01T02:00:00+02:00"), 1788220800)
        self.assertEqual(timespec.parse("7d", now=1_000_000), 1_000_000 - 7 * 86400)
        self.assertEqual(timespec.parse("12h", now=1_000_000), 1_000_000 - 12 * 3600)
        self.assertEqual(timespec.parse("30m", now=1_000_000), 1_000_000 - 1800)

    def test_nonsense_says_what_it_takes(self):
        with self.assertRaises(ValueError) as caught:
            timespec.parse("last tuesday")
        self.assertIn("7d", str(caught.exception))


class ConfigTestCase(Isolated):

    def test_key_precedence(self):
        self.assertEqual(config.api_key(), (None, None))
        config.save_key("from-file")
        self.assertEqual(config.api_key()[0], "from-file")
        os.environ["PDATUM_API_KEY"] = "from-env"
        self.assertEqual(config.api_key(), ("from-env", "PDATUM_API_KEY"))
        config.set_runtime_key("from-flag")
        self.assertEqual(config.api_key(), ("from-flag", "--api-key"))

    def test_config_path_expands_tilde(self):
        with patch.dict(os.environ, {"PDATUM_CONFIG_PATH": "~/x.json",
                                     "HOME": self.scratch.name,
                                     "USERPROFILE": self.scratch.name}):
            self.assertEqual(config.config_path(), Path(self.scratch.name) / "x.json")

    def test_url(self):
        self.assertEqual(config.base_url(), config.DEFAULT_URL)
        config.set_base_url("http://localhost:8001/")
        self.assertEqual(config.base_url(), "http://localhost:8001")
        os.environ["PDATUM_URL"] = "http://elsewhere.test"
        self.assertEqual(config.base_url(), "http://elsewhere.test")


class ClientTestCase(unittest.TestCase):

    def client(self, answer, sleeps=None):
        session = FakeSession(answer)
        return Client("https://api.test", KEY, session=session,
                      sleep=(sleeps.append if sleeps is not None else lambda s: None)), session

    def test_sends_the_key_and_encodes_parameters(self):
        c, session = self.client(lambda p, q: FakeResponse(body={"data": {}}))
        c.get("/jobs/count", remote=True, brand=None, q="x")
        self.assertEqual(session.headers["Authorization"], f"Bearer {KEY}")
        self.assertEqual(session.calls, [("/jobs/count", {"remote": "true", "q": "x"})])

    def test_waits_out_a_rate_limit(self):
        answers = [FakeResponse(429, {"error": {}}, {"Retry-After": "2"}),
                   FakeResponse(body={"data": "ok"})]
        sleeps = []
        c, _ = self.client(lambda p, q: answers.pop(0), sleeps)
        self.assertEqual(c.get("/me")["data"], "ok")
        self.assertEqual(sleeps, [2.0])

    def test_gives_up_on_a_rate_limit_eventually(self):
        c, session = self.client(lambda p, q: FakeResponse(
            429, {"error": {"code": "rate_limited", "message": "Slow down"}}))
        with self.assertRaises(PdatumError) as caught:
            c.get("/me")
        self.assertEqual(caught.exception.status, 429)
        self.assertEqual(len(session.calls), MAX_RETRIES + 1)

    def test_errors_carry_the_servers_code_and_message(self):
        c, _ = self.client(lambda p, q: FakeResponse(
            400, {"error": {"code": "invalid_parameter", "message": "brand: one of ..."}}))
        with self.assertRaises(PdatumError) as caught:
            c.get("/jobs", brand="nope")
        self.assertEqual(caught.exception.code, "invalid_parameter")
        self.assertIn("brand", caught.exception.message)

    def test_waits_as_long_as_the_server_may_take(self):
        # nginx gives the server 180s. Waiting less turns a slow answer --
        # a first awards lookup -- into an error, and the answer into waste.
        c, session = self.client(lambda p, q: FakeResponse(body={"data": {}}))
        c.get("/awards", name="Acme Corp")
        c.post("/companies/resolve", {"name": "Acme"})
        for connect, read in session.timeouts:
            self.assertGreater(read, 180)
            self.assertLess(connect, 60)

    def test_slow_is_not_unreachable(self):
        def raising(error):
            def answer(path, params):
                raise error
            return answer

        c, _ = self.client(raising(requests.exceptions.ReadTimeout()))
        with self.assertRaises(PdatumError) as caught:
            c.get("/awards", name="Acme Corp")
        self.assertIn("to answer. Try again.", caught.exception.message)

        c, _ = self.client(raising(requests.exceptions.ConnectTimeout()))
        with self.assertRaises(PdatumError) as caught:
            c.get("/me")
        self.assertIn("Could not reach", caught.exception.message)

    def test_a_202_is_never_handed_back_as_the_answer(self):
        """It says what is being read, in another shape: a count would read it as nothing."""
        waiting = FakeResponse(202, {"data": {"status": "waiting", "states": ["ny", "tx"]}},
                               {"Retry-After": "3600"})
        c, _ = self.client(lambda p, q: waiting)
        with self.assertRaises(NotReady) as caught:
            c.get("/warn/count", state=["tx", "ny"])
        self.assertEqual((caught.exception.status, caught.exception.code), (202, "not_ready"))
        self.assertIn("Not read yet: NY, TX", caught.exception.message)
        self.assertIn("in about 60 minutes", caught.exception.message)

        # unless the caller shows what is being read, and a POST that queues is answered so
        self.assertEqual(c.get("/bdc/books/SCM", pending_ok=True)["data"]["status"], "waiting")
        self.assertEqual(c.post("/bdc/books", {"ticker": "SCM"})["data"]["status"], "waiting")

    def test_an_error_without_json_still_says_something(self):
        c, _ = self.client(lambda p, q: FakeResponse(502, None, text="<html>bad gateway"))
        with self.assertRaises(PdatumError) as caught:
            c.get("/me")
        self.assertIn("502", caught.exception.message)

    def test_pages_follows_the_cursor_to_the_end(self):
        records = [{"id": n} for n in range(7)]
        seen = []
        c, session = self.client(pages_of(records, 3))
        got = list(c.pages("/jobs", on_page=lambda n, total: seen.append((n, total)), limit=3))
        self.assertEqual(got, records)
        self.assertEqual(seen, [(3, 7), (6, 7), (7, 7)])
        self.assertEqual([q.get("cursor") for _, q in session.calls], [None, "3", "6"])


class CommandTestCase(Isolated):

    def setUp(self):
        super().setUp()
        os.environ["PDATUM_API_KEY"] = KEY

    def test_pull_writes_json_lines_and_reports_on_stderr(self):
        records = [{"id": n} for n in range(1200)]
        code, out, err, session = self.run_cli("jobs", "pull", "--q", "nurse",
                                               answer=pages_of(records, 500))
        self.assertEqual(code, 0, err)
        lines = [json.loads(x) for x in out.splitlines()]
        self.assertEqual(lines, records)
        self.assertIn("pulled 1,200 of 1,200 jobs", err)
        self.assertEqual(session.calls[0][1]["limit"], 500)
        self.assertEqual(session.calls[0][1]["q"], "nurse")

    def test_pull_stops_at_max(self):
        records = [{"id": n} for n in range(50)]
        _, out, _, _ = self.run_cli("jobs", "pull", "--max", "7", answer=pages_of(records, 500))
        self.assertEqual(len(out.splitlines()), 7)

    def test_changes_says_where_to_resume(self):
        records = [{"id": 1, "changed_at": 100}, {"id": 2, "changed_at": 250}]
        code, out, err, session = self.run_cli("jobs", "changes", "--since", "50",
                                               answer=pages_of(records, 500))
        self.assertEqual(code, 0, err)
        self.assertEqual(len(out.splitlines()), 2)
        self.assertIn("--since 249", err)
        self.assertEqual(session.calls[0][1]["since"], 50)

    def test_relative_times_are_sent_as_epochs(self):
        _, _, err, session = self.run_cli(
            "jobs", "count", "--posted-since", "7d",
            answer=lambda p, q: FakeResponse(body={"data": {"count": 3}}))
        sent = session.calls[0][1]["posted_since"]
        self.assertIsInstance(sent, int)

    def test_a_bad_time_is_a_usage_error(self):
        code, _, err, session = self.run_cli("jobs", "count", "--posted-since", "whenever")
        self.assertEqual(code, 2)
        self.assertEqual(session.calls, [])

    def test_json_works_after_the_subcommand(self):
        code, out, _, _ = self.run_cli(
            "jobs", "count", "--json",
            answer=lambda p, q: FakeResponse(body={"data": {"count": 42}}))
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out), {"count": 42})

    def test_json_as_another_options_value_stays_a_value(self):
        _, _, _, session = self.run_cli(
            "jobs", "count", "--q", "--json",
            answer=lambda p, q: FakeResponse(body={"data": {"count": 0}}))
        self.assertEqual(session.calls[0][1]["q"], "--json")

    def test_json_after_every_flag_is_still_ours(self):
        # pkanban 0.7.0 kept this list by hand, missed a new flag, and shipped
        # `login --no-wait --json` failing "No such option: --json".
        from typer.main import get_command

        flags, pending = set(), [get_command(cli.app)]
        while pending:
            command = pending.pop()
            for param in command.params:
                if getattr(param, "is_flag", False):
                    flags.update(param.opts)
                    flags.update(param.secondary_opts)
            pending.extend(getattr(command, "commands", {}).values())
        flags -= {"--json", "--help"}
        self.assertIn("--not-remote", flags)
        for flag in sorted(flags):
            with self.subTest(flag=flag):
                argv = ["pdatum", "jobs", "list", flag, "--json"]
                self.assertTrue(cli.extract_json_flag(argv))
                self.assertEqual(argv, ["pdatum", "jobs", "list", flag])

    def test_json_after_a_flag_reaches_the_command(self):
        code, out, _, session = self.run_cli(
            "jobs", "count", "--remote", "--json",
            answer=lambda p, q: FakeResponse(body={"data": {"count": 3}}))
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out), {"count": 3})

    def test_nothing_after_double_dash_is_an_option(self):
        argv = ["pdatum", "employers", "get", "--", "-k"]
        self.assertIsNone(cli.extract_api_key(argv))
        self.assertFalse(cli.extract_json_flag(argv))
        self.assertEqual(argv, ["pdatum", "employers", "get", "--", "-k"])

    def test_api_key_flag_is_used_and_never_saved(self):
        os.environ.pop("PDATUM_API_KEY")
        other = "pdatum_" + "o" * 32
        _, _, _, session = self.run_cli(
            "me", "-k", other,
            answer=lambda p, q: FakeResponse(body={"data": {
                "name": "n", "holder": "h", "prefix": "p", "scopes": [], "expires_at": None,
                "usage": {}}}))
        self.assertEqual(session.headers["Authorization"], f"Bearer {other}")
        self.assertFalse(config.config_path().exists())

    def test_no_key_says_how_to_get_one(self):
        os.environ.pop("PDATUM_API_KEY")
        code, out, err, session = self.run_cli("jobs", "count")
        self.assertEqual(code, 1)
        self.assertIn("PDATUM_API_KEY", err)
        self.assertEqual(session.calls, [])

    def test_errors_are_json_on_stderr_in_json_mode(self):
        code, out, err, _ = self.run_cli(
            "--json", "jobs", "get", "5",
            answer=lambda p, q: FakeResponse(404, {"error": {"code": "not_found",
                                                             "message": "No job 5."}}))
        self.assertEqual(code, 1)
        self.assertEqual(out, "")
        self.assertEqual(json.loads(err), {"error": "No job 5.", "code": "not_found",
                                           "status": 404})

    def test_key_save_checks_the_key_first(self):
        os.environ.pop("PDATUM_API_KEY")
        code, _, err, _ = self.run_cli(
            "key", "save", KEY,
            answer=lambda p, q: FakeResponse(401, {"error": {"code": "invalid_key",
                                                             "message": "Not ours."}}))
        self.assertEqual(code, 1)
        self.assertFalse(config.config_path().exists())

        me = {"data": {"name": "n", "holder": "h", "prefix": KEY[:15]}}
        code, _, err, _ = self.run_cli("key", "save", KEY,
                                       answer=lambda p, q: FakeResponse(body=me))
        self.assertEqual(code, 0, err)
        self.assertEqual(config.api_key()[0], KEY)

    def test_click_does_not_expand_arguments(self):
        """On Windows Click turns "~4,100" into a home directory and "*.py"
        into a list of files, unless told not to."""
        with patch.object(cli, "app") as app:
            cli.main(["pdatum", "jobs", "count", "--q", "~4,100"])
        self.assertIs(app.call_args.kwargs["windows_expand_args"], False)

    def test_skill_needs_no_key_and_no_network(self):
        os.environ.pop("PDATUM_API_KEY")
        code, out, _, session = self.run_cli("skill")
        self.assertEqual(code, 0)
        self.assertIn("pdatum jobs count", out)
        self.assertEqual(session.calls, [])

    def test_guide_needs_no_key(self):
        os.environ.pop("PDATUM_API_KEY")
        code, out, _, session = self.run_cli(
            "guide", answer=lambda p, q: FakeResponse(body=None, text="# pdatum API"))
        self.assertEqual(code, 0)
        self.assertIn("# pdatum API", out)
        self.assertEqual(session.calls[0][0], "/docs")
        self.assertNotIn("Authorization", session.headers)


# Text a crawled job or a user can really contain: a lowercase tag rich would
# swallow, a closing tag that matches nothing, markup that must stay literal.
HOSTILE = ["Nurse [per diem]", "[remote] Analyst", "Q3 [/x] plan", "[red]not red[/red]"]


class HostileTextTestCase(Isolated):
    """rich reads [brackets] as markup. Nothing printed may be altered by that."""

    def setUp(self):
        super().setUp()
        os.environ["PDATUM_API_KEY"] = KEY

    def job(self, name):
        return {
            "id": 7, "posted_at": 1788220800, "first_seen_at": 1788220800,
            "company": name, "position": name, "location": name, "remote": False,
            "open": True, "salary_min": None, "salary_max": None, "salary_currency": name,
            "application_url": "https://example.com/?a[b]=" + name, "description": name,
        }

    def test_job_listing_and_job_detail_print_as_written(self):
        for name in HOSTILE:
            with self.subTest(name=name):
                code, out, err, _ = self.run_cli(
                    "jobs", "search", answer=pages_of([self.job(name)], 20))
                self.assertEqual(code, 0, err)
                self.assertGreaterEqual(out.count(name), 1, out)

                code, out, err, _ = self.run_cli(
                    "jobs", "get", "7",
                    answer=lambda p, q: FakeResponse(body={"data": self.job(name)}))
                self.assertEqual(code, 0, err)
                self.assertGreaterEqual(out.count(name), 3, out)  # position, company, location

    def employer(self, name):
        return {
            "slug": "acme", "name": name, "domain": name, "hiring": True,
            "open_postings": {"jobwolverine": 1},
            "facts": [{"key": name, "value": name, "source": name, "observed_at": 1788220800}],
        }

    def test_employer_listing_and_detail_print_as_written(self):
        for name in HOSTILE:
            with self.subTest(name=name):
                code, out, err, _ = self.run_cli(
                    "employers", "list", answer=pages_of([self.employer(name)], 20))
                self.assertEqual(code, 0, err)
                self.assertIn(name, out)

                code, out, err, _ = self.run_cli(
                    "employers", "get", "acme",
                    answer=lambda p, q: FakeResponse(body={"data": self.employer(name)}))
                self.assertEqual(code, 0, err)
                self.assertGreaterEqual(out.count(name), 4, out)  # name, key, value, source

    def test_a_structured_fact_value_is_json_not_a_python_repr(self):
        value = [{"board": "10xgenomics", "how": "crawled", "jobs": 34, "ok": True, "x": None}]
        e = self.employer("Acme")
        e["facts"] = [{"key": "job_boards", "value": value, "source": "feeds",
                       "observed_at": 1788220800}]
        code, out, err, _ = self.run_cli(
            "employers", "get", "acme", answer=lambda p, q: FakeResponse(body={"data": e}))
        self.assertEqual(code, 0, err)
        # The table folds a long cell across lines, so look for short tokens
        # that cannot be split: JSON's spelling, not Python's.
        for token in ('"crawled"', '"ok":', "true", "null"):
            self.assertIn(token, out)
        for token in ("'board'", "True", "None"):
            self.assertNotIn(token, out)

    def test_fact_value_keeps_text_and_writes_the_rest_as_json(self):
        self.assertEqual(cli.fact_value("kula"), "kula")
        self.assertEqual(cli.fact_value(34), "34")
        self.assertEqual(cli.fact_value(True), "true")
        self.assertEqual(cli.fact_value(None), "null")
        value = [{"board": "10xgenomics", "ok": True}]
        self.assertEqual(cli.fact_value(value), json.dumps(value))

    def test_an_error_message_is_not_markup_and_goes_to_stderr(self):
        for name in HOSTILE:
            with self.subTest(name=name):
                code, out, err, _ = self.run_cli(
                    "jobs", "count", answer=lambda p, q: FakeResponse(
                        400, {"error": {"code": "invalid_parameter",
                                        "message": f"limit: expected a number, got {name!r}"}}))
                self.assertEqual(code, 1)
                self.assertEqual(out, "")
                self.assertIn(name, err)

    def test_an_error_is_not_reflowed_to_the_terminal_width(self):
        os.environ.pop("PDATUM_API_KEY")
        with patch.dict(os.environ, {"COLUMNS": "40"}):
            code, out, err, _ = self.run_cli("jobs", "count")
        self.assertEqual(code, 1)
        self.assertIn("pdatum key save <key>", err)  # on one line, not split at 40 columns


REPO = Path(__file__).resolve().parents[1]


def dead_pipe():
    """A pipe's write end with nobody holding the read end: every write fails."""
    read_end, write_end = os.pipe()
    os.close(read_end)
    return write_end


def pdatum_process(*args, stdout, stderr):
    env = dict(os.environ, PYTHONPATH=str(REPO), PDATUM_CONFIG_PATH=os.devnull)
    for name in ("PDATUM_API_KEY", "PDATUM_URL", "PDATUM_OUTPUT"):
        env.pop(name, None)
    return subprocess.run(
        [sys.executable, "-m", "pdatum", *args],
        stdout=stdout, stderr=stderr, env=env, timeout=60,
    )


def assert_quiet_exit(case, done, windows_status, posix_statuses):
    """No 120 on any platform; the status exact where this code decides it.

    On Windows a closed pipe is EINVAL, which rich and Click do not know, so the
    status is ours: before this it was 120 for stderr. On POSIX they already turn
    EPIPE into a quiet exit 1 themselves, and what they choose is not ours to pin.
    """
    case.assertNotEqual(done.returncode, 120)
    if os.name == "nt":
        case.assertEqual(done.returncode, windows_status)
    else:
        case.assertIn(done.returncode, posix_statuses)


class ReaderLeftTestCase(unittest.TestCase):
    """`pdatum ... | head`: the reader goes, and that is not a crash.

    Left alone the next write raises, usually in the interpreter's final flush
    where no handler is waiting: a traceback, and exit status 120. These run the
    real CLI in a subprocess against a pipe that nobody is reading.
    """

    def test_a_reader_that_left_stdout_is_not_an_error(self):
        stdout = dead_pipe()
        try:
            done = pdatum_process("--help", stdout=stdout, stderr=subprocess.PIPE)
        finally:
            os.close(stdout)
        self.assertEqual(done.stderr, b"", done.stderr.decode(errors="replace"))
        assert_quiet_exit(self, done, windows_status=0, posix_statuses=(0, 1))

    def test_a_short_output_that_fails_in_the_final_flush_is_quiet_too(self):
        stdout = dead_pipe()
        try:
            done = pdatum_process("--version", stdout=stdout, stderr=subprocess.PIPE)
        finally:
            os.close(stdout)
        self.assertEqual(done.stderr, b"", done.stderr.decode(errors="replace"))
        assert_quiet_exit(self, done, windows_status=0, posix_statuses=(0, 1))

    def test_a_reader_that_left_stderr_keeps_the_commands_own_status(self):
        """A usage error is status 2; a closed stderr must not turn it into 120."""
        stderr = dead_pipe()
        try:
            done = pdatum_process("--no-such-option", stdout=subprocess.PIPE, stderr=stderr)
        finally:
            os.close(stderr)
        self.assertEqual(done.stdout, b"")
        assert_quiet_exit(self, done, windows_status=2, posix_statuses=(1, 2))

    def test_run_quietly_returns_the_status_the_command_exits_with(self):
        def fails():
            raise SystemExit(3)

        self.assertEqual(run_quietly(fails), 3)
        self.assertEqual(run_quietly(lambda: None), 0)

    def test_run_quietly_still_raises_an_error_that_is_not_a_reader_leaving(self):
        def broken():
            raise PermissionError("not a pipe")

        with self.assertRaises(PermissionError):
            run_quietly(broken)

    def test_reader_left_means_a_closed_pipe_and_nothing_else(self):
        self.assertTrue(reader_left(BrokenPipeError()))
        self.assertFalse(reader_left(PermissionError()))
        self.assertFalse(reader_left(FileNotFoundError()))


if __name__ == "__main__":
    unittest.main()


class BookTestCase(Isolated):
    """pdatum bdc: a lender's book, by ticker (wolverine card #906)."""

    VERSION = "87adfe96d67108e288f5"
    TABLES = {
        "positions": '{"as_of":1,"company":"acme","mark":90.0}\n{"as_of":2,"company":"acme","mark":88.5}\n',
        "figures": '{"key":"totals.nav","unit":"usd","value":252812000}\n',
    }

    def setUp(self):
        super().setUp()
        os.environ["PDATUM_API_KEY"] = KEY

    def manifest(self, **changes):
        import hashlib

        data = {
            "ticker": "WHF", "lender": "whf", "name": "WhiteHorse Finance, Inc.",
            "status": "ready", "version": self.VERSION, "recorded_at": 1791161463,
            "as_of": 1782777600, "quarters": 16, "request": None,
            "caveats": ["Other lenders mark 17% [per diem] of this book."],
            "tables": {name: {"rows": text.count("\n"),
                              "sha256": hashlib.sha256(text.encode()).hexdigest()}
                       for name, text in self.TABLES.items()},
        }
        data.update(changes)
        return data

    def answer(self, manifest=None, tables=None):
        tables = tables or self.TABLES

        def answer(path, params):
            if path == "/bdc/books/WHF":
                return FakeResponse(body={"data": manifest or self.manifest()})
            name = path.rsplit("/", 1)[1]
            return FakeResponse(text=tables[name], headers={"X-Book-Version": self.VERSION})

        return answer

    def test_request_posts_one_ticker(self):
        code, out, err, session = self.run_cli(
            "bdc", "request", "scm",
            answer=lambda p, q: FakeResponse(202, {"data": {"ticker": "SCM", "status": "queued"}}))
        self.assertEqual(code, 0, err)
        self.assertEqual(session.posted, [{"ticker": "scm"}])
        self.assertEqual(session.calls[0][0], "/bdc/books")
        self.assertIn("SCM: queued", out)

    def test_book_prints_the_caveats_as_written(self):
        code, out, err, _ = self.run_cli("bdc", "book", "whf", answer=self.answer())
        self.assertEqual(code, 0, err)
        self.assertIn("version " + self.VERSION, out)
        self.assertIn("[per diem]", out, "a caveat is server text, printed literally")

    def test_a_book_being_read_says_so(self):
        answer = lambda p, q: FakeResponse(202, {"data": {"ticker": "SCM", "status": "reading"}})
        code, out, err, _ = self.run_cli("bdc", "book", "SCM", answer=answer)
        self.assertEqual(code, 0, err)
        self.assertIn("SCM: reading, not read yet", out)

    def test_pull_writes_every_table_and_the_manifest(self):
        folder = os.path.join(self.scratch.name, "whf")
        code, out, err, session = self.run_cli("bdc", "pull", "WHF", "--out", folder,
                                               answer=self.answer())
        self.assertEqual(code, 0, err)
        self.assertEqual(out.strip(), folder)
        self.assertIn("positions: 2 rows", err)
        for name, text in self.TABLES.items():
            with open(os.path.join(folder, name + ".jsonl"), encoding="utf-8") as f:
                self.assertEqual(f.read(), text)
        with open(os.path.join(folder, "manifest.json"), encoding="utf-8") as f:
            self.assertEqual(json.load(f)["version"], self.VERSION)
        self.assertEqual(session.calls[1][1], {"version": self.VERSION},
                         "tables are fetched at the manifest's version")

    def test_pull_refuses_a_table_that_is_not_what_the_manifest_promised(self):
        tampered = dict(self.TABLES, figures='{"key":"totals.nav","value":1}\n')
        folder = os.path.join(self.scratch.name, "whf")
        code, _, err, _ = self.run_cli("bdc", "pull", "WHF", "--out", folder,
                                       answer=self.answer(tables=tampered))
        self.assertEqual(code, 1)
        self.assertIn("figures arrived different from what the manifest promises", err)

    def test_a_book_nobody_asked_for_says_how_to_ask(self):
        """The server's message names the API call; from here, the command is the answer."""
        answer = lambda p, q: FakeResponse(404, {"error": {
            "code": "not_found",
            "message": 'No book for FSK. POST /api/v1/bdc/books with {"ticker": "FSK"} to have it read.'}})
        for command in ("book", "pull"):
            with self.subTest(command=command):
                code, _, err, _ = self.run_cli("bdc", command, "fsk", answer=answer)
                self.assertEqual(code, 1)
                self.assertIn("pdatum bdc request FSK", err)
                self.assertNotIn("POST", err)

    def test_a_book_with_nothing_to_read_says_why_and_how_to_read_it_again(self):
        """A server that starts first reads itself answers 404 only with a reason."""
        why = ("No book for AAPL: its read on 2026-10-21 failed. AAPL (Apple Inc.) is not "
               "a business development company: it has never elected to be regulated as one")
        answer = lambda p, q: FakeResponse(404, {"error": {"code": "not_found", "message": why}})
        code, _, err, _ = self.run_cli("bdc", "book", "aapl", answer=answer)
        self.assertEqual(code, 1)
        self.assertIn("not a business development company", err)
        self.assertIn("pdatum bdc request AAPL", err)

        # as of a time, there is nothing to read again: the reason alone
        then = "No book for WHF was recorded by 2023-11-14."
        answer = lambda p, q: FakeResponse(404, {"error": {"code": "not_found", "message": then}})
        code, _, err, _ = self.run_cli("bdc", "book", "WHF", "--recorded-at", "1700000000",
                                       answer=answer)
        self.assertEqual(code, 1)
        self.assertIn("recorded by 2023-11-14", err)
        self.assertNotIn("bdc request", err)

    def test_a_first_read_says_to_come_back(self):
        answer = lambda p, q: FakeResponse(202, {"data": {"ticker": "FSK", "status": "queued"}},
                                           {"Retry-After": "600"})
        code, out, err, _ = self.run_cli("bdc", "book", "FSK", answer=answer)
        self.assertEqual(code, 0, err)
        self.assertIn("FSK: queued, not read yet", out)
        self.assertIn("Ask again later: pdatum bdc book FSK", out)

    def test_pull_refuses_a_book_not_read_yet(self):
        answer = lambda p, q: FakeResponse(202, {"data": {"ticker": "WHF", "status": "queued"}})
        code, _, err, _ = self.run_cli("bdc", "pull", "WHF", answer=answer)
        self.assertEqual(code, 1)
        self.assertIn("WHF has no book yet: it is queued", err)

    def test_pull_json_reports_what_it_wrote(self):
        folder = os.path.join(self.scratch.name, "whf")
        code, out, err, _ = self.run_cli("bdc", "pull", "WHF", "--out", folder, "--json",
                                         answer=self.answer())
        self.assertEqual(code, 0, err)
        result = json.loads(out)
        self.assertEqual(result["tables"], {"positions": 2, "figures": 1})
        self.assertEqual(result["version"], self.VERSION)


class AwardsTestCase(Isolated):
    """pdatum awards: federal awards by company name (wolverine card #761)."""

    def setUp(self):
        super().setUp()
        os.environ["PDATUM_API_KEY"] = KEY

    def data(self, **changes):
        group = {"count": 12, "amount": 48210000, "capped": False,
                 "latest_period_end": 1814313600, "agencies": ["Department of Defense"],
                 "largest": []}
        data = {
            "names": ["Acme Corp"], "employer": None, "found": True,
            "recipients": [{
                "name": "ACME CORP [x]", "spellings": ["ACME CORP"], "one_word_name": False,
                "contracts": dict(group, capped=True),
                "idvs": dict(group, count=3, amount=None, latest_period_end=None),
            }],
            "loans_only": ["ACME CORPORATION"], "source": "usaspending.gov",
            "observed_at": 1791475191,
        }
        data.update(changes)
        return data

    def answering(self, data, status=200):
        return lambda path, params: FakeResponse(status, data if status != 200 else {"data": data})

    def test_names_are_sent_as_repeated_parameters(self):
        code, out, err, session = self.run_cli(
            "awards", "Acme", "Acme Corp", "--employer", "acme", answer=self.answering(self.data()))
        self.assertEqual(code, 0, err)
        path, params = session.calls[0]
        self.assertEqual(path, "/awards")
        self.assertEqual(params, {"name": ["Acme", "Acme Corp"], "employer": "acme"})

    def test_the_table_marks_capped_counts_and_never_shows_a_vehicle_as_zero(self):
        code, out, err, _ = self.run_cli("awards", "Acme Corp", answer=self.answering(self.data()))
        self.assertEqual(code, 0, err)
        self.assertIn("ACME CORP [x]", out)          # escaped, not read as markup
        self.assertIn("12+", out)                    # capped
        self.assertIn("$48,210,000", out)
        self.assertNotIn("$0", out)                  # the IDV has no amount
        self.assertIn("2027-06-30", out)
        self.assertIn("loans only, not counted: ACME CORPORATION", out)

    def test_json_is_the_data_as_served(self):
        data = self.data()
        code, out, err, _ = self.run_cli("awards", "Acme Corp", "--json", answer=self.answering(data))
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out), data)

    def test_a_one_word_name_is_flagged(self):
        data = self.data()
        data["recipients"][0]["one_word_name"] = True
        _, out, _, _ = self.run_cli("awards", "Alloy", answer=self.answering(data))
        self.assertIn("one-word name", out)

    def test_nothing_found_says_so(self):
        data = self.data(found=False, recipients=[], loans_only=[], names=["Pepper Palace"])
        code, out, err, _ = self.run_cli("awards", "Pepper Palace", answer=self.answering(data))
        self.assertEqual(code, 0, err)
        self.assertIn("no federal awards to a recipient named Pepper Palace", out)

    def test_a_name_or_an_employer_is_required(self):
        code, out, err, session = self.run_cli("awards")
        self.assertEqual(code, 2)
        self.assertEqual(session.calls, [])

    def test_a_source_that_did_not_answer_is_an_error_not_an_empty_answer(self):
        error = {"error": {"code": "source_unavailable", "message": "USAspending did not answer."}}
        code, out, err, _ = self.run_cli("awards", "Acme Corp", "--json",
                                         answer=self.answering(error, status=503))
        self.assertEqual(code, 1)
        self.assertEqual(out, "")
        self.assertEqual(json.loads(err)["code"], "source_unavailable")


class CompaniesTestCase(Isolated):
    """pdatum companies: the registry, by slug and by name (wolverine card #880)."""

    def setUp(self):
        super().setUp()
        os.environ["PDATUM_API_KEY"] = KEY

    def answering(self, data, status=200):
        return lambda path, params: FakeResponse(status, {"data": data})

    def test_an_unquoted_name_is_one_name(self):
        data = {"name": "Acme Buyer, Inc.", "status": "matched", "company": "acme-buyer-inc",
                "request": None}
        code, out, err, session = self.run_cli("companies", "resolve", "Acme", "Buyer,", "Inc.",
                                               answer=self.answering(data))
        self.assertEqual(code, 0, err)
        self.assertEqual(session.calls[0], ("/companies/resolve", {"name": "Acme Buyer, Inc."}))
        self.assertIn("Acme Buyer, Inc.: acme-buyer-inc", out)

    def test_request_posts_the_name_and_says_how_to_follow_it(self):
        data = {"name": "Zeta [Holdings]", "status": "unknown", "similar": [],
                "request": {"name": "Zeta [Holdings]", "status": "queued", "hits": None,
                            "lenders": None, "message": None, "requested_at": 1791475191,
                            "started_at": None, "finished_at": None}}
        code, out, err, session = self.run_cli("companies", "request", "Zeta [Holdings]",
                                               answer=self.answering(data, 202))
        self.assertEqual(code, 0, err)
        self.assertEqual(session.posted, [{"name": "Zeta [Holdings]"}])
        self.assertIn("no company we hold is named Zeta [Holdings]", out)  # escaped, not markup
        self.assertIn("search: queued", out)
        self.assertIn('pdatum companies resolve "Zeta [Holdings]"', out)

    def test_unknown_without_a_search_says_how_to_start_one(self):
        data = {"name": "Acme Buyer", "status": "unknown", "request": None,
                "similar": [{"company": "acme-buyer-inc", "name": "Acme Buyer, Inc.",
                             "how": "spelling"}]}
        _, out, _, _ = self.run_cli("companies", "resolve", "Acme Buyer",
                                    answer=self.answering(data))
        self.assertIn("none of them a match", out)
        self.assertIn("acme-buyer-inc", out)
        self.assertIn('pdatum companies request "Acme Buyer"', out)

    def test_a_search_lists_its_lenders(self):
        data = {"name": "Zeta", "status": "unknown", "similar": [],
                "request": {"name": "Zeta", "status": "reading", "hits": 4, "message": None,
                            "lenders": [{"cik": "0000000002", "name": "Other Capital Corp",
                                         "status": "reading"}],
                            "requested_at": 1, "started_at": 2, "finished_at": None}}
        _, out, _, _ = self.run_cli("companies", "resolve", "Zeta", answer=self.answering(data))
        self.assertIn("Other Capital Corp (0000000002): reading", out)

    def test_a_merged_slug_says_where_it_went(self):
        data = {"slug": "acme-midco-llc", "name": "Acme Midco, LLC",
                "merged_into": "acme-buyer-inc", "merged_at": 1791475191}
        code, out, err, session = self.run_cli("companies", "get", "acme-midco-llc",
                                               answer=self.answering(data))
        self.assertEqual(code, 0, err)
        self.assertEqual(session.calls[0][0], "/companies/acme-midco-llc")
        self.assertIn("was merged into acme-buyer-inc", out)
        self.assertIn("pdatum companies get acme-buyer-inc", out)

    def test_get_shows_names_and_holders(self):
        data = {"slug": "acme-buyer-inc", "name": "Acme Fastening", "domain": None,
                "employer": None, "lenders": ["whf"], "created_at": 1, "merged_into": None,
                "names": [{"name": "Acme Buyer, Inc.", "kind": "legal", "source": "whf-10q",
                           "recorded_at": 1789862400}],
                "retired_names": [{"name": "ACME | First Lien", "kind": "legal",
                                   "source": "whf-10q", "recorded_at": 1, "retired_at": 1790000000}],
                "held_by": [{"lender": "whf", "ticker": "WHF", "book": "direct",
                             "first_as_of": 1664496000, "last_as_of": 1782777600}]}
        code, out, err, _ = self.run_cli("companies", "get", "acme-buyer-inc",
                                         answer=self.answering(data))
        self.assertEqual(code, 0, err)
        for text in ("Acme Fastening", "Acme Buyer, Inc.", "ACME | First Lien", "retired",
                     "WHF", "2022-09-30", "2026-06-30"):
            self.assertIn(text, out)

    def test_a_slug_is_sent_as_one_path_segment(self):
        _, _, _, session = self.run_cli("companies", "get", "../me",
                                        answer=self.answering({"merged_into": None}, 404))
        self.assertEqual(session.calls[0][0], "/companies/..%2Fme")

    def test_pull_streams_every_page(self):
        records = [{"slug": "c%d" % i} for i in range(3)]
        code, out, err, session = self.run_cli("companies", "pull", "--lender", "WHF",
                                               answer=pages_of(records, 2))
        self.assertEqual(code, 0, err)
        self.assertEqual([json.loads(x)["slug"] for x in out.splitlines()], ["c0", "c1", "c2"])
        self.assertEqual(session.calls[0][1]["lender"], "WHF")
        self.assertIn("pulled 3 of 3 companies", err)


class WarnTestCase(Isolated):
    """pdatum warn: state WARN notices, and which states are read (wolverine card #993)."""

    def setUp(self):
        super().setUp()
        os.environ["PDATUM_API_KEY"] = KEY

    def notice(self, n, employer="Acme Corp", **links):
        record = {"id": n, "state": "tx", "employer": employer, "location": "Bedford",
                  "workers": 1200, "kind": None, "notice_at": 1716422400,
                  "effective_at": 1716249600, "company": None, "matched": None,
                  "employer_slug": None, "observed_at": 1790553600, "changed_at": 1790553600 + n,
                  "source": "https://www.twc.texas.gov/data-reports/warn-notice"}
        record.update(links)
        return record

    def test_list_sends_the_filters_and_shows_what_is_ours(self):
        records = [self.notice(1, company="acme-buyer-inc", employer_slug="acme")]
        code, out, err, session = self.run_cli(
            "warn", "list", "--state", "TX", "-s", "ca", "--company", "acme-buyer-inc",
            "-q", "acme", "--notice-since", "1700000000", answer=pages_of(records, 20))
        self.assertEqual(code, 0, err)
        path, params = session.calls[0]
        self.assertEqual(path, "/warn")
        self.assertEqual(params["state"], ["tx", "ca"])
        self.assertEqual((params["company"], params["q"], params["notice_since"]),
                         ("acme-buyer-inc", "acme", 1700000000))
        for text in ("2024-05-23", "TX", "Acme Corp", "1,200", "acme-buyer-inc, acme",
                     "pdatum warn states"):
            self.assertIn(text, out)

    def test_hostile_employer_names_print_as_written(self):
        for name in HOSTILE:
            with self.subTest(name=name):
                code, out, err, _ = self.run_cli(
                    "warn", "list", answer=pages_of([self.notice(1, employer=name)], 20))
                self.assertEqual(code, 0, err)
                self.assertIn(name, out)

    def test_pull_streams_every_page(self):
        records = [self.notice(i) for i in range(3)]
        code, out, err, session = self.run_cli("warn", "pull", "--employer", "acme",
                                               answer=pages_of(records, 2))
        self.assertEqual(code, 0, err)
        self.assertEqual([json.loads(x)["id"] for x in out.splitlines()], [0, 1, 2])
        self.assertEqual(session.calls[0][1]["employer"], "acme")
        self.assertIn("pulled 3 of 3 notices", err)

    def test_changes_says_where_to_start_next_time(self):
        records = [self.notice(i) for i in (1, 2)]
        code, out, err, session = self.run_cli("warn", "changes", "--since", "1790000000",
                                               answer=pages_of(records, 20))
        self.assertEqual(code, 0, err)
        self.assertEqual(session.calls[0], ("/warn/changes",
                                            {"since": 1790000000, "limit": 500}))
        self.assertEqual(len(out.splitlines()), 2)
        self.assertIn("pdatum warn changes --since 1790553601", err)

    def test_count_prints_the_number(self):
        code, out, err, session = self.run_cli(
            "warn", "count", "--state", "nj",
            answer=lambda p, q: FakeResponse(body={"data": {"count": 2385}}))
        self.assertEqual(code, 0, err)
        self.assertEqual(session.calls[0], ("/warn/count", {"state": ["nj"]}))
        self.assertEqual(out.strip(), "2,385")

    def test_states_shows_what_is_read_and_why_the_rest_is_not(self):
        data = [
            {"state": "tx", "read": True, "unread_because": None,
             "source": {"name": "Texas Workforce Commission", "url": "https://x.test"},
             "last_read_at": 1790035200, "rows_read": 2510, "notices": 2510,
             "first_notice_at": 1577923200, "last_notice_at": 1789948800},
            {"state": "va", "read": False,
             "unread_because": "drives a stealth [headless] browser", "source": None,
             "last_read_at": None, "rows_read": None, "notices": 0,
             "first_notice_at": None, "last_notice_at": None},
        ]
        code, out, err, _ = self.run_cli(
            "warn", "states", answer=lambda p, q: FakeResponse(body={"data": data}))
        self.assertEqual(code, 0, err)
        # The table folds a long cell, so the reason is looked for in pieces.
        for text in ("TX", "2026-09-22", "2,510", "VA", "stealth", "[headless]",
                     "1 of 2 read"):
            self.assertIn(text, out)

        code, out, err, _ = self.run_cli(
            "warn", "states", "--json", answer=lambda p, q: FakeResponse(body={"data": data}))
        self.assertEqual(json.loads(out), data)

    def test_a_state_waiting_for_its_first_read_is_never_a_zero(self):
        waiting = lambda p, q: FakeResponse(
            202, {"data": {"status": "waiting", "states": ["tx"]}}, {"Retry-After": "3600"})
        for args in (("count", "--state", "tx"), ("list", "--state", "tx"),
                     ("pull", "--state", "tx"), ("changes", "--since", "1", "--state", "tx")):
            with self.subTest(args=args):
                code, out, err, _ = self.run_cli("warn", *args, answer=waiting)
                self.assertEqual(code, 1)
                self.assertEqual(out, "")
                self.assertIn("Not read yet: TX", err)

    def test_an_answer_that_leaves_states_out_says_which_on_stderr(self):
        partial = lambda p, q: FakeResponse(body={"data": {"count": 2}, "unread": ["tx", "ny"]})
        code, out, err, _ = self.run_cli("warn", "count", answer=partial)
        self.assertEqual(code, 0, err)
        self.assertEqual(out.strip(), "2", "stdout stays a number a script can read")
        self.assertIn("not in this answer, not read yet: TX, NY", err)

        code, out, err, _ = self.run_cli("warn", "count", "--json", answer=partial)
        self.assertEqual(json.loads(out), {"count": 2, "unread": ["tx", "ny"]})

        # a stream says so before its first record
        page = lambda p, q: FakeResponse(body={"data": [self.notice(1)], "next_cursor": None,
                                                "total": 1, "unread": ["tx"]})
        code, out, err, _ = self.run_cli("warn", "pull", answer=page)
        self.assertEqual(code, 0, err)
        self.assertEqual(len(out.splitlines()), 1)
        self.assertIn("not in this answer, not read yet: TX", err)

    def test_a_complete_answer_or_an_older_server_adds_nothing(self):
        for body in ({"data": {"count": 5}, "unread": []}, {"data": {"count": 5}}):
            with self.subTest(body=body):
                code, out, err, _ = self.run_cli(
                    "warn", "count", "--json", answer=lambda p, q, b=body: FakeResponse(body=b))
                self.assertEqual(code, 0, err)
                self.assertNotIn("not read yet", err)
                self.assertEqual(json.loads(out)["count"], 5)

    def test_states_marks_one_waiting_for_its_first_read(self):
        data = [{"state": "tx", "read": True, "unread_because": None, "source": None,
                 "last_read_at": None, "rows_read": None, "notices": 0,
                 "first_notice_at": None, "last_notice_at": None}]
        code, out, err, _ = self.run_cli(
            "warn", "states", answer=lambda p, q: FakeResponse(body={"data": data}))
        self.assertEqual(code, 0, err)
        self.assertIn("waiting for its first", out)

    def test_a_bad_time_is_a_usage_error(self):
        code, _, err, session = self.run_cli("warn", "list", "--notice-since", "someday")
        self.assertEqual(code, 2)
        # Not the option's name: rich colours it on CI, splitting it in two.
        self.assertIn("'someday' is not a time", err)
        self.assertEqual(session.calls, [])


class FranchisesTestCase(Isolated):
    """pdatum franchises: franchisors' state filings, and which states are read (wolverine card #1048)."""

    def setUp(self):
        super().setUp()
        os.environ["PDATUM_API_KEY"] = KEY

    def filing(self, n, name="PP FRANCHISE LLC", brands=(), **fields):
        record = {
            "id": n, "state": "tx", "filing": "2025-0413", "filed_as": name, "name": name,
            "names": [{"name": name, "kind": "legal"}]
            + [{"name": b, "kind": "trade"} for b in brands],
            "kind": "exemption", "status": "exempt", "filed_at": 1753142400,
            "registered_at": None, "exempt_at": 1753142400, "terminated_at": None,
            "address": "3275 NEWPORT HIGHWAY, SEVIERVILLE, TN 37876", "city": "SEVIERVILLE",
            "region": "TN", "zip": "37876", "company": None, "matched": None, "evidence": None,
            "employer_slug": None, "observed_at": 1793289600, "changed_at": 1793289600 + n,
            "source": "https://direct.sos.state.tx.us/businessopportunity/BusOpSearch.asp",
        }
        record.update(fields)
        return record

    def test_list_sends_the_filters_and_shows_brands_and_what_is_ours(self):
        records = [
            self.filing(1, company="pepper-palace-inc", evidence="California's order"),
            self.filing(2, name="Snap Fitness Inc", brands=("Snap Fitness",),
                        company="lift-brands", matched="Snap Fitness Holdings Inc"),
        ]
        code, out, err, session = self.run_cli(
            "franchises", "list", "--state", "TX", "--status", "exempt", "-q", "fitness",
            "--filed-since", "1700000000", answer=pages_of(records, 20))
        self.assertEqual(code, 0, err)
        path, params = session.calls[0]
        self.assertEqual(path, "/franchises")
        self.assertEqual((params["state"], params["status"], params["q"], params["filed_since"]),
                         (["tx"], "exempt", "fitness", 1700000000))
        for text in ("2025-07-22", "PP FRANCHISE LLC", "pepper-palace-inc", "(reviewed)",
                     "Snap Fitness", "lift-brands", "pdatum franchises states"):
            self.assertIn(text, out)
        self.assertNotIn("lift-brands (reviewed)", out, "a link by name is not a review")

    def test_hostile_names_print_as_written(self):
        for name in HOSTILE:
            with self.subTest(name=name):
                code, out, err, _ = self.run_cli(
                    "franchises", "list",
                    answer=pages_of([self.filing(1, name=name, brands=(name,))], 20))
                self.assertEqual(code, 0, err)
                self.assertIn(name, out)

    def test_pull_streams_every_page(self):
        records = [self.filing(i) for i in range(3)]
        code, out, err, session = self.run_cli("franchises", "pull", "--company", "pepper-palace-inc",
                                               answer=pages_of(records, 2))
        self.assertEqual(code, 0, err)
        self.assertEqual([json.loads(x)["id"] for x in out.splitlines()], [0, 1, 2])
        self.assertEqual(session.calls[0][1]["company"], "pepper-palace-inc")
        self.assertIn("pulled 3 of 3 filings", err)

    def test_changes_says_where_to_start_next_time(self):
        records = [self.filing(i) for i in (1, 2)]
        code, out, err, session = self.run_cli("franchises", "changes", "--since", "1793000000",
                                               answer=pages_of(records, 20))
        self.assertEqual(code, 0, err)
        self.assertEqual(session.calls[0], ("/franchises/changes",
                                            {"since": 1793000000, "limit": 500}))
        self.assertEqual(len(out.splitlines()), 2)
        self.assertIn("pdatum franchises changes --since 1793289601", err)

    def test_count_prints_the_number(self):
        code, out, err, session = self.run_cli(
            "franchises", "count", "--status", "terminated",
            answer=lambda p, q: FakeResponse(body={"data": {"count": 707}}))
        self.assertEqual(code, 0, err)
        self.assertEqual(session.calls[0], ("/franchises/count", {"status": "terminated"}))
        self.assertEqual(out.strip(), "707")

    def test_states_shows_what_is_read_and_why_the_rest_is_not(self):
        data = [
            {"state": "tx", "read": True, "unread_because": None,
             "source": {"name": "Texas Secretary of State", "url": "https://x.test"},
             "last_read_at": 1793289600, "rows_read": 16348, "filings": 16320,
             "first_filed_at": 501206400, "last_filed_at": 1793116800},
            {"state": "in", "read": False,
             "unread_because": "the search puts up a [reCAPTCHA], which we do not solve",
             "source": None, "last_read_at": None, "rows_read": None, "filings": 0,
             "first_filed_at": None, "last_filed_at": None},
        ]
        code, out, err, _ = self.run_cli(
            "franchises", "states", answer=lambda p, q: FakeResponse(body={"data": data}))
        self.assertEqual(code, 0, err)
        # The table folds a long cell, so the reason is looked for in pieces.
        for text in ("TX", "2026-10-29", "16,320", "IN", "[reCAPTCHA]", "1 of 2 read"):
            self.assertIn(text, out)

        code, out, err, _ = self.run_cli(
            "franchises", "states", "--json",
            answer=lambda p, q: FakeResponse(body={"data": data}))
        self.assertEqual(json.loads(out), data)

    def test_a_state_waiting_for_its_first_read_is_never_a_zero(self):
        waiting = lambda p, q: FakeResponse(
            202, {"data": {"status": "waiting", "states": ["tx"]}}, {"Retry-After": "3600"})
        for args in (("count",), ("list",), ("pull",), ("changes", "--since", "1")):
            with self.subTest(args=args):
                code, out, err, _ = self.run_cli("franchises", *args, answer=waiting)
                self.assertEqual(code, 1)
                self.assertEqual(out, "")
                self.assertIn("Not read yet: TX", err)

    def test_an_answer_that_leaves_states_out_points_at_franchises_states(self):
        partial = lambda p, q: FakeResponse(body={"data": {"count": 2}, "unread": ["tx"]})
        code, out, err, _ = self.run_cli("franchises", "count", answer=partial)
        self.assertEqual(code, 0, err)
        self.assertEqual(out.strip(), "2")
        self.assertIn("not in this answer, not read yet: TX. Which and why: "
                      "pdatum franchises states", err)

    def test_a_bad_time_is_a_usage_error(self):
        code, _, err, session = self.run_cli("franchises", "list", "--filed-since", "someday")
        self.assertEqual(code, 2)
        self.assertIn("'someday' is not a time", err)
        self.assertEqual(session.calls, [])


class RaisesTestCase(Isolated):
    """pdatum raises: every Form D an operating company has filed with the SEC (wolverine card #917)."""

    def setUp(self):
        super().setUp()
        os.environ["PDATUM_API_KEY"] = KEY

    def raised(self, n, name="Harvey AI Corp", **fields):
        record = {
            "id": n, "accession": "0001974654-26-%06d" % n, "form": "D", "amends": None,
            "offering": "021-597236", "filed_at": 1789084800, "cik": 1974654, "name": name,
            "names": [{"name": name, "kind": "legal"}], "co_issuers": [],
            "entity_type": "Corporation", "jurisdiction": "DELAWARE", "incorporated": "2022",
            "address": "201 THIRD STREET", "city": "SAN FRANCISCO", "region": "CA",
            "country": None, "zip": "94103", "industry": "Other Technology",
            "revenue_range": "Decline to Disclose", "exemptions": ["06b"], "securities": ["equity"],
            "business_combination": False, "first_sale_at": 1787875200,
            "first_sale_yet_to_occur": False, "offered": None, "offered_indefinite": True,
            "sold": 550299446, "remaining": None, "min_investment": 0, "investors": 28,
            "non_accredited_investors": 0, "sales_commissions": 0, "finders_fees": 0,
            "paid_to_related_persons": 0, "company": None, "matched": None, "employer_slug": None,
            "source": "https://www.sec.gov/Archives/edgar/data/1974654/x-index.htm",
            "observed_at": 1793893646, "changed_at": 1793893646 + n,
        }
        record.update(fields)
        return record

    def test_list_sends_the_filters_and_shows_the_money_and_what_is_ours(self):
        records = [
            self.raised(1, company="harvey-ai-corporation", matched="Harvey AI Corporation"),
            self.raised(2, name="Nalu Ltd", city="GEORGE TOWN", region=None,
                        country="CAYMAN ISLANDS", sold=None, investors=None, form="D/A"),
        ]

        def answer(path, params):
            body = pages_of(records, 20)(path, params)._body
            return FakeResponse(body=dict(body, read_through=1793750400))

        code, out, err, session = self.run_cli(
            "raises", "list", "--industry", "Other Technology", "--region", "ca", "--cik", "1974654",
            "--min-sold", "1000000", "--filed-since", "1700000000", "-q", "harvey", answer=answer)
        self.assertEqual(code, 0, err)
        path, params = session.calls[0]
        self.assertEqual(path, "/raises")
        self.assertEqual(
            (params["industry"], params["region"], params["cik"], params["min_sold"],
             params["filed_since"], params["q"]),
            ("Other Technology", "CA", 1974654, 1000000, 1700000000, "harvey"))
        # The table folds a long cell, so a place is looked for in pieces.
        for text in ("2026-09-11", "Harvey AI Corp", "SAN FRANCISCO, CA", "$550,299,446",
                     "28 investors", "harvey-ai-corporation", "Nalu Ltd", "CAYMAN", "ISLANDS",
                     "amendment", "read through 2026-11-04"):
            self.assertIn(text, out)

    def test_hostile_names_print_as_written(self):
        for name in HOSTILE:
            with self.subTest(name=name):
                code, out, err, _ = self.run_cli(
                    "raises", "list", answer=pages_of([self.raised(1, name=name, city=name)], 20))
                self.assertEqual(code, 0, err)
                self.assertIn(name, out)

    def test_pull_streams_every_page(self):
        records = [self.raised(i) for i in range(3)]
        code, out, err, session = self.run_cli("raises", "pull", "--company", "harvey-ai-corporation",
                                               answer=pages_of(records, 2))
        self.assertEqual(code, 0, err)
        self.assertEqual([json.loads(x)["id"] for x in out.splitlines()], [0, 1, 2])
        self.assertEqual(session.calls[0][1]["company"], "harvey-ai-corporation")
        self.assertIn("pulled 3 of 3 raises", err)

    def test_changes_says_where_to_start_next_time(self):
        records = [self.raised(i) for i in (1, 2)]
        code, out, err, session = self.run_cli("raises", "changes", "--since", "1793000000",
                                               answer=pages_of(records, 20))
        self.assertEqual(code, 0, err)
        self.assertEqual(session.calls[0], ("/raises/changes", {"since": 1793000000, "limit": 500}))
        self.assertEqual(len(out.splitlines()), 2)
        self.assertIn("pdatum raises changes --since 1793893647", err)

    def test_count_prints_the_number_and_json_says_how_far_it_runs(self):
        answer = lambda p, q: FakeResponse(body={"data": {"count": 360172},
                                                 "read_through": 1793750400})
        code, out, err, session = self.run_cli("raises", "count", "--industry", "biotechnology",
                                               answer=answer)
        self.assertEqual(code, 0, err)
        self.assertEqual(session.calls[0], ("/raises/count", {"industry": "biotechnology"}))
        self.assertEqual(out.strip(), "360,172")
        code, out, err, _ = self.run_cli("raises", "count", "--json", answer=answer)
        self.assertEqual(json.loads(out), {"count": 360172, "read_through": 1793750400})

    def test_before_the_first_read_it_is_never_a_zero(self):
        waiting = lambda p, q: FakeResponse(202, {"data": {"status": "waiting"}},
                                            {"Retry-After": "3600"})
        for args in (("count",), ("list",), ("pull",), ("changes", "--since", "1")):
            with self.subTest(args=args):
                code, out, err, _ = self.run_cli("raises", *args, answer=waiting)
                self.assertEqual(code, 1)
                self.assertEqual(out, "")
                self.assertIn("Not here yet", err)

    def test_a_bad_number_or_time_is_a_usage_error(self):
        for args in (("--cik", "acme"), ("--min-sold", "-5"), ("--filed-since", "someday")):
            with self.subTest(args=args):
                code, _, err, session = self.run_cli("raises", "list", *args)
                self.assertEqual(code, 2, err)
                self.assertEqual(session.calls, [])


class PlansTestCase(Isolated):
    """pdatum plans: every employer benefit plan's yearly Form 5500 since 2019 (wolverine card #757)."""

    def setUp(self):
        super().setUp()
        os.environ["PDATUM_API_KEY"] = KEY

    def plan(self, n, name="ZEP INC.", **fields):
        record = {
            "id": n, "ack_id": "20251027143230NAL%013d" % n, "form": "5500", "form_year": 2024,
            "plan_year_begin": 1704067200, "plan_year_end": 1735603200, "ein": "260783366",
            "plan_number": "007", "plan_name": "ZEP INC. 401(K) PLAN", "name": name, "dba": None,
            "address": "600 GALLERIA PARKWAY SUITE 1500", "city": "ATLANTA", "region": "GA",
            "country": None, "zip": "30339", "naics": "551112", "entity": "single",
            "kind": "pension", "pension_codes": ["2E", "2J"], "welfare_codes": [],
            "participants_start": 1675, "active_start": 1106, "active": 1067, "participants": 1616,
            "collectively_bargained": True, "initial": False, "amended": False, "final": False,
            "received_at": 1761523200, "previous_sponsor": None, "company": None, "matched": None,
            "employer_slug": None,
            "source": "https://www.askebsa.dol.gov/FOIA%20Files/2024/Latest/F_5500_2024_Latest.zip",
            "observed_at": 1796400000, "changed_at": 1796400000 + n,
        }
        record.update(fields)
        return record

    def test_list_sends_the_filters_and_shows_the_counts_and_what_is_ours(self):
        records = [
            self.plan(1, company="zep", matched="Zep, Inc", amended=True),
            self.plan(2, name="NALU LTD", city="TORONTO", region=None, country="CA",
                      kind="welfare", plan_number="501", active=None, participants=None,
                      final=True),
        ]

        def answer(path, params):
            body = pages_of(records, 20)(path, params)._body
            return FakeResponse(body=dict(body, read_at=1796400000))

        code, out, err, session = self.run_cli(
            "plans", "list", "--company", "zep", "--ein", "26-0783366", "--region", "ga",
            "--naics", "55", "--year", "2024", "--kind", "Pension", "--min-active", "100",
            "-q", "zep", answer=answer)
        self.assertEqual(code, 0, err)
        path, params = session.calls[0]
        self.assertEqual(path, "/plans")
        self.assertEqual(
            (params["company"], params["ein"], params["region"], params["naics"], params["year"],
             params["kind"], params["min_active"], params["q"]),
            ("zep", "26-0783366", "GA", "55", 2024, "pension", 100, "zep"))
        # The table folds a long cell, so a place is looked for in pieces.
        for text in ("2024-01-01", "ZEP INC.", "ATLANTA, GA", "pension 007", "amended", "1,067",
                     "of 1,616", "zep", "NALU LTD", "TORONTO, CA", "welfare 501", "final",
                     "Read 2026-12-04"):
            self.assertIn(text, out)

    def test_hostile_names_print_as_written(self):
        for name in HOSTILE:
            with self.subTest(name=name):
                code, out, err, _ = self.run_cli(
                    "plans", "list", answer=pages_of([self.plan(1, name=name, city=name)], 20))
                self.assertEqual(code, 0, err)
                self.assertIn(name, out)

    def test_pull_streams_every_page(self):
        records = [self.plan(i) for i in range(3)]
        code, out, err, session = self.run_cli("plans", "pull", "--company", "zep",
                                               answer=pages_of(records, 2))
        self.assertEqual(code, 0, err)
        self.assertEqual([json.loads(x)["id"] for x in out.splitlines()], [0, 1, 2])
        self.assertEqual(session.calls[0][1]["company"], "zep")
        self.assertIn("pulled 3 of 3 plan years", err)

    def test_changes_says_where_to_start_next_time(self):
        records = [self.plan(i) for i in (1, 2)]
        code, out, err, session = self.run_cli("plans", "changes", "--since", "1796000000",
                                               answer=pages_of(records, 20))
        self.assertEqual(code, 0, err)
        self.assertEqual(session.calls[0], ("/plans/changes", {"since": 1796000000, "limit": 500}))
        self.assertEqual(len(out.splitlines()), 2)
        self.assertIn("pdatum plans changes --since 1796400001", err)

    def test_count_prints_the_number_and_json_says_when_it_was_read(self):
        answer = lambda p, q: FakeResponse(body={"data": {"count": 217367}, "read_at": 1796400000})
        code, out, err, session = self.run_cli("plans", "count", "--year", "2024", answer=answer)
        self.assertEqual(code, 0, err)
        self.assertEqual(session.calls[0], ("/plans/count", {"year": 2024}))
        self.assertEqual(out.strip(), "217,367")
        code, out, err, _ = self.run_cli("plans", "count", "--json", answer=answer)
        self.assertEqual(json.loads(out), {"count": 217367, "read_at": 1796400000})

    def test_years_shows_each_year_read(self):
        years = [{"form": "5500", "year": 2024, "published_at": 1796083200, "read_at": 1796400000,
                  "plan_years": 217367, "new": 512, "updated": 1840, "source": "x"}]
        answer = lambda p, q: FakeResponse(body={"data": years, "first_year": 2019,
                                                 "read_at": 1796400000})
        code, out, err, session = self.run_cli("plans", "years", answer=answer)
        self.assertEqual(code, 0, err)
        self.assertEqual(session.calls[0][0], "/plans/years")
        for text in ("2024", "2026-12-01", "2026-12-04", "217,367", "512", "1,840", "1 year read, from 2019"):
            self.assertIn(text, out)
        code, out, err, _ = self.run_cli("plans", "years", "--json", answer=answer)
        self.assertEqual(json.loads(out), years)

    def test_before_the_first_read_it_is_never_a_zero(self):
        waiting = lambda p, q: FakeResponse(202, {"data": {"status": "waiting"}},
                                            {"Retry-After": "3600"})
        for args in (("count",), ("list",), ("pull",), ("changes", "--since", "1"), ("years",)):
            with self.subTest(args=args):
                code, out, err, _ = self.run_cli("plans", *args, answer=waiting)
                self.assertEqual(code, 1)
                self.assertEqual(out, "")
                self.assertIn("Not here yet", err)

    def test_a_bad_number_is_a_usage_error(self):
        for args in (("--year", "last"), ("--year", "1999"), ("--min-active", "-5")):
            with self.subTest(args=args):
                code, _, err, session = self.run_cli("plans", "list", *args)
                self.assertEqual(code, 2, err)
                self.assertEqual(session.calls, [])


class OshaTestCase(Isolated):
    """pdatum osha: every OSHA workplace inspection opened since 2019 (wolverine card #918)."""

    def setUp(self):
        super().setUp()
        os.environ["PDATUM_API_KEY"] = KEY

    def inspection(self, n, name="ACME ROBOTICS, INC.", **fields):
        record = {
            "id": n, "activity_nr": 1750000 + n, "office": "0625400", "name": name,
            "address": "1 MAIN ST", "city": "AUSTIN", "region": "TX", "zip": "78701",
            "owner": "private", "naics": "333249", "sic": None, "kind": "safety",
            "type": "complaint", "scope": "partial", "no_inspection": None, "union": False,
            "employees": 120, "opened_at": 1709683200, "closing_conference_at": None,
            "closed_at": None, "company": None, "matched": None, "employer_slug": None,
            "source": "https://data.dol.gov/data-catalog/OSHA/inspection/OSHA_inspection.zip",
            "observed_at": 1796400000, "changed_at": 1796400000 + n,
        }
        record.update(fields)
        return record

    def test_list_sends_the_filters_and_shows_why_and_whether_it_is_open(self):
        records = [
            self.inspection(1, company="acme-robotics", matched="Acme Robotics Inc"),
            self.inspection(2, name="ZEPHYR, INC.", city="FRESNO", region="CA",
                            type="fatality_catastrophe", employees=None, closed_at=1727654400),
        ]

        def answer(path, params):
            body = pages_of(records, 20)(path, params)._body
            return FakeResponse(body=dict(body, read_at=1796400000))

        code, out, err, session = self.run_cli(
            "osha", "list", "--company", "acme-robotics", "--region", "tx", "--naics", "33",
            "--type", "Follow-Up", "--owner", "Private", "--opened-since", "1704067200",
            "--opened-before", "1735689600", "-q", "acme", answer=answer)
        self.assertEqual(code, 0, err)
        path, params = session.calls[0]
        self.assertEqual(path, "/osha")
        self.assertEqual(
            (params["company"], params["region"], params["naics"], params["type"],
             params["owner"], params["opened_since"], params["opened_before"], params["q"]),
            ("acme-robotics", "TX", "33", "follow_up", "private", 1704067200, 1735689600, "acme"))
        # The table folds a long cell, so a name is looked for in pieces.
        for text in ("2024-03-06", "ACME ROBOTICS", "AUSTIN, TX", "complaint", "open",
                     "120", "acme-robotics", "ZEPHYR, INC.", "FRESNO, CA", "fatality",
                     "catastrophe", "closed", "2024-09-30", "Read 2026-12-04"):
            self.assertIn(text, out)

    def test_hostile_names_print_as_written(self):
        for name in HOSTILE:
            with self.subTest(name=name):
                code, out, err, _ = self.run_cli(
                    "osha", "list",
                    answer=pages_of([self.inspection(1, name=name, city=name)], 20))
                self.assertEqual(code, 0, err)
                self.assertIn(name, out)

    def test_pull_streams_every_page(self):
        records = [self.inspection(i) for i in range(3)]
        code, out, err, session = self.run_cli("osha", "pull", "--type", "accident",
                                               answer=pages_of(records, 2))
        self.assertEqual(code, 0, err)
        self.assertEqual([json.loads(x)["id"] for x in out.splitlines()], [0, 1, 2])
        self.assertEqual(session.calls[0][1]["type"], "accident")
        self.assertIn("pulled 3 of 3 inspections", err)

    def test_changes_says_where_to_start_next_time(self):
        records = [self.inspection(i) for i in (1, 2)]
        code, out, err, session = self.run_cli("osha", "changes", "--since", "1796000000",
                                               answer=pages_of(records, 20))
        self.assertEqual(code, 0, err)
        self.assertEqual(session.calls[0], ("/osha/changes", {"since": 1796000000, "limit": 500}))
        self.assertEqual(len(out.splitlines()), 2)
        self.assertIn("pdatum osha changes --since 1796400001", err)

    def test_count_prints_the_number_and_json_says_when_it_was_read(self):
        answer = lambda p, q: FakeResponse(body={"data": {"count": 551109}, "read_at": 1796400000})
        code, out, err, session = self.run_cli("osha", "count", "--region", "ca", answer=answer)
        self.assertEqual(code, 0, err)
        self.assertEqual(session.calls[0], ("/osha/count", {"region": "CA"}))
        self.assertEqual(out.strip(), "551,109")
        code, out, err, _ = self.run_cli("osha", "count", "--json", answer=answer)
        self.assertEqual(json.loads(out), {"count": 551109, "read_at": 1796400000})

    def test_before_the_first_read_it_is_never_a_zero(self):
        waiting = lambda p, q: FakeResponse(202, {"data": {"status": "waiting"}},
                                            {"Retry-After": "3600"})
        for args in (("count",), ("list",), ("pull",), ("changes", "--since", "1")):
            with self.subTest(args=args):
                code, out, err, _ = self.run_cli("osha", *args, answer=waiting)
                self.assertEqual(code, 1)
                self.assertEqual(out, "")
                self.assertIn("Not here yet", err)

    def test_a_bad_time_is_a_usage_error(self):
        for args in (("--opened-since", "last week"), ("--opened-before", "soon")):
            with self.subTest(args=args):
                code, _, err, session = self.run_cli("osha", "list", *args)
                self.assertEqual(code, 2, err)
                self.assertEqual(session.calls, [])
