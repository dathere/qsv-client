"""qsv-clientd server edges: malformed requests, refusals per tier, and lifecycle corner cases.

Every refusal a browser can receive is checked for its status, its error code, and that no
local path leaks into it.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import shutil
import socket
import sys
import tempfile
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
from daemon_helpers import DaemonThread, Reply

from qsv_client import QsvVersionError
from qsv_client.daemon import DaemonConfig, server
from qsv_client.daemon._http import HttpError
from qsv_client.daemon.pairing import MAX_REQUESTS_PER_MINUTE
from qsv_client.daemon.registry import Dataset, SchematicSource
from qsv_client.daemon.results import Stored
from qsv_client.daemon.server import Daemon

StartDaemon = Callable[..., DaemonThread]


@pytest.fixture
def home(monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    # short path: macOS limits Unix socket paths to 104 bytes, too short for pytest's tmp_path
    path = Path(tempfile.mkdtemp(prefix="qcd"))
    monkeypatch.setenv("QSV_CLIENTD_HOME", str(path))
    monkeypatch.delenv("QSV_CLIENTD_SOCKET", raising=False)
    yield path
    shutil.rmtree(path, ignore_errors=True)


@pytest.fixture
def start_daemon(home: Path) -> Iterator[StartDaemon]:
    started: list[DaemonThread] = []

    def start(binary: str, **settings: object) -> DaemonThread:
        config = DaemonConfig(binary=binary, **settings)  # pyrefly: ignore[bad-argument-type]
        socket_path = home / f"s{len(started)}.sock" if started else None
        daemon = Daemon(config, home=home, tcp_port=0, socket_path=socket_path)
        thread = DaemonThread(daemon).start()
        started.append(thread)
        return thread

    yield start
    for thread in started:
        thread.stop()


@pytest.fixture
def data(tmp_path: Path) -> Path:
    path = tmp_path / "data.csv"
    path.write_text("name,n\nalpha,1\nbeta,2\n")
    return path


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _local(d: DaemonThread, method: str, path: str, body: Any = None) -> Reply:
    return d.http(method, path, body, origin=None, token=d.daemon.local_token)


def _register(d: DaemonThread, path: Path, **extra: object) -> str:
    reply = _local(d, "POST", "/v1/datasets", {"path": str(path), **extra})
    assert reply.status == 200, reply.body
    dataset_id: str = reply.json()["id"]
    return dataset_id


def _code(reply: Reply) -> str:
    code: str = reply.json()["daemon_error"]["code"]
    return code


def test_info_log_lines_never_hold_tokens_or_codes(
    start_daemon: StartDaemon,
    fake_qsv: Callable[[str], str],
    data: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO, logger="qsv_client.daemon")
    d = start_daemon(fake_qsv(""))
    dataset_id = _register(d, data)
    page = d.http("POST", "/v1/pair", {"digest": _sha(data)}).json()
    assert _local(d, "POST", f"/v1/pairings/{page['code']}/approve").status == 200
    token = d.http("GET", f"/v1/pair/{page['request_id']}").json()["token"]
    denied = d.http("POST", "/v1/pair", {"digest": "0" * 64}).json()
    assert _local(d, "POST", f"/v1/pairings/{denied['code']}/deny").status == 200
    assert _local(d, "POST", "/v1/tokens/revoke", {}).json() == {"revoked": 1}
    assert _local(d, "DELETE", f"/v1/datasets/{dataset_id}").status == 200
    text = caplog.text
    for line in (
        f"dataset registered: {dataset_id} ({data})",
        f"pairing requested: origin null, dataset {dataset_id}",
        f"pairing approved: origin null, dataset {dataset_id}",
        "pairing requested: origin null, dataset None",
        "pairing denied: origin null, dataset None",
        "tokens revoked: 1 (dataset all)",
        f"dataset forgotten: {dataset_id} (0 tokens revoked)",
    ):
        assert line in text
    assert token not in text and d.daemon.local_token not in text
    # approving means reading the code off the page; a log mustn't make that a lookup
    for secret in (page["code"], denied["code"], page["request_id"], denied["request_id"]):
        assert secret not in text


def _assert_refused(reply: Reply, status: int, code: str, *private: Path) -> None:
    """A refusal with this status and code, mentioning none of ``private``."""
    assert reply.status == status, reply.body
    assert _code(reply) == code, reply.body
    body = reply.body.decode()
    for path in private:
        for p in (str(path), str(path.resolve())):
            # JSON escapes the backslashes in a Windows path
            assert p not in body, reply.body
            assert json.dumps(p)[1:-1] not in body, reply.body


def _logging_qsv(fake_qsv: Callable[[str], str], log: Path, body: str = "") -> str:
    """A fake qsv that appends each run's argv (not the capabilities probe) to ``log``."""
    return fake_qsv(
        f"import json\nopen({str(log)!r}, 'a').write(json.dumps(sys.argv[1:]) + '\\n')\n" + body
    )


# Enough of qsv for the dataset actions: viz writes --output, count counts, frequency
# finds nothing (empty CSV output), everything else prints a small table.
GENERIC = """
import os
cmd = sys.argv[1]
if cmd == "viz":
    out = sys.argv[sys.argv.index("--output") + 1]
    open(out, "w").write("<html>" + "x" * 100 + "</html>")
elif cmd == "count":
    print(2)
elif cmd == "frequency":
    pass
else:
    sys.stdout.write("name,n\\nalpha,1\\n")
"""


# -- local tier: malformed requests ---------------------------------------------------------


def test_malformed_local_runs_are_refused_before_qsv_runs(
    fake_qsv: Callable[[str], str], start_daemon: StartDaemon, tmp_path: Path
) -> None:
    log = tmp_path / "runs.log"
    d = start_daemon(_logging_qsv(fake_qsv, log))
    bad: list[dict[str, Any]] = [
        {"command": 1},
        {"args": []},
        {"command": "count", "args": "data.csv"},
        {"command": "count", "args": [True]},
        {"command": "count", "args": [None]},
        {"command": "count", "cwd": "relative/dir"},
        {"command": "count", "cwd": 5},
        {"command": "count", "env": ["A=1"]},
        {"command": "count", "env": {"A": 1}},
        {"command": "count", "stdin_b64": "not base64!"},
        {"command": "count", "stdout_path": 5},
        {"command": "count", "timeout": 0},
        {"command": "count", "timeout": -1},
        {"command": "count", "timeout": True},
        {"command": "count", "timeout": "5"},
    ]
    for body in bad:
        reply = _local(d, "POST", "/v1/run", body)
        assert reply.status == 422, (body, reply.body)
        assert _code(reply) == "bad_request", body
    assert not log.exists(), "qsv ran for a malformed request"
    # numbers in args are stringified, and a valid timeout below the cap is accepted
    ok = _local(d, "POST", "/v1/run", {"command": "count", "args": [3, 1.5], "timeout": 30})
    assert ok.status == 200, ok.body
    assert json.loads(log.read_text().splitlines()[-1]) == ["count", "3", "1.5"]


def test_malformed_registrations_are_refused(
    fake_qsv: Callable[[str], str], start_daemon: StartDaemon, data: Path, tmp_path: Path
) -> None:
    d = start_daemon(fake_qsv(GENERIC))
    missing = tmp_path / "missing.csv"
    _assert_refused(_local(d, "POST", "/v1/datasets", {"path": str(missing)}), 422, "not_found")
    for viz_args in (["-o", "x.html"], ["--output=x.html"], ["-ox.html"]):
        reply = _local(d, "POST", "/v1/datasets", {"path": str(data), "viz_args": viz_args})
        _assert_refused(reply, 422, "not_allowed")
    reply = _local(d, "POST", "/v1/datasets", {"path": str(data), "viz_args": "--title x"})
    _assert_refused(reply, 422, "bad_request")
    reply = _local(d, "POST", "/v1/datasets", {"path": str(data), "schematic_path": "rel.html"})
    _assert_refused(reply, 422, "bad_request")
    assert _local(d, "GET", "/v1/datasets").json() == []


# -- local tier: routes -----------------------------------------------------------------------


def test_local_status_listing_and_unknown_routes(
    fake_qsv: Callable[[str], str], start_daemon: StartDaemon, data: Path, tmp_path: Path
) -> None:
    binary = fake_qsv(GENERIC)
    d = start_daemon(binary, max_jobs=3)
    ds_id = _register(d, data, title="People")

    status = _local(d, "GET", "/v1/status").json()
    assert status["service"] == "qsv-clientd" and status["api"] == 1
    assert status["pid"] == os.getpid()
    assert status["binary"] == d.daemon.binary
    assert status["qsv"]["version"] == "27.0.1"
    assert status["jobs"] == {"max": 3, "running": 0}
    assert status["datasets"] == 1 and status["pending_pairings"] == 0
    assert status["port"] == d.port
    if sys.platform != "win32":
        assert status["socket"] == str(d.daemon.socket_path)

    # the local user sees full records, paths included
    listing = _local(d, "GET", "/v1/datasets").json()
    assert [(ds["id"], ds["title"]) for ds in listing] == [(ds_id, "People")]
    assert listing[0]["path"] == str(data.resolve())
    assert _local(d, "GET", f"/v1/datasets/{ds_id}").json()["path"] == str(data.resolve())

    _assert_refused(_local(d, "GET", "/v1/datasets/nope"), 404, "not_found")
    _assert_refused(_local(d, "DELETE", "/v1/datasets/nope"), 404, "not_found")
    _assert_refused(_local(d, "GET", "/v1/nope"), 404, "not_found")
    _assert_refused(_local(d, "PUT", "/v1/status"), 404, "not_found")
    _assert_refused(_local(d, "GET", "/v2/hello"), 404, "not_found")
    _assert_refused(_local(d, "GET", "/"), 404, "not_found")
    # a page learns nothing about local routes, real or not: the tier check comes first
    _assert_refused(d.http("GET", "/v1/nope"), 401, "unauthorized")
    _assert_refused(d.http("GET", "/v1/status"), 401, "unauthorized")
    _assert_refused(d.http("DELETE", f"/v1/datasets/{ds_id}"), 401, "unauthorized", data)


def test_unexpected_errors_are_500_without_details(
    fake_qsv: Callable[[str], str],
    start_daemon: StartDaemon,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    d = start_daemon(fake_qsv(GENERIC))

    async def broken() -> dict[str, Any]:
        raise RuntimeError("boom at /secret/place")

    monkeypatch.setattr(d.daemon, "_status", broken)
    reply = _local(d, "GET", "/v1/status")
    assert reply.status == 500
    assert reply.json() == {
        "daemon_error": {"code": "internal", "message": "internal daemon error"}
    }
    assert "internal error" in caplog.text  # logged for the user, not sent to the client
    # the daemon keeps serving
    assert d.http("GET", "/v1/hello").status == 200


# -- pairing ---------------------------------------------------------------------------------


def test_pairing_deny_poll_and_local_requests(
    fake_qsv: Callable[[str], str], start_daemon: StartDaemon, data: Path
) -> None:
    d = start_daemon(fake_qsv(GENERIC))
    _register(d, data)

    # a local client may ask to pair too; it is recorded as "local", not as a web origin
    local = _local(d, "POST", "/v1/pair", {"digest": _sha(data)}).json()
    pending = _local(d, "GET", "/v1/pairings").json()
    assert [(p["code"], p["origin"]) for p in pending] == [(local["code"], "local")]
    assert 290 <= pending[0]["expires_in"] <= 300

    page = d.http("POST", "/v1/pair", {"digest": _sha(data)}).json()
    assert d.http("GET", f"/v1/pair/{page['request_id']}").json() == {"status": "pending"}
    denied = _local(d, "POST", f"/v1/pairings/{page['code']}/deny")
    assert denied.json() == {"denied": page["code"]}
    # approving it afterwards doesn't claim success the page never sees
    late = _local(d, "POST", f"/v1/pairings/{page['code']}/approve")
    _assert_refused(late, 409, "already_decided")
    assert "denied" in late.json()["daemon_error"]["message"]
    assert _local(d, "POST", f"/v1/pairings/{local['code']}/approve").status == 200
    again = _local(d, "POST", f"/v1/pairings/{local['code']}/approve")
    _assert_refused(again, 409, "already_decided")
    assert "approved" in again.json()["daemon_error"]["message"]
    # a denied page hears so once, gets no token, and the request is then gone
    assert d.http("GET", f"/v1/pair/{page['request_id']}").json() == {"status": "denied"}
    assert d.http("GET", f"/v1/pair/{page['request_id']}").json() == {"status": "unknown"}
    assert d.http("GET", "/v1/pair/made-up").json() == {"status": "unknown"}

    _assert_refused(_local(d, "POST", "/v1/pairings/ZZZ-ZZZ/approve"), 404, "not_found")
    _assert_refused(_local(d, "POST", "/v1/pairings/ZZZ-ZZZ/deny"), 404, "not_found")
    # a page can't decide pairings, not even its own
    _assert_refused(d.http("POST", f"/v1/pairings/{local['code']}/approve"), 401, "unauthorized")


def test_pairing_requests_are_rate_limited(
    fake_qsv: Callable[[str], str], start_daemon: StartDaemon, data: Path
) -> None:
    d = start_daemon(fake_qsv(GENERIC))
    _register(d, data)
    for _ in range(MAX_REQUESTS_PER_MINUTE):
        assert d.http("POST", "/v1/pair", {"digest": _sha(data)}).status == 200
    _assert_refused(d.http("POST", "/v1/pair", {"digest": _sha(data)}), 429, "rate_limited", data)


# -- browser tier: dataset actions -----------------------------------------------------------


def test_malformed_dataset_actions_are_refused_without_paths(
    fake_qsv: Callable[[str], str], start_daemon: StartDaemon, data: Path, tmp_path: Path
) -> None:
    log = tmp_path / "runs.log"
    d = start_daemon(_logging_qsv(fake_qsv, log, GENERIC))
    ds_id = _register(d, data, title="People")
    token = d.pair(_sha(data))
    log.unlink(missing_ok=True)

    def act(action: str, body: dict[str, Any]) -> Reply:
        return d.http("POST", f"/v1/datasets/{ds_id}/{action}", body, token=token)

    bad: list[tuple[str, dict[str, Any]]] = [
        ("rows", {"value": "alpha"}),
        ("rows", {"column": "", "value": "alpha"}),
        ("rows", {"column": 'na"me', "value": "alpha"}),
        ("rows", {"column": "name", "value": 5}),
        ("rows", {"limit": 0}),
        ("rows", {"limit": 501}),
        ("rows", {"offset": -1}),
        ("rows", {"offset": True}),
        ("query", {"command": 5}),
        ("query", {"command": "count", "args": "-s name"}),
        ("page", {"search": 5}),
        ("page", {"order": "name"}),
        ("page", {"order": {"column": 0, "desc": "yes"}}),
        ("page", {"order": {"column": "name"}}),
        ("page", {"start": -1}),
    ]
    for action, body in bad:
        reply = act(action, body)
        assert reply.status == 422, (action, body, reply.body)
        _assert_refused(reply, 422, "bad_request", data, tmp_path)
    assert not log.exists(), "qsv ran for a malformed request"

    # an unknown action is 404 only once the page is authorized for the dataset
    _assert_refused(act("delete", {}), 404, "not_found", data, tmp_path)
    no_token = d.http("POST", f"/v1/datasets/{ds_id}/delete", {})
    _assert_refused(no_token, 401, "unauthorized", data, tmp_path)


def test_query_with_empty_csv_output_has_no_table(
    fake_qsv: Callable[[str], str], start_daemon: StartDaemon, data: Path
) -> None:
    d = start_daemon(fake_qsv(GENERIC))
    ds_id = _register(d, data)
    token = d.pair(_sha(data))
    reply = d.http(
        "POST",
        f"/v1/datasets/{ds_id}/query",
        {"command": "frequency", "args": ["-s", "name"]},
        token=token,
    )
    assert reply.status == 200, reply.body
    assert reply.json() == {"stdout": "", "truncated": False, "bytes": 0}


def test_render_answers_each_tier_differently(
    fake_qsv: Callable[[str], str], start_daemon: StartDaemon, data: Path, tmp_path: Path
) -> None:
    d = start_daemon(fake_qsv(GENERIC), browser_max_render=50)
    schematic = tmp_path / "s.html"
    ds_id = _register(d, data, schematic_path=str(schematic))
    token = d.pair(_sha(data))

    # the local user is told where the schematic went, not sent the page
    local = _local(d, "POST", f"/v1/datasets/{ds_id}/render", {})
    assert local.status == 200, local.body
    html = "<html>" + "x" * 100 + "</html>"
    assert local.json() == {"schematic_path": str(schematic), "bytes": len(html)}
    assert schematic.read_text() == html

    # a page gets the HTML itself, so it is capped; the refusal names no path
    browser = d.http("POST", f"/v1/datasets/{ds_id}/render", {}, token=token)
    _assert_refused(browser, 413, "too_large", data, schematic, tmp_path)


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX file modes")
@pytest.mark.parametrize(
    ("data_mode", "expected"),
    [
        (0o600, 0o600),  # e.g. `qsv-clientd viz <signed URL>` keeps the download private
        (0o640, 0o640),
        (0o644, 0o644),
        # only ever narrower than 0644: not writable by others, still writable by its owner
        (0o664, 0o644),
        (0o666, 0o644),
        (0o444, 0o644),
    ],
)
def test_a_new_schematic_is_no_more_readable_than_its_data(
    fake_qsv: Callable[[str], str],
    start_daemon: StartDaemon,
    data: Path,
    tmp_path: Path,
    data_mode: int,
    expected: int,
) -> None:
    data.chmod(data_mode)
    d = start_daemon(fake_qsv(GENERIC))
    schematic = tmp_path / "s.html"
    ds_id = _register(d, data, schematic_path=str(schematic))
    assert _local(d, "POST", f"/v1/datasets/{ds_id}/render", {}).status == 200
    assert schematic.stat().st_mode & 0o777 == expected
    # an existing schematic keeps the mode its owner gave it
    schematic.chmod(0o640)
    assert _local(d, "POST", f"/v1/datasets/{ds_id}/render", {}).status == 200
    assert schematic.stat().st_mode & 0o777 == 0o640


def test_render_with_viz_args_only_or_nothing_to_render(
    fake_qsv: Callable[[str], str], start_daemon: StartDaemon, data: Path, tmp_path: Path
) -> None:
    d = start_daemon(fake_qsv(GENERIC))
    ds_id = _register(d, data, viz_args=["--title", "People"])
    token = d.pair(_sha(data))
    page = d.http("POST", f"/v1/datasets/{ds_id}/render", {}, token=token)
    assert page.status == 200, page.body
    assert page.body == ("<html>" + "x" * 100 + "</html>").encode()
    assert page.headers["content-type"].startswith("text/html")
    # no schematic file to replace: the render's temporary file doesn't stay behind
    assert not list(d.daemon.home.glob(".qsv-clientd-*"))
    assert sorted(p.name for p in tmp_path.iterdir() if p.suffix == ".html") == []

    other = tmp_path / "other.csv"
    other.write_text("x\n1\n")
    other_id = _register(d, other)
    other_token = d.pair(_sha(other))
    nothing = d.http("POST", f"/v1/datasets/{other_id}/render", {}, token=other_token)
    _assert_refused(nothing, 409, "cannot_render", other, tmp_path)


def test_browser_fetch_can_be_turned_off(
    fake_qsv: Callable[[str], str], start_daemon: StartDaemon, data: Path, tmp_path: Path
) -> None:
    log = tmp_path / "runs.log"
    d = start_daemon(_logging_qsv(fake_qsv, log, GENERIC), allow_fetch=False)
    ds_id = _register(d, data, source_url="https://example.com/data.csv")
    token = d.pair(_sha(data))
    log.unlink(missing_ok=True)
    reply = d.http("POST", f"/v1/datasets/{ds_id}/fetch", {}, token=token)
    _assert_refused(reply, 403, "disabled", data, tmp_path)
    assert not log.exists()


def test_browser_run_timeout_is_a_scrubbed_qsv_error(
    fake_qsv: Callable[[str], str], start_daemon: StartDaemon, data: Path, tmp_path: Path
) -> None:
    body = """
import time
if sys.argv[1] == "count":
    time.sleep(30)
"""
    d = start_daemon(fake_qsv(body), browser_timeout=0.5, kill_grace=0.5)
    ds_id = _register(d, data)
    token = d.pair(_sha(data))
    started = time.monotonic()
    reply = d.http(
        "POST", f"/v1/datasets/{ds_id}/query", {"command": "count", "args": []}, token=token
    )
    assert time.monotonic() - started < 20
    _assert_refused(reply, 502, "qsv_timeout", data, tmp_path)
    assert d.daemon.running == 0  # its job slot was given back


def test_failed_fingerprint_at_registration_is_a_qsv_error(
    fake_qsv: Callable[[str], str], start_daemon: StartDaemon, data: Path
) -> None:
    body = """
if sys.argv[1:] == ["--capabilities"]:
    print('{"binary": "qsv", "version": "27.0.1", "error_formats": ["text", "json"],'
          ' "commands": ["blake3"]}')
    sys.exit(0)
sys.stderr.write('{"error": {"kind": "io", "message": "cannot read input", "exit_code": 1,'
                 ' "command": "blake3"}}\\n')
sys.exit(1)
"""
    d = start_daemon(fake_qsv(body))
    reply = _local(d, "POST", "/v1/datasets", {"path": str(data)})
    _assert_refused(reply, 502, "qsv_io")
    assert reply.json()["daemon_error"]["message"] == "cannot read input"
    assert _local(d, "GET", "/v1/datasets").json() == []


# -- connections ------------------------------------------------------------------------------


def _local_run_request(d: DaemonThread, body: dict[str, Any]) -> bytes:
    payload = json.dumps(body).encode()
    return (
        f"POST /v1/run HTTP/1.1\r\nHost: 127.0.0.1:{d.port}\r\n"
        f"Authorization: Bearer {d.daemon.local_token}\r\n"
        f"Content-Length: {len(payload)}\r\n\r\n".encode()
        + payload
    )


def _read_all(s: socket.socket) -> bytes:
    chunks = []
    while chunk := s.recv(65536):
        chunks.append(chunk)
    return b"".join(chunks)


def test_bytes_after_the_body_are_not_a_disconnect(
    fake_qsv: Callable[[str], str], start_daemon: StartDaemon
) -> None:
    d = start_daemon(fake_qsv("import time\ntime.sleep(0.3)\nprint('done')\n"))
    with socket.create_connection(("127.0.0.1", d.port), timeout=30) as s:
        # trailing bytes (say, a pipelined request) arrive while qsv runs: only EOF cancels
        s.sendall(_local_run_request(d, {"command": "count"}) + b"GET /v1/hello HTTP/1.1\r\n")
        raw = _read_all(s)
    head, _, payload = raw.partition(b"\r\n\r\n")
    assert head.startswith(b"HTTP/1.1 200")
    result = json.loads(payload)["result"]
    assert result["exit_code"] == 0
    assert result["stdout_b64"] == "ZG9uZQo="  # "done\n"


def test_a_peer_that_stops_reading_is_dropped_after_the_flush_timeout(
    fake_qsv: Callable[[str], str], start_daemon: StartDaemon, monkeypatch: pytest.MonkeyPatch
) -> None:
    from qsv_client.daemon._http import write_response as original

    async def buffered(writer: Any, response: Any) -> None:
        # let drain() return with the body still buffered, so the flush stalls in cleanup
        writer.transport.set_write_buffer_limits(high=1 << 30)
        await original(writer, response)

    monkeypatch.setattr(server, "write_response", buffered)
    monkeypatch.setattr(server, "_FLUSH_TIMEOUT", 0.3)
    d = start_daemon(fake_qsv('sys.stdout.write("x" * (32 << 20))\n'))
    with socket.create_connection(("127.0.0.1", d.port), timeout=30) as s:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
        s.sendall(_local_run_request(d, {"command": "count"}))
        s.recv(1024)  # the response has started; now stop reading
        deadline = time.monotonic() + 20
        while d.daemon._writers or d.daemon._tcp_open:
            assert time.monotonic() < deadline, "the stalled connection was never dropped"
            time.sleep(0.05)
    assert d.http("GET", "/v1/hello").status == 200


def test_a_peer_that_stops_reading_mid_response_is_dropped_too(
    fake_qsv: Callable[[str], str], start_daemon: StartDaemon, monkeypatch: pytest.MonkeyPatch
) -> None:
    # default buffer limits: the stall is in write_response's drain(), before any cleanup
    monkeypatch.setattr(server, "_FLUSH_TIMEOUT", 0.3)
    d = start_daemon(fake_qsv('sys.stdout.write("x" * (32 << 20))\n'))
    with socket.create_connection(("127.0.0.1", d.port), timeout=30) as s:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
        s.sendall(_local_run_request(d, {"command": "count"}))
        s.recv(1024)  # the response has started; now stop reading
        deadline = time.monotonic() + 20
        while d.daemon._writers or d.daemon._tcp_open:
            assert time.monotonic() < deadline, "the stalled connection was never dropped"
            time.sleep(0.05)
    assert d.http("GET", "/v1/hello").status == 200


def test_shutdown_kills_an_in_flight_run(
    fake_qsv: Callable[[str], str], start_daemon: StartDaemon, tmp_path: Path
) -> None:
    pidfile = tmp_path / "pid"
    body = f"""
import time
open({str(pidfile)!r}, "w").write(str(os.getpid()))
time.sleep(60)
"""
    d = start_daemon(fake_qsv("import os\n" + body))
    with socket.create_connection(("127.0.0.1", d.port), timeout=30) as s:
        s.sendall(_local_run_request(d, {"command": "count"}))
        deadline = time.monotonic() + 20
        while not pidfile.exists() or not pidfile.read_text():
            assert time.monotonic() < deadline
            time.sleep(0.05)
        pid = int(pidfile.read_text())
        started = time.monotonic()
        d.stop()
        assert time.monotonic() - started < 15
        # the connection ends without a reply (EOF, or a reset): shutdown doesn't wait for it
        # one recv: any byte of a reply fails, and only a reset with nothing read is accepted
        try:
            first = s.recv(65536)
        except ConnectionResetError:
            first = b""
        assert first == b"", first
    deadline = time.monotonic() + 20
    while _alive(pid):
        assert time.monotonic() < deadline, "qsv kept running after the daemon stopped"
        time.sleep(0.05)


def _alive(pid: int) -> bool:
    if sys.platform == "win32":
        import subprocess

        out = subprocess.run(
            ["tasklist", "/FI", f"PID eq {pid}", "/NH"], capture_output=True, text=True
        ).stdout
        return str(pid) in out
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


# -- lifecycle (on the test's own event loop) -----------------------------------------------


async def _unix_get(path: Path, route: str) -> tuple[int, Any]:
    if sys.platform == "win32":
        raise AssertionError("Unix socket")
    else:
        reader, writer = await asyncio.open_unix_connection(str(path))
        writer.write(f"GET {route} HTTP/1.1\r\nHost: x\r\n\r\n".encode())
        raw = await reader.read()
        writer.close()
        await writer.wait_closed()
        head, _, body = raw.partition(b"\r\n\r\n")
        return int(head.split()[1]), json.loads(body)


async def test_unix_only_daemon_replaces_a_stale_socket(
    fake_qsv: Callable[[str], str], home: Path
) -> None:
    if sys.platform == "win32":
        pytest.skip("Unix socket")
    else:
        sock_path = home / "q.sock"
        # a socket file left by a daemon that died: nothing listens on it any more
        stale = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        stale.bind(str(sock_path))
        stale.close()
        assert sock_path.exists()
        # config port 0 and no override: no loopback listener at all
        daemon = Daemon(
            DaemonConfig(binary=fake_qsv(GENERIC), port=0), home=home, socket_path=sock_path
        )
        await daemon.start()
        try:
            assert daemon.port is None
            status, body = await _unix_get(sock_path, "/v1/status")
            assert status == 200
            assert body["port"] is None and body["socket"] == str(sock_path)
        finally:
            await daemon.close()
        assert not sock_path.exists()


async def test_bind_errors_other_than_a_long_path_propagate(
    fake_qsv: Callable[[str], str], home: Path
) -> None:
    if sys.platform == "win32":
        pytest.skip("Unix socket")
    else:
        if os.geteuid() == 0:
            pytest.skip("root ignores directory permissions")
        locked = home / "locked"
        locked.mkdir()
        locked.chmod(0o500)
        try:
            daemon = Daemon(
                DaemonConfig(binary=fake_qsv(GENERIC)), home=home, socket_path=locked / "q.sock"
            )
            with pytest.raises(PermissionError):
                await daemon.start()
            await daemon.close()
            assert list(locked.iterdir()) == []
        finally:
            locked.chmod(0o700)


async def test_closing_an_unstarted_daemon_leaves_results_alone(
    fake_qsv: Callable[[str], str], home: Path
) -> None:
    # e.g. a second instance that never bound: the running daemon's results are not its own
    kept = home / "results" / "local" / "result.csv"
    kept.parent.mkdir(parents=True)
    kept.write_text("a\n1\n")
    await Daemon(DaemonConfig(binary=fake_qsv(GENERIC)), home=home).close()
    assert kept.exists()


async def test_a_result_being_read_is_removed_once_the_read_ends(
    fake_qsv: Callable[[str], str], home: Path
) -> None:
    store = Daemon(DaemonConfig(binary=fake_qsv(GENERIC)), home=home).results

    def stored(key: str) -> Stored:
        directory = home / "results" / key
        directory.mkdir(parents=True, exist_ok=True)
        (directory / "result.csv").write_text("a\n1\n")
        s = Stored("id", key, "ds", "d.csv", None, directory, ["a"], 1)
        store._results[key] = s
        return s

    old = stored("k")
    lock = store._locks.setdefault("k", asyncio.Lock())
    async with lock:  # a page() reading it
        store.discard("k")
        store.sweep(set())  # nor does a revoked token's sweep remove it underneath
        await asyncio.sleep(0)
        assert old.result.exists()
    await asyncio.gather(*store._removals)
    assert not old.directory.exists() and not store._removals

    # a create() that got the lock first keeps the directory for its new result
    stored("k")
    async with lock:
        store.discard("k")
        new = stored("k")
    await asyncio.gather(*store._removals)
    assert new.result.exists()
    store.discard("k")  # no reader: removed now
    assert not new.directory.exists()


def test_scrub_leaves_network_urls_whole(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(tempfile, "tempdir", "/tmp")
    text = "read /tmp/x and FILE:///tmp/y, not https://h/tmp/d.csv?t=1 or (http://h/tmp)"
    assert server._scrub(text, None) == (
        "read <tmp>/x and FILE://<tmp>/y, not https://h/tmp/d.csv?t=1 or (http://h/tmp)"
    )


async def test_serve_forever_cleans_up_on_sigterm(
    fake_qsv: Callable[[str], str], home: Path
) -> None:
    if sys.platform == "win32":
        pytest.skip("POSIX signals")
    import signal

    daemon = Daemon(DaemonConfig(binary=fake_qsv(GENERIC)), home=home, tcp_port=0)
    task = asyncio.create_task(daemon.serve_forever())
    deadline = time.monotonic() + 30
    # serve_forever installs its handlers before start(), so they're in place by now
    while not daemon._started:
        assert time.monotonic() < deadline and not task.done()
        await asyncio.sleep(0.02)
    sock_path = daemon.socket_path
    token_file = home / "run" / "local-token"
    assert sock_path.exists() and token_file.exists()
    os.kill(os.getpid(), signal.SIGTERM)
    await asyncio.wait_for(task, 30)
    assert not sock_path.exists()
    assert not token_file.exists() and not (home / "run" / "daemon.json").exists()


async def test_a_sigterm_during_start_still_cleans_up(
    fake_qsv: Callable[[str], str], home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    if sys.platform == "win32":
        pytest.skip("POSIX signals")
    import signal

    daemon = Daemon(DaemonConfig(binary=fake_qsv(GENERIC)), home=home, tcp_port=0)
    real_start = daemon.start

    async def start_then_sigterm() -> None:
        await real_start()
        # the moment daemon.json exists, as a service manager could see it
        os.kill(os.getpid(), signal.SIGTERM)

    monkeypatch.setattr(daemon, "start", start_then_sigterm)
    await asyncio.wait_for(daemon.serve_forever(), 30)
    assert not daemon.socket_path.exists()
    assert not (home / "run" / "local-token").exists()
    assert not (home / "run" / "daemon.json").exists()


def test_remove_runtime_files(home: Path) -> None:
    run = home / "run"
    run.mkdir()
    (run / "local-token").write_text("t")
    server.remove_runtime_files()
    assert not run.exists()
    server.remove_runtime_files()  # nothing left to remove: still fine


# -- registering a URL: download first ------------------------------------------------------


@pytest.fixture
def web_csv() -> Iterator[Callable[[str, bytes], str]]:
    """A loopback server; ``serve(path, body)`` answers ``path`` and returns its URL."""
    import http.server
    import threading

    routes: dict[str, tuple[str, bytes]] = {}

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            ctype, body = routes.get(self.path, ("text/plain", b""))
            self.send_response(200 if self.path in routes else 404)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: Any) -> None:
            pass

    httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()

    def serve(path: str, body: bytes, ctype: str = "text/csv") -> str:
        routes[path] = (ctype, body)
        return f"http://127.0.0.1:{httpd.server_address[1]}{path}"

    yield serve
    httpd.shutdown()
    httpd.server_close()


def test_registering_a_url_downloads_it_beside_the_schematic(
    fake_qsv: Callable[[str], str],
    start_daemon: StartDaemon,
    tmp_path: Path,
    web_csv: Callable[..., str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    real_publish = server._publish_new

    def publish(staged: Path, path: Path) -> None:
        # off the event loop: without hard links, publishing copies up to fetch_max_bytes
        with pytest.raises(RuntimeError):
            asyncio.get_running_loop()
        real_publish(staged, path)

    monkeypatch.setattr(server, "_publish_new", publish)
    url = web_csv("/inventory.csv", b"name,n\nalpha,1\n")
    d = start_daemon(fake_qsv(GENERIC))
    target = tmp_path / "inventory.csv"
    html = tmp_path / "inventory.html"
    body = {"path": str(target), "source_url": url, "schematic_path": str(html)}
    reply = _local(d, "POST", "/v1/datasets", {**body, "download": True, "render": True})
    assert reply.status == 200, reply.body
    ds = reply.json()
    assert target.read_bytes() == b"name,n\nalpha,1\n"
    assert (ds["path"], ds["source_url"], ds["ckan_api"]) == (str(target.resolve()), url, None)
    assert html.read_text().startswith("<html>")
    if sys.platform != "win32":
        assert target.stat().st_mode & 0o777 == 0o600  # the data may be private
    assert [p.name for p in tmp_path.iterdir() if p.name.startswith(".")] == []


GET_GENERIC = """
import json
if sys.argv[1:] == ["--capabilities"]:
    print(json.dumps({"binary": "qsv", "version": "27.0.1", "error_formats": ["text", "json"],
                      "commands": ["get", "count", "viz", "slice"]}))
    sys.exit(0)
with open(LOG, "a") as fh:
    fh.write(json.dumps(sys.argv[1:]) + "\\n")
if sys.argv[1:3] == ["get", "cache-fetch"]:
    open(sys.argv[sys.argv.index("--output") + 1], "w").write("name\\nfetched\\n")
elif sys.argv[1] == "viz":
    open(sys.argv[sys.argv.index("--output") + 1], "w").write("<html></html>")
else:
    print(1)
"""


def test_a_downloaded_dataset_keeps_its_qsv_cache_entry(
    fake_qsv: Callable[[str], str], start_daemon: StartDaemon, tmp_path: Path
) -> None:
    log = tmp_path / "argv.log"
    d = start_daemon(fake_qsv(f"LOG = {str(log)!r}\n" + GET_GENERIC))
    target = tmp_path / "d.csv"
    body = {
        "path": str(target),
        "source_url": "ckan://abc",
        "ckan_api": "https://data.example.gov/",
        "download": True,
    }
    reply = _local(d, "POST", "/v1/datasets", body)
    assert reply.status == 200, reply.body
    ds = reply.json()
    assert ds["ckan_api"] == "https://data.example.gov/api/3/action"
    first = json.loads(log.read_text().splitlines()[0])
    # the entry later fetches revalidate is the one this download made
    name = f"qsv-clientd-{ds['id']}.csv"
    assert first == ["get", "ckan://abc", "--name", name, "--ckan-api", ds["ckan_api"]]
    assert target.read_text() == "name\nfetched\n"


def test_registering_a_url_refusals(
    fake_qsv: Callable[[str], str],
    start_daemon: StartDaemon,
    data: Path,
    tmp_path: Path,
    web_csv: Callable[..., str],
) -> None:
    d = start_daemon(fake_qsv(GENERIC))
    page = web_csv("/landing", b"<!doctype html><title>x</title>", "text/csv")
    new = tmp_path / "new.csv"

    def register(**body: object) -> Reply:
        return _local(d, "POST", "/v1/datasets", {"download": True, **body})

    _assert_refused(register(path=str(new)), 422, "bad_request")
    reply = register(path=str(data), source_url=page)
    _assert_refused(reply, 409, "exists")
    assert data.read_text() == "name,n\nalpha,1\nbeta,2\n"
    reply = register(path=str(tmp_path / "nowhere" / "d.csv"), source_url=page)
    _assert_refused(reply, 422, "not_found")
    reply = register(path=str(new), source_url=page)
    _assert_refused(reply, 422, "not_data")
    message = reply.json()["daemon_error"]["message"]
    assert message == (
        "the URL serves a web page, not data; use the data file's download URL instead"
    )
    reply = register(path=str(new), source_url=page, ckan_api="ftp://x")
    _assert_refused(reply, 422, "bad_request")
    assert not new.exists()
    assert [p.name for p in tmp_path.iterdir() if p.name.startswith(".")] == []
    assert _local(d, "GET", "/v1/datasets").json() == []


def test_a_file_that_appears_during_the_download_is_kept(
    fake_qsv: Callable[[str], str],
    start_daemon: StartDaemon,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    target = tmp_path / "d.csv"

    async def download(daemon: Daemon, source: str, staging: Path, **kw: Any) -> tuple[Path, str]:
        staged = staging / ".qsv-clientd-staged.csv"
        staged.write_text("name\ndownloaded\n")
        target.write_text("name\nmine\n")  # the user saved their own file meanwhile
        return staged, "url"

    monkeypatch.setattr("qsv_client.daemon.fetch.download", download)
    d = start_daemon(fake_qsv(GENERIC))
    body = {"path": str(target), "source_url": "https://e.x/d.csv", "download": True}
    _assert_refused(_local(d, "POST", "/v1/datasets", body), 409, "exists")
    assert target.read_text() == "name\nmine\n"
    assert not (tmp_path / ".qsv-clientd-staged.csv").exists()


@pytest.mark.parametrize("exists", [False, True])
def test_publishing_without_hard_links_still_never_replaces(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, exists: bool
) -> None:
    staged, target = tmp_path / ".staged.csv", tmp_path / "d.csv"
    staged.write_text("name\ndownloaded\n")
    if exists:
        target.write_text("name\nmine\n")

    def no_links(src: Path, dst: Path) -> None:
        raise PermissionError(1, "Operation not permitted")  # FAT, some network shares

    monkeypatch.setattr(os, "link", no_links)
    if exists:
        with pytest.raises(HttpError) as err:
            server._publish_new(staged, target)
        assert err.value.status == 409
        assert target.read_text() == "name\nmine\n"
    else:
        server._publish_new(staged, target)
        assert target.read_text() == "name\ndownloaded\n"
        if sys.platform != "win32":
            assert target.stat().st_mode & 0o777 == 0o600  # the data may be private


def test_publishing_without_hard_links_never_replaces_a_racing_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    staged, target = tmp_path / ".staged.csv", tmp_path / "d.csv"
    staged.write_text("name\ndownloaded\n")

    def no_links(src: Path, dst: Path) -> None:
        raise PermissionError(1, "Operation not permitted")

    # another process creates the file just before the publishing step: after any check for it
    real_exists, real_open = Path.exists, os.open

    def exists(self: Path, **kw: Any) -> bool:
        found = real_exists(self, **kw)
        if self == target:
            target.write_text("name\nmine\n")
        return found

    def open_(path: Any, flags: int, mode: int = 0o777) -> int:
        if Path(path) == target and not real_exists(target):
            target.write_text("name\nmine\n")
        return real_open(path, flags, mode)

    monkeypatch.setattr(os, "link", no_links)
    monkeypatch.setattr(Path, "exists", exists)
    monkeypatch.setattr(os, "open", open_)
    with pytest.raises(HttpError) as err:
        server._publish_new(staged, target)
    assert err.value.status == 409
    assert target.read_text() == "name\nmine\n"


def test_a_failed_copy_leaves_no_partial_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    staged, target = tmp_path / ".staged.csv", tmp_path / "d.csv"
    staged.write_text("name\ndownloaded\n")

    def no_links(src: Path, dst: Path) -> None:
        raise PermissionError(1, "Operation not permitted")

    def disk_full(src: Any, dst: Any) -> None:
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(os, "link", no_links)
    monkeypatch.setattr(shutil, "copyfileobj", disk_full)
    with pytest.raises(OSError):
        server._publish_new(staged, target)
    assert not target.exists()


@pytest.mark.skipif(sys.platform == "win32", reason="Windows can't replace an open file")
def test_a_failed_copy_keeps_a_file_that_replaced_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    staged, target = tmp_path / ".staged.csv", tmp_path / "d.csv"
    staged.write_text("name\ndownloaded\n")
    theirs = tmp_path / "theirs.csv"
    theirs.write_text("name\nmine\n")

    def no_links(src: Path, dst: Path) -> None:
        raise PermissionError(1, "Operation not permitted")

    def replaced_then_disk_full(src: Any, dst: Any) -> None:
        os.replace(theirs, target)  # another process swaps in its own file mid-copy
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(os, "link", no_links)
    monkeypatch.setattr(shutil, "copyfileobj", replaced_then_disk_full)
    with pytest.raises(OSError):
        server._publish_new(staged, target)
    assert target.read_text() == "name\nmine\n"


# -- a re-render keeps the source qsv recorded ----------------------------------------------

# viz writes a schematic whose provenance block has no source, as qsv does for a plain file
PROVENANCE_QSV = """
cmd = sys.argv[1]
if cmd == "viz":
    out = sys.argv[sys.argv.index("--output") + 1]
    block = '{"schematic_uuid":"u-new","viz_args":[]}'
    open(out, "w").write(
        '<html><script type="application/json" id="qsv-schematic-source">'
        + block + '</script></html>'
    )
else:
    sys.stdout.write("name,n\\nalpha,1\\n")
"""


def _page_with_source(path: Path, source: dict[str, str] | None) -> None:
    block: dict[str, Any] = {"schematic_uuid": "u-old", "viz_args": []}
    if source is not None:
        block["source"] = source
    path.write_text(
        '<html><script type="application/json" id="qsv-schematic-source">'
        + json.dumps(block)
        + "</script></html>"
    )


@pytest.mark.parametrize(
    ("registered", "kept"),
    [
        ({}, True),  # the source comes from the page itself
        ({"source_url": "https://other.example/d.csv"}, False),  # re-registered elsewhere
    ],
)
def test_a_re_render_keeps_the_source_qsv_recorded(
    fake_qsv: Callable[[str], str],
    start_daemon: StartDaemon,
    data: Path,
    tmp_path: Path,
    registered: dict[str, str],
    kept: bool,
) -> None:
    schematic = tmp_path / "s.html"
    source = {"url": "ckan://abc", "ckan_api": "https://ckan.example/api/3/action"}
    _page_with_source(schematic, source)
    d = start_daemon(fake_qsv(PROVENANCE_QSV))
    ds_id = _register(d, data, schematic_path=str(schematic), force=True, **registered)
    assert _local(d, "POST", f"/v1/datasets/{ds_id}/render", {}).status == 200
    page = SchematicSource.from_html(schematic.read_text())
    assert page is not None and page.schematic_uuid == "u-new"
    if kept:
        assert (page.source_url, page.ckan_api) == (source["url"], source["ckan_api"])
    else:
        assert page.source_url is None  # the daemon never vouches for a URL itself


def test_carried_source_rules() -> None:
    ds = Dataset(id="d", path="p", algo="blake3", digest="0", size=1, source_url="https://h/d")
    page = SchematicSource(None, None, (), None, None)
    old = SchematicSource(None, None, (), None, None, source_url="https://h/d")
    assert server._carried_source(old, page, ds) == {"url": "https://h/d"}
    assert server._carried_source(None, page, ds) is None
    assert server._carried_source(old, None, ds) is None
    assert server._carried_source(page, page, ds) is None  # nothing to carry
    assert server._carried_source(old, old, ds) is None  # qsv recorded one itself
    other_site = SchematicSource(
        None, None, (), None, None, source_url="https://h/d", ckan_api="https://x/api/3/action"
    )
    assert server._carried_source(other_site, page, ds) is None
    assert server._page_source(None) is None
    assert server._page_source("/nonexistent/s.html") is None


@pytest.mark.parametrize("how", [{"render": True}, {"force": True}])
def test_a_page_from_other_data_lends_no_source(
    fake_qsv: Callable[[str], str],
    start_daemon: StartDaemon,
    data: Path,
    tmp_path: Path,
    how: dict[str, bool],
) -> None:
    # `qsv-clientd viz other.csv -o existing.html`, where existing.html charts another dataset
    schematic = tmp_path / "existing.html"
    block = {
        "schematic_uuid": "u-old",
        "viz_args": [],
        "fingerprint": {"algo": "sha256", "digest": "0" * 64, "bytes": 1},
        "source": {"url": "https://other.example/theirs.csv"},
        "pid": "https://doi.example/theirs",
    }
    schematic.write_text(
        '<html><script type="application/json" id="qsv-schematic-source">'
        + json.dumps(block)
        + "</script></html>"
    )
    d = start_daemon(fake_qsv(PROVENANCE_QSV))
    ds_id = _register(d, data, schematic_path=str(schematic), **how)
    listed = {ds["id"]: ds for ds in _local(d, "GET", "/v1/datasets", None).json()}
    assert (listed[ds_id]["source_url"], listed[ds_id]["pid"]) == (None, None)
    # a pid given at registration is still kept
    mine = _register(d, data, schematic_path=str(schematic), pid="https://doi.example/mine", **how)
    listed = {ds["id"]: ds for ds in _local(d, "GET", "/v1/datasets", None).json()}
    assert mine == ds_id and listed[mine]["pid"] == "https://doi.example/mine"
    assert _local(d, "POST", f"/v1/datasets/{ds_id}/render", {}).status == 200
    page = SchematicSource.from_html(schematic.read_text())
    assert page is not None and page.source_url is None


def test_a_page_from_this_data_lends_its_source(
    fake_qsv: Callable[[str], str], start_daemon: StartDaemon, data: Path, tmp_path: Path
) -> None:
    schematic = tmp_path / "s.html"
    block = {
        "schematic_uuid": "u-old",
        "viz_args": [],
        "fingerprint": {"algo": "sha256", "digest": _sha(data), "bytes": data.stat().st_size},
        "source": {"url": "https://h.example/d.csv"},
    }
    schematic.write_text(
        '<html><script type="application/json" id="qsv-schematic-source">'
        + json.dumps(block)
        + "</script></html>"
    )
    d = start_daemon(fake_qsv(PROVENANCE_QSV))
    ds_id = _register(d, data, schematic_path=str(schematic))
    listed = {ds["id"]: ds for ds in _local(d, "GET", "/v1/datasets", None).json()}
    assert listed[ds_id]["source_url"] == "https://h.example/d.csv"


def test_a_qsv_older_than_the_minimum_stops_the_daemon_before_it_binds(
    fake_qsv: Callable[[str], str], home: Path
) -> None:
    caps = json.dumps({"binary": "qsv", "version": "26.0.0", "error_formats": ["text", "json"]})
    body = f'if sys.argv[1:] == ["--capabilities"]:\n    print({caps!r})\n    sys.exit(0)\n'
    daemon = Daemon(DaemonConfig(binary=fake_qsv(body)), home=home, tcp_port=0)
    with pytest.raises(QsvVersionError, match=r"qsv 26\.0\.0; at least 27\.0\.1"):
        asyncio.run(daemon.start())
    assert not daemon.socket_path.exists()
