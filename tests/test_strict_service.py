"""End-to-end protocol/auth suite for the strict execution SERVICE.

Drives the REAL ``RemoteStrictExecutionProvider`` client against an in-process
``StrictService`` — the acceptance test is that the client's own handshake,
attestation, receipt verification, and lifecycle calls all pass against the
server, not that the server returns a shape a test hand-wrote.

Two planes:

  * PROTOCOL + AUTH (always runs): the runtime is a fake that mimics
    ``DockerGVisorRuntime`` (probe/execute/cancel/cleanup), so no Docker is
    needed — the same way ``test_strict_providers`` mocks the transport. The
    server is a genuine ``http.server`` bound to loopback on an ephemeral port,
    so the auth 401s, JSON framing and routing are exercised for real over the
    wire via the client's ``urllib`` transport.
  * REAL runsc (Cave-only, SKIPS without it): starts the service with a real
    ``DockerGVisorRuntime`` and drives the client through a live gVisor run,
    proving the runtime is genuinely runsc OUT OF BAND via ``docker inspect``,
    that cancel kills a live container, and that a fork bomb is contained.
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
import uuid
from http import HTTPStatus
from pathlib import Path
from urllib.parse import urlsplit

from _helpers import run_state_dir

from codecalc import execution_service, providers, run_supervisor, strict_service
from codecalc.strict_runtime import (
    ENFORCEMENT_CONTROLS,
    ISOLATION_PROFILE,
    OWNER_LABEL,
    OWNER_VALUE,
    RUN_ID_LABEL,
    DockerGVisorRuntime,
    GVisorConfig,
    StrictRuntimeUnavailable,
    published_strict_image,
)
from codecalc.strict_service import (
    MAX_CONCURRENT_RUNS,
    MAX_CONTENT_LENGTH,
    MAX_CPU_COUNT,
    MAX_TIMEOUT_SECONDS,
    MAX_TRACKED_RUNS,
    STRICT_SERVICE_PROVIDER_ID,
    StrictHTTPServer,
    StrictService,
)

FAILS: list[str] = []
TOKEN = "test-strict-token-9f3a"  # noqa: S105 -- a test credential, not a real one


def check(name: str, condition: bool, detail: str = "") -> None:
    print(f"{'PASS' if condition else 'FAIL':4} {name} {detail}")
    if not condition:
        FAILS.append(name)


# ── a fake runtime that mimics DockerGVisorRuntime, no Docker required ────────
class FakeRuntime:
    """Records lifecycle calls and returns container-shaped results."""

    def __init__(self, *, enforcement_ok: bool = True, probe_raises: str | None = None,
                 execute_result: dict | None = None,
                 execute_raises: BaseException | None = None) -> None:
        self.enforcement_ok = enforcement_ok
        self.probe_raises = probe_raises
        self.execute_result = execute_result
        self.execute_raises = execute_raises
        self.calls: list[tuple[str, str]] = []
        self.last_timeout: int | None = None
        self.last_kwargs: dict | None = None

    def probe(self) -> dict:
        if self.probe_raises is not None:
            from codecalc.strict_runtime import StrictRuntimeUnavailable
            raise StrictRuntimeUnavailable(self.probe_raises)
        enforcement = dict.fromkeys(ENFORCEMENT_CONTROLS, True)
        if not self.enforcement_ok:
            enforcement["network"] = False
        return {
            "isolation_profile": ISOLATION_PROFILE,
            "runtime": "runsc",
            "architecture": "aarch64",
            "docker_version": "29.7.2",
            "image": "codecalc-exec@sha256:" + "a" * 64,
            "enforcement": enforcement,
        }

    def execute(self, run_id, *, language, source, timeout, **kwargs) -> dict:
        self.calls.append(("execute", run_id))
        self.last_timeout = timeout
        self.last_kwargs = kwargs
        if self.execute_raises is not None:
            raise self.execute_raises
        if self.execute_result is not None:
            return dict(self.execute_result)
        return {
            "ok": True, "verdict": "OK", "stdout": source.strip() + "\n",
            "stderr": "", "exit_code": 0, "unenforced": [], "language": language,
            "strict_receipt": {
                "verified": True, "isolation_profile": ISOLATION_PROFILE,
                "runtime": "runsc", "controls": list(ENFORCEMENT_CONTROLS),
            },
        }

    def cancel(self, run_id) -> None:
        self.calls.append(("cancel", run_id))

    def cleanup(self, run_id) -> None:
        self.calls.append(("cleanup", run_id))


def serve(runtime) -> tuple[StrictHTTPServer, str]:
    """Start a real loopback http.server backed by ``runtime``; return it + URL."""
    service = StrictService(token=TOKEN, runtime=runtime)
    server = StrictHTTPServer(("127.0.0.1", 0), service)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, f"http://127.0.0.1:{server.server_address[1]}"


def client(base_url: str, *, authorization: str | None = f"Bearer {TOKEN}"):
    return providers.RemoteStrictExecutionProvider(
        client_platform="macos", base_url=base_url, authorization=authorization,
    )


def raw_status(base_url: str, path: str, *, method: str = "GET",
               token: str | None) -> int:
    headers = {"Authorization": f"Bearer {token}"} if token is not None else {}
    request = urllib.request.Request(  # noqa: S310 -- loopback test URL
        base_url + path, method=method, headers=headers,
        data=b"{}" if method == "POST" else None,
    )
    try:
        with urllib.request.urlopen(request, timeout=10) as response:  # noqa: S310
            return response.status
    except urllib.error.HTTPError as exc:
        return exc.code


def raw_oversized_request(
    base_url: str, path: str, *, declared_length: int, sent_body: bytes,
    token: str | None,
) -> tuple[int, float]:
    """Send a request whose ``Content-Length`` LIES about the body size — far
    fewer bytes actually follow than declared. ``urllib`` always sends a
    correct ``Content-Length``, so this needs a raw socket to prove the fix:
    if the handler ever calls ``rfile.read(declared_length)`` before checking
    the ceiling, it blocks waiting for bytes that never arrive, and this
    times out instead of returning a fast 413.
    """
    parts = urlsplit(base_url)
    lines = [
        f"POST {path} HTTP/1.1",
        f"Host: {parts.hostname}:{parts.port}",
        "Content-Type: application/json",
        f"Content-Length: {declared_length}",
        "Connection: close",
    ]
    if token is not None:
        lines.append(f"Authorization: Bearer {token}")
    header = ("\r\n".join(lines) + "\r\n\r\n").encode()
    started = time.time()
    response = b""
    with socket.create_connection((parts.hostname, parts.port), timeout=5) as sock:
        sock.sendall(header + sent_body)
        sock.settimeout(5)
        try:
            while True:
                chunk = sock.recv(4096)
                if not chunk:
                    break
                response += chunk
        except TimeoutError:
            # Connection remained open until client timeout; inspect whatever bytes arrived.
            pass
    elapsed = time.time() - started
    try:
        status = int(response.split(b"\r\n", 1)[0].split(b" ")[1])
    except (IndexError, ValueError):
        status = 0
    return status, elapsed


def raw_stalled_body_request(
    base_url: str, path: str, *, declared_length: int, sent_body: bytes,
    token: str, client_wait: float,
) -> tuple[bytes, float]:
    """Send headers with a legitimate, SUB-ceiling ``Content-Length``, write
    only ``sent_body``, then never send another byte and never close our end
    — the slowloris shape closes. Returns whatever the server sent
    back (empty if it just dropped the connection) and the elapsed wall time.

    ``client_wait`` must exceed the server's own body-read deadline so this
    proves the SERVER's bound fires, not the client giving up first; it is
    a generous fallback (so a regression fails fast instead of hanging the
    suite forever), not a race against the server's timeout.
    """
    parts = urlsplit(base_url)
    lines = [
        f"POST {path} HTTP/1.1",
        f"Host: {parts.hostname}:{parts.port}",
        "Content-Type: application/json",
        f"Content-Length: {declared_length}",
        f"Authorization: Bearer {token}",
    ]
    header = ("\r\n".join(lines) + "\r\n\r\n").encode()
    started = time.time()
    response = b""
    with socket.create_connection(
        (parts.hostname, parts.port), timeout=client_wait
    ) as sock:
        sock.sendall(header + sent_body)
        sock.settimeout(client_wait)
        try:
            while True:
                chunk = sock.recv(4096)
                if not chunk:
                    break
                response += chunk
        except TimeoutError:
            # Stalled body stayed open until client wait elapsed.
            pass
    elapsed = time.time() - started
    return response, elapsed


# ── PROTOCOL + AUTH (always runs) ────────────────────────────────────────────
def test_full_client_flow_against_inprocess_service() -> None:
    runtime = FakeRuntime()
    server, url = serve(runtime)
    try:
        remote = client(url)

        health = remote.health()
        check("health handshake passes the client's verified attestation",
              health["ready"] is True and health["strict"] is True)
        check("health reports the linux-strict identity",
              health["remote_provider_id"] == STRICT_SERVICE_PROVIDER_ID)
        check("health reports the gvisor-v1 isolation profile",
              health["isolation_profile"] == ISOLATION_PROFILE)

        run_id = "run-" + uuid.uuid4().hex
        result = remote.execute_managed(
            run_id, providers.ComputationSpec("python3", "print(42)", no_net=True))
        check("execute returns a verified strict receipt",
              result["strict_receipt"]["verified"] is True)
        check("receipt lists exactly the strict controls",
              set(result["strict_receipt"]["controls"]) == set(providers.STRICT_CONTROLS))
        check("execute ran under the client-chosen run id",
              ("execute", run_id) in runtime.calls)
        check("execution result carries the payload output",
              result.get("verdict") == "OK" and "42" in result.get("stdout", ""))

        inspected = remote.inspect(run_id)
        check("inspect returns the tracked run",
              inspected.get("run_id") == run_id and inspected.get("status") == "completed")

        remote.cancel(run_id)
        remote.cleanup(run_id)
        check("cancel routed to the owned run", ("cancel", run_id) in runtime.calls)
        check("cleanup routed to the owned run", ("cleanup", run_id) in runtime.calls)
    finally:
        server.shutdown()


def test_cleanup_is_idempotent() -> None:
    runtime = FakeRuntime()
    server, url = serve(runtime)
    try:
        remote = client(url)
        remote.cleanup("run-abc")
        remote.cleanup("run-abc")  # a second DELETE must not raise
        check("repeated cleanup is idempotent",
              runtime.calls.count(("cleanup", "run-abc")) == 2)
    finally:
        server.shutdown()


class FakeDocker:
    """The docker CLI as the runtime uses it, with Docker's own words."""

    def __init__(self) -> None:
        #: run id -> created | running | exited | dead | foreign
        self.containers: dict[str, str] = {}
        self.down = False
        self.stuck = False  # `rm` fails
        self.hangs: str | None = None  # this command never answers
        self.ran: list[str] = []

    def __call__(self, argv, **_kwargs):
        def done(code: int = 0, out: str = "", err: str = ""):
            return subprocess.CompletedProcess(argv, code, out, err)

        command, name = argv[1], argv[-1]
        run_id = name.removeprefix("codecalc-")
        state = self.containers.get(run_id)
        if command == self.hangs:
            raise subprocess.TimeoutExpired(argv, 10)
        if self.down:
            return done(1, err="Cannot connect to the Docker daemon. Is the docker daemon running?")
        if command == "info":
            return done(out=json.dumps({"Runtimes": {"runsc": {}}, "CgroupVersion": "2"}))
        if command == "run":
            run_id = argv[argv.index("--name") + 1].removeprefix("codecalc-")
            self.ran.append(run_id)
            self.containers[run_id] = "exited"
            return done(out='{"ok": true, "verdict": "OK", "stdout": "", "unenforced": []}')
        if command == "inspect":
            if state is None:
                return done(1, err=f"error: no such object: {name}")
            if "{{.State.Status}}" in argv:
                return done(out=f"{state}\n")
            owner = "someone-else" if state == "foreign" else OWNER_VALUE
            return done(out=json.dumps({OWNER_LABEL: owner, RUN_ID_LABEL: run_id}))
        if command == "kill":
            if state in ("created", "exited", "dead"):
                return done(1, err="Error response from daemon: cannot kill container: "
                                   f"{name}: container 0af3 is not running")
            self.containers[run_id] = "exited"
            return done()
        if command == "rm":
            if self.stuck:
                return done(1, err="Error response from daemon: container "
                                   f"{name}: driver failed to remove root filesystem")
            del self.containers[run_id]
            return done()
        raise AssertionError(f"unexpected docker command: {argv}")


def docker_runtime(docker: FakeDocker) -> DockerGVisorRuntime:
    return DockerGVisorRuntime(
        GVisorConfig(image="codecalc-exec@sha256:" + "a" * 64), runner=docker)


def test_a_cancel_before_the_run_arrives_is_not_reported_as_done() -> None:
    """During the health handshake the service has not heard of the run. Its
    "no such run" was reported as cancelled, and then the code ran. Now the
    service refuses a run that it has said is not there."""
    from codecalc import server as mcp_server
    docker = FakeDocker()
    http, url = serve(docker_runtime(docker))
    remote = client(url)
    in_handshake, go_on = threading.Event(), threading.Event()
    real = remote._transport

    def transport(method, path, *rest):
        answer = real(method, path, *rest)
        if path == "/v1/health":
            in_handshake.set()
            go_on.wait(30)
        return answer

    remote._transport = transport
    registry = providers.ProviderRegistry(default_provider_id=remote.provider_id)
    registry.register(remote)
    saved = mcp_server._run_supervisor
    try:
        with run_state_dir("codecalc-early-") as root:
            supervisor = run_supervisor.RunSupervisor(registry, state_dir=Path(root))
            mcp_server._run_supervisor = supervisor
            handle = supervisor.start(providers.ComputationSpec("python3", "print(1)"),
                                      provider_id=remote.provider_id)
            in_handshake.wait(30)
            answer = mcp_server.run_cancel(handle.run_id)
            go_on.set()
            result = supervisor.wait(handle.run_id, timeout=30)
        check("the code does not run after that answer",
              docker.ran == [] and result.get("ok") is False, str(result))
        check("the cancel is still reported as failed, as nothing was stopped",
              answer.get("ok") is False and "cancelled" not in answer
              and answer.get("provider_error") == "provider_cancel_failed", str(answer))
    finally:
        go_on.set()
        mcp_server._run_supervisor = saved
        http.shutdown()
        http.server_close()


def test_a_failed_removal_is_reported() -> None:
    docker = FakeDocker()
    server, url = serve(docker_runtime(docker))

    def delete() -> int:
        return raw_status(url, "/v1/runs/r1", method="DELETE", token=TOKEN)

    try:
        docker.containers = {"r1": "exited"}
        docker.stuck = True
        check("a container Docker will not remove is not reported cleaned",
              delete() == HTTPStatus.CONFLICT)
        docker.stuck, docker.down = False, True
        check("nor is one behind a Docker daemon that does not answer",
              delete() == HTTPStatus.CONFLICT)
        docker.down = False
        check("a later DELETE removes it",
              delete() == HTTPStatus.OK and docker.containers == {})
        check("and one after that is still fine", delete() == HTTPStatus.OK)

        docker.stuck = True
        result = client(url).execute_managed(
            "r2", providers.ComputationSpec("python3", "print(1)"))
        check("a run whose container stays keeps its result, and says so",
              result.get("ok") is True and bool(result.get("cleanup_error")), str(result))
        docker.stuck = False
        for n, command in enumerate(("rm", "inspect")):
            docker.hangs = command
            result = client(url).execute_managed(
                f"h{n}", providers.ComputationSpec("python3", "print(1)"))
            check(f"so does one whose `docker {command}` hangs",
                  result.get("ok") is True and bool(result.get("cleanup_error")), str(result))
            code = raw_status(url, f"/v1/runs/h{n}", method="DELETE", token=TOKEN)
            check(f"a DELETE whose `docker {command}` hangs is a conflict",
                  code == HTTPStatus.CONFLICT, str(code))
    finally:
        server.shutdown()
        server.server_close()


def test_a_later_removal_clears_the_cleanup_error() -> None:
    """The service could not remove the container, the DELETE after it could:
    `cleaned: true` came with the old error."""
    from codecalc import server as mcp_server
    docker = FakeDocker()
    http, url = serve(docker_runtime(docker))
    remote = client(url)
    real = remote._transport
    works_again = True

    def transport(method, path, *rest):
        docker.stuck = method != "DELETE" or not works_again
        return real(method, path, *rest)

    remote._transport = transport
    registry = providers.ProviderRegistry(default_provider_id=remote.provider_id)
    registry.register(remote)
    spec = providers.ComputationSpec("python3", "print(1)")
    saved = mcp_server._run_supervisor
    try:
        with run_state_dir("codecalc-cleared-") as root:
            supervisor = run_supervisor.RunSupervisor(registry, state_dir=Path(root))
            mcp_server._run_supervisor = supervisor
            works_again = False
            handle = supervisor.start(spec, provider_id=remote.provider_id)
            supervisor.wait(handle.run_id, timeout=30)
            answer = mcp_server.run_inspect(handle.run_id)
            check("run_inspect: a container that stays is reported",
                  answer.get("cleaned") is False and bool(answer.get("cleanup_error")),
                  str(answer))
            works_again = True
            for label in ("once it is removed", "at the next look"):
                answer = mcp_server.run_inspect(handle.run_id)
                check(f"run_inspect: no error {label}",
                      answer.get("ok") is True and answer.get("cleaned") is True
                      and "cleanup_error" not in answer, str(answer))
            result = execution_service.ExecutionService(
                registry, supervisor=supervisor).execute(spec)
            check("execute_code: no error once it is removed",
                  result.get("ok") is True and "cleanup_error" not in result, str(result))
    finally:
        mcp_server._run_supervisor = saved
        http.shutdown()
        http.server_close()


def test_a_run_that_is_gone_is_recovered() -> None:
    """Recovery cancels, then cleans up. A run that had already finished made
    cancel answer 409 for ever, so its record never left "running"."""
    docker = FakeDocker()
    server, url = serve(docker_runtime(docker))

    def recover(container: str | None, *, down: bool = False,
                base_url: str = url, named: bool = True) -> tuple[str, str | None]:
        docker.down = down
        docker.containers = {} if container is None else {"r1": container}
        remote = client(base_url)
        registry = providers.ProviderRegistry(default_provider_id=remote.provider_id)
        registry.register(remote)
        with run_state_dir("codecalc-gone-") as root:
            path = Path(root) / "r1.json"
            path.write_text(json.dumps({
                "run_id": "r1", "provider_id": remote.provider_id, "state": "running",
                **({"provider_service": remote.service_identity} if named else {}),
            }), encoding="utf-8")
            with contextlib.redirect_stderr(io.StringIO()):
                run_supervisor.RunSupervisor(registry, state_dir=Path(root)).recover_orphans()
            return (json.loads(path.read_text(encoding="utf-8"))["state"],
                    docker.containers.get("r1"))

    try:
        for label, container in (("that finished and was removed", None),
                                 ("that finished, container still there", "exited"),
                                 ("whose container is dead", "dead"),
                                 ("still running", "running")):
            got = recover(container)
            check(f"a remote run {label} is recovered", got == ("recovered", None), str(got))
        got = recover("created")
        check("a container that nothing will start any more is removed",
              got == ("recovered", None), str(got))
        got = recover("running", named=False)
        check("a record that names no service is recovered where its run is found",
              got == ("recovered", None), str(got))
        got = recover(None, named=False)
        check("and left where it is not, as another service may have it",
              got[0] == "running", str(got))
        got = recover("foreign")
        check("a foreign container is not taken for a finished run",
              got == ("running", "foreign"), str(got))
        got = recover("running", down=True)
        check("nor is a Docker daemon that does not answer",
              got == ("running", "running"), str(got))
        got = recover(None, base_url=url + "/elsewhere")
        check("nor is a 404 from a wrong address", got[0] == "running", str(got))
        server.service._executing.append("r1")
        got = recover(None)
        check("nor is a run the service is still starting", got[0] == "running", str(got))
        got = recover("created")
        check("nor is a container that is about to start",
              got == ("running", "created"), str(got))
    finally:
        server.shutdown()
        server.server_close()


def _ask(url: str, path: str, method: str = "POST",
         body: dict | None = None) -> tuple[int, dict]:
    request = urllib.request.Request(  # noqa: S310 -- loopback test URL
        url + path, method=method, data=json.dumps(body or {}).encode(),
        headers={"Authorization": f"Bearer {TOKEN}"})
    try:
        with urllib.request.urlopen(request, timeout=30) as response:  # noqa: S310
            return response.status, json.loads(response.read())
    except urllib.error.HTTPError as exc:
        with exc:
            return exc.code, json.loads(exc.read())


def test_a_run_declared_over_does_not_start_afterwards() -> None:
    """Recovery was told "no such run", or that the run was deleted, while its
    execute request was still on the way. The code then ran with no owner."""
    docker = FakeDocker()
    server, url = serve(docker_runtime(docker))
    spec = {"language": "python3", "code": "print(1)"}
    limit, lifetime = strict_service.MAX_ENDED_RUNS, strict_service.ENDED_RUN_SECONDS
    try:
        code, answer = _ask(url, "/v1/runs/gone/cancel")
        check("the service has no such run",
              code == HTTPStatus.NOT_FOUND and answer.get("reason") == "no_such_run")
        code, answer = _ask(url, "/v1/runs/gone/execute", body=spec)
        check("an execute that arrives after that answer is refused",
              code == HTTPStatus.CONFLICT and answer.get("reason") == "run_ended"
              and docker.ran == [], str((code, answer, docker.ran)))
        _ask(url, "/v1/runs/deleted", "DELETE")
        code, _ = _ask(url, "/v1/runs/deleted/execute", body=spec)
        check("so is one that arrives after a DELETE",
              code == HTTPStatus.CONFLICT and docker.ran == [], str(docker.ran))
        code, _ = _ask(url, "/v1/runs/other/execute", body=spec)
        check("any other run still starts", code == HTTPStatus.OK and docker.ran == ["other"])

        strict_service.MAX_ENDED_RUNS = 2
        for name in ("a", "b", "c"):
            _ask(url, f"/v1/runs/{name}", "DELETE")
        check("the ids are bounded, the oldest is forgotten first",
              list(server.service._ended) == ["b", "c"], str(list(server.service._ended)))
        strict_service.ENDED_RUN_SECONDS = 0
        _ask(url, "/v1/runs/d", "DELETE")
        code, _ = _ask(url, "/v1/runs/d/execute", body=spec)
        check("and forgotten after a time", code == HTTPStatus.OK, str(code))
    finally:
        strict_service.MAX_ENDED_RUNS, strict_service.ENDED_RUN_SECONDS = limit, lifetime
        server.shutdown()
        server.server_close()


def test_a_run_without_its_container_yet_is_not_reported_deleted() -> None:
    docker = FakeDocker()
    at_probe, go_on = threading.Event(), threading.Event()

    def runner(argv, **kwargs):
        if argv[1] == "info":
            at_probe.set()
            go_on.wait(30)
        return docker(argv, **kwargs)

    server, url = serve(DockerGVisorRuntime(
        GVisorConfig(image="codecalc-exec@sha256:" + "a" * 64), runner=runner))
    worker = threading.Thread(target=_ask, args=(
        url, "/v1/runs/r1/execute", "POST", {"language": "python3", "code": "print(1)"}))
    try:
        worker.start()
        at_probe.wait(30)
        code, _ = _ask(url, "/v1/runs/r1", "DELETE")
        check("DELETE of a run about to start is a conflict",
              code == HTTPStatus.CONFLICT, str(code))
        go_on.set()
        worker.join(30)
        code, _ = _ask(url, "/v1/runs/r1", "DELETE")
        check("and works once its request is over", code == HTTPStatus.OK, str(code))
    finally:
        go_on.set()
        server.shutdown()
        server.server_close()


def test_a_token_inside_a_protocol_word_does_not_change_it() -> None:
    for token in ("run", "no_such_run"):
        service = StrictService(token=token, runtime=docker_runtime(FakeDocker()))
        headers = {"Authorization": f"Bearer {token}"}
        _status, answer = service.dispatch("POST", "/v1/runs/r1/cancel", headers, b"{}")
        check(f"the reason survives the token {token!r}",
              answer.get("reason") == "no_such_run", str(answer))
        service._runs["r2"] = {"run_id": "r2", "status": "running", "error": f"x {token} x"}
        _status, answer = service.dispatch("GET", "/v1/runs/r2", headers, b"")
        check(f"so does the status, and an error is still redacted, for {token!r}",
              answer.get("status") == "running" and token not in answer["error"], str(answer))


def test_bearer_auth_is_required() -> None:
    server, url = serve(FakeRuntime())
    try:
        check("no token is 401",
              raw_status(url, "/v1/health", token=None) == HTTPStatus.UNAUTHORIZED)
        check("wrong token is 401",
              raw_status(url, "/v1/health", token="not-the-token")  # noqa: S106 -- a deliberately wrong test token
              == HTTPStatus.UNAUTHORIZED)
        check("right token is 200",
              raw_status(url, "/v1/health", token=TOKEN) == HTTPStatus.OK)
        check("no token cannot execute",
              raw_status(url, "/v1/runs/r1/execute", method="POST", token=None)
              == HTTPStatus.UNAUTHORIZED)
    finally:
        server.shutdown()


def test_broken_health_makes_client_refuse_before_payload() -> None:
    # An incomplete enforcement block must fail the client's attestation, and no
    # payload may be submitted after that failure.
    runtime = FakeRuntime(enforcement_ok=False)
    server, url = serve(runtime)
    try:
        remote = client(url)
        result = remote.execute(
            providers.ComputationSpec("python3", "print('must-not-run')", no_net=True))
        check("incomplete health fails the client attestation", result["ok"] is False)
        check("failed attestation has the stable code",
              result["provider_error"] == "strict_attestation_failed")
        check("no payload was executed after a failed handshake",
              not any(call[0] == "execute" for call in runtime.calls))
    finally:
        server.shutdown()


def test_oversized_content_length_rejected_before_read_and_before_auth() -> None:
    # A pre-auth, unbounded body read is a memory-exhaustion DoS: an
    # unauthenticated caller could force a giant allocation before the 401.
    # Declare a body far over MAX_CONTENT_LENGTH but only ever SEND a few
    # bytes, and omit the Authorization header entirely — if the handler read
    # the declared length before checking the ceiling (or before the auth
    # gate), it would block waiting on bytes that never arrive, and this test
    # would time out instead of getting a fast 413.
    server, url = serve(FakeRuntime())
    try:
        status, elapsed = raw_oversized_request(
            url, "/v1/runs/oversized-run/execute",
            declared_length=MAX_CONTENT_LENGTH + 4096,
            sent_body=b'{"language": "python3"}',
            token=None,
        )
        check("an oversized unauthenticated body is rejected with 413",
              status == HTTPStatus.REQUEST_ENTITY_TOO_LARGE, f"status={status}")
        check("the oversized body was refused promptly, never read",
              elapsed < 4, f"elapsed={elapsed:.2f}s")
        check("the run was never admitted to the registry",
              "oversized-run" not in server.service._runs)
    finally:
        server.shutdown()


def test_stalled_body_read_is_bounded_by_a_deadline() -> None:
    # MAX_CONTENT_LENGTH alone only closes the OVERSIZED-body DoS.
    # A client that declares a legitimate, sub-ceiling Content-Length and
    # then dribbles/stalls the body must not pin a worker thread past a
    # bounded deadline (unbounded by MAX_CONCURRENT_RUNS: this runs before
    # dispatch() ever sees the request). The server's own deadline is
    # patched small so the test proves the SERVER's bound fires quickly,
    # not the (deliberately generous) client-side fallback.
    original = strict_service.MAX_BODY_READ_SECONDS
    strict_service.MAX_BODY_READ_SECONDS = 1.0
    server, url = serve(FakeRuntime())
    try:
        response, elapsed = raw_stalled_body_request(
            url, "/v1/runs/stalled-run/execute",
            declared_length=1000,  # well under MAX_CONTENT_LENGTH
            sent_body=b'{"lang',  # a handful of bytes, then silence forever
            token=TOKEN,
            client_wait=strict_service.MAX_BODY_READ_SECONDS + 10,
        )
        check("a stalled sub-ceiling body does not pin the worker past the "
              "server's deadline",
              elapsed < strict_service.MAX_BODY_READ_SECONDS + 5,
              f"elapsed={elapsed:.2f}s")
        check("the stalled connection is dropped, never answered with a 200",
              not response.startswith(b"HTTP/1.1 200"),
              f"response={response[:80]!r}")
        check("the stalled run was never admitted to the registry "
              "(dispatch() never ran)",
              "stalled-run" not in server.service._runs)
    finally:
        strict_service.MAX_BODY_READ_SECONDS = original
        server.shutdown()


def test_run_registry_does_not_grow_without_bound() -> None:
    runtime = FakeRuntime()
    service = StrictService(token=TOKEN, runtime=runtime)
    total = MAX_TRACKED_RUNS + 50
    for i in range(total):
        status, _ = service.dispatch(
            "POST", f"/v1/runs/run-cap-{i:05d}/execute",
            {"Authorization": f"Bearer {TOKEN}"},
            json.dumps({"language": "python3", "code": "x"}).encode(),
        )
        if status != HTTPStatus.OK:
            check(f"submission {i} succeeded", False, f"status={status}")
            break
    check("the run registry never exceeds MAX_TRACKED_RUNS",
          len(service._runs) <= MAX_TRACKED_RUNS, f"len={len(service._runs)}")
    check("the newest run is retained, not evicted",
          f"run-cap-{total - 1:05d}" in service._runs)
    check("an old run beyond the cap was evicted",
          "run-cap-00000" not in service._runs)


def test_concurrent_run_cap_returns_429() -> None:
    runtime = FakeRuntime()
    service = StrictService(token=TOKEN, runtime=runtime)
    with service._lock:
        for i in range(MAX_CONCURRENT_RUNS):
            service._runs[f"in-flight-{i}"] = {
                "run_id": f"in-flight-{i}", "status": "running",
            }
    status, _ = service.dispatch(
        "POST", "/v1/runs/one-more/execute",
        {"Authorization": f"Bearer {TOKEN}"},
        json.dumps({"language": "python3", "code": "x"}).encode(),
    )
    check("a run submitted above the concurrency cap is refused",
          status == HTTPStatus.TOO_MANY_REQUESTS, f"status={status}")
    check("the refused run was never handed to the runtime",
          not any(call == ("execute", "one-more") for call in runtime.calls))
    check("the refused run was not admitted to the registry",
          "one-more" not in service._runs)


def test_unencodable_text_is_refused_before_a_run_starts() -> None:
    runtime = FakeRuntime()
    service = StrictService(token=TOKEN, runtime=runtime)
    for name in ("code", "stdin"):
        spec = {"language": "python3", "code": "x", name: "a\ud800"}
        status, body = service.dispatch(
            "POST", f"/v1/runs/bad-{name}/execute", {"Authorization": f"Bearer {TOKEN}"},
            json.dumps(spec).encode())
        check(f"a lone surrogate in {name} is a bad request",
              status == HTTPStatus.BAD_REQUEST and name in str(body), f"{status} {body}")
    check("neither reached the runtime or the registry",
          not runtime.calls and not service._runs, f"{runtime.calls}")


def test_non_strict_runtime_exception_releases_the_concurrency_slot() -> None:
    # A failure from runtime.execute() that is NOT StrictRuntimeUnavailable —
    # subprocess.TimeoutExpired and OSError are the real cases, from
    # strict_runtime's `subprocess.run(..., timeout=timeout+5)` — must still
    # settle the record to a terminal state and free its concurrency slot.
    # Leaving it "running" forever would let MAX_CONCURRENT_RUNS hung
    # containers wedge the service at 429 permanently: the exact
    # availability DoS the concurrency cap exists to close, moved one
    # exception type over.
    timeout_exc = subprocess.TimeoutExpired(cmd="docker run codecalc-exec", timeout=15)
    runtime = FakeRuntime(execute_raises=timeout_exc)
    service = StrictService(token=TOKEN, runtime=runtime)

    for i in range(MAX_CONCURRENT_RUNS):
        status, _ = service.dispatch(
            "POST", f"/v1/runs/wedge-{i}/execute",
            {"Authorization": f"Bearer {TOKEN}"},
            json.dumps({"language": "python3", "code": "x"}).encode(),
        )
        check(f"wedge run {i}: a non-StrictRuntimeUnavailable failure still returns a "
              f"definitive 500, not a hang", status == HTTPStatus.INTERNAL_SERVER_ERROR,
              f"status={status}")
    check("(a) every wedge run's record is terminal, none stuck 'running'",
          all(r.get("status") != "running" for r in service._runs.values()),
          f"statuses={[r.get('status') for r in service._runs.values()]}")

    # (b) the slot was released: a fresh run is NOT wedged at 429 even though
    # MAX_CONCURRENT_RUNS runs just "failed" without ever completing.
    service._runtime = FakeRuntime()
    status, _ = service.dispatch(
        "POST", "/v1/runs/after-wedge/execute",
        {"Authorization": f"Bearer {TOKEN}"},
        json.dumps({"language": "python3", "code": "x"}).encode(),
    )
    check("(b) a run submitted after N terminal failures is not wedged at 429",
          status == HTTPStatus.OK, f"status={status}")

    # (c) _evict_oldest_locked can reclaim a record the exception path left
    # behind: push the registry past its cap and confirm the earliest
    # wedge-run record — terminal, never "completed" — is gone.
    for i in range(MAX_TRACKED_RUNS):
        service.dispatch(
            "POST", f"/v1/runs/fill-{i:05d}/execute",
            {"Authorization": f"Bearer {TOKEN}"},
            json.dumps({"language": "python3", "code": "x"}).encode(),
        )
    check("(c) a terminal record left by the exception path is reclaimed by eviction",
          "wedge-0" not in service._runs, f"len={len(service._runs)}")


def test_timeout_above_ceiling_is_clamped() -> None:
    runtime = FakeRuntime()
    service = StrictService(token=TOKEN, runtime=runtime)
    huge = MAX_TIMEOUT_SECONDS * 10
    status, _ = service.dispatch(
        "POST", "/v1/runs/clamp-run/execute",
        {"Authorization": f"Bearer {TOKEN}"},
        json.dumps({"language": "python3", "code": "x", "timeout": huge}).encode(),
    )
    check("a run with an oversized timeout still executes", status == HTTPStatus.OK)
    check("the timeout handed to the runtime is clamped to the ceiling",
          runtime.last_timeout == MAX_TIMEOUT_SECONDS,
          f"last_timeout={runtime.last_timeout}")


def test_max_cpu_is_forwarded_and_clamped() -> None:
    # max_cpu = 2 (below the ceiling) forwards as-is.
    runtime = FakeRuntime()
    service = StrictService(token=TOKEN, runtime=runtime)
    status, _ = service.dispatch(
        "POST", "/v1/runs/cpu-below-ceiling/execute",
        {"Authorization": f"Bearer {TOKEN}"},
        json.dumps({"language": "python3", "code": "x", "max_cpu": 2}).encode(),
    )
    check("a run with max_cpu below the ceiling still executes", status == HTTPStatus.OK)
    check("cpu_count handed to the runtime matches the requested max_cpu",
          runtime.last_kwargs is not None and runtime.last_kwargs.get("cpu_count") == 2,
          f"last_kwargs={runtime.last_kwargs}")

    # max_cpu = 100 (above the ceiling) is clamped, not rejected.
    runtime = FakeRuntime()
    service = StrictService(token=TOKEN, runtime=runtime)
    status, _ = service.dispatch(
        "POST", "/v1/runs/cpu-above-ceiling/execute",
        {"Authorization": f"Bearer {TOKEN}"},
        json.dumps({"language": "python3", "code": "x", "max_cpu": 100}).encode(),
    )
    check("a run with an oversized max_cpu still executes", status == HTTPStatus.OK)
    check("cpu_count handed to the runtime is clamped to MAX_CPU_COUNT",
          runtime.last_kwargs is not None and runtime.last_kwargs.get("cpu_count") == MAX_CPU_COUNT,
          f"last_kwargs={runtime.last_kwargs}")

    # max_cpu absent entirely: no cpu_count kwarg, runtime default applies.
    runtime = FakeRuntime()
    service = StrictService(token=TOKEN, runtime=runtime)
    status, _ = service.dispatch(
        "POST", "/v1/runs/cpu-absent/execute",
        {"Authorization": f"Bearer {TOKEN}"},
        json.dumps({"language": "python3", "code": "x"}).encode(),
    )
    check("a run with no max_cpu still executes", status == HTTPStatus.OK)
    check("no cpu_count kwarg is forwarded when max_cpu is absent",
          runtime.last_kwargs is not None and "cpu_count" not in runtime.last_kwargs,
          f"last_kwargs={runtime.last_kwargs}")

    # max_cpu = 0: same as absent — _positive_int treats it as "use the default".
    runtime = FakeRuntime()
    service = StrictService(token=TOKEN, runtime=runtime)
    status, _ = service.dispatch(
        "POST", "/v1/runs/cpu-zero/execute",
        {"Authorization": f"Bearer {TOKEN}"},
        json.dumps({"language": "python3", "code": "x", "max_cpu": 0}).encode(),
    )
    check("a run with max_cpu=0 still executes", status == HTTPStatus.OK)
    check("no cpu_count kwarg is forwarded when max_cpu is 0",
          runtime.last_kwargs is not None and "cpu_count" not in runtime.last_kwargs,
          f"last_kwargs={runtime.last_kwargs}")


def test_empty_controls_receipt_yields_empty_enforcement() -> None:
    # A runtime that ever returns a receipt with missing/empty controls must
    # not have the server synthesize the full control set as True — that is
    # fail-OPEN. It must come back empty (fail-CLOSED); a genuinely partial
    # (non-empty) list is untouched, since the client already rejects it.
    empty = {
        "ok": True, "verdict": "OK", "stdout": "", "stderr": "", "exit_code": 0,
        "unenforced": [],
        "strict_receipt": {"verified": True, "isolation_profile": ISOLATION_PROFILE,
                            "runtime": "runsc", "controls": []},
    }
    missing = {
        "ok": True, "verdict": "OK", "stdout": "", "stderr": "", "exit_code": 0,
        "unenforced": [],
        "strict_receipt": {"verified": True, "isolation_profile": ISOLATION_PROFILE,
                            "runtime": "runsc"},  # no "controls" key at all
    }
    for label, tainted in (("empty controls list", empty), ("missing controls key", missing)):
        service = StrictService(token=TOKEN, runtime=FakeRuntime(execute_result=tainted))
        status, payload = service.dispatch(
            "POST", "/v1/runs/no-controls/execute",
            {"Authorization": f"Bearer {TOKEN}"},
            json.dumps({"language": "python3", "code": "x"}).encode(),
        )
        check(f"{label}: response is still 200", status == HTTPStatus.OK)
        check(f"{label}: enforcement is EMPTY, not synthesized all-True",
              payload.get("enforcement") == {}, f"enforcement={payload.get('enforcement')!r}")


def test_empty_controls_fails_client_attestation() -> None:
    # Close the loop end-to-end through the real client: fail-closed
    # enforcement must make execute_managed refuse the receipt, exactly like
    # test_broken_health_makes_client_refuse_before_payload does for health.
    tainted = {
        "ok": True, "verdict": "OK", "stdout": "42\n", "stderr": "", "exit_code": 0,
        "unenforced": [],
        "strict_receipt": {"verified": True, "isolation_profile": ISOLATION_PROFILE,
                            "runtime": "runsc", "controls": []},
    }
    server, url = serve(FakeRuntime(execute_result=tainted))
    try:
        remote = client(url)
        run_id = "run-" + uuid.uuid4().hex
        result = remote.execute_managed(
            run_id, providers.ComputationSpec("python3", "print(42)", no_net=True))
        check("an empty-controls receipt fails the client's attestation",
              result["ok"] is False
              and result["provider_error"] == "strict_attestation_failed")
    finally:
        server.shutdown()


def test_unavailable_runtime_reports_not_ready() -> None:
    runtime = FakeRuntime(probe_raises="Docker Engine is unavailable")
    server, url = serve(runtime)
    try:
        remote = client(url)
        check("an unproven boundary is reported not ready",
              remote.health()["ready"] is False)
    finally:
        server.shutdown()


def test_service_never_leaks_the_credential() -> None:
    # Server-side redaction, exercised directly: a runtime result that echoes the
    # token must come back redacted, never verbatim.
    tainted = {
        "ok": True, "verdict": "OK", "stdout": f"Bearer {TOKEN}", "stderr": "",
        "exit_code": 0, "unenforced": [], "detail": TOKEN,
        "strict_receipt": {"verified": True, "isolation_profile": ISOLATION_PROFILE,
                           "runtime": "runsc", "controls": list(ENFORCEMENT_CONTROLS)},
    }
    service = StrictService(token=TOKEN, runtime=FakeRuntime(execute_result=tainted))
    status, payload = service.dispatch(
        "POST", "/v1/runs/run-x/execute", {"Authorization": f"Bearer {TOKEN}"},
        json.dumps({"language": "python3", "code": "x"}).encode())
    body = json.dumps(payload)
    check("execute response redacts the credential",
          status == HTTPStatus.OK and TOKEN not in body and "[REDACTED]" in body)


def test_missing_authorization_never_reaches_the_runtime() -> None:
    runtime = FakeRuntime()
    service = StrictService(token=TOKEN, runtime=runtime)
    status, _ = service.dispatch("GET", "/v1/health", {}, b"")
    check("unauthenticated request is 401", status == HTTPStatus.UNAUTHORIZED)
    check("unauthenticated request never touched the runtime", runtime.calls == [])


def test_serve_strict_refuses_without_a_token(monkeypatch_env=None) -> None:
    # The entrypoint refuses to start when the token env is unset — the
    # fail-closed posture for a service whose whole job is authentication.
    from codecalc import strict_service
    saved = os.environ.pop(strict_service.STRICT_SERVICE_TOKEN_ENV, None)
    try:
        rc_loopback = strict_service.main(["--host", "127.0.0.1", "--port", "0"])
        rc_routable = strict_service.main(["--host", "0.0.0.0", "--port", "0"])  # noqa: S104 -- refused before any bind; asserts the refusal
        check("token-less loopback start is refused", rc_loopback == 2)
        check("token-less routable start is refused", rc_routable == 2)
    finally:
        if saved is not None:
            os.environ[strict_service.STRICT_SERVICE_TOKEN_ENV] = saved


# ── REAL runsc end-to-end (Cave-only, SKIPS without runsc) ───────────────────
def test_the_client_waits_as_long_as_the_service_may_take() -> None:
    """The service answers after its own Docker calls, the clean-up included. A
    client that gives up before that loses the result of a run that went well."""
    allowed: list[float] = []

    class SlowestDocker(FakeDocker):
        def __call__(self, argv, **kwargs):
            allowed.append(kwargs["timeout"])
            if argv[1] == "inspect" and "{{.Id}}" in argv:
                return subprocess.CompletedProcess(argv, 0, "0af3\n", "")
            return super().__call__(argv, **kwargs)

    docker = SlowestDocker()
    docker.stuck = True  # the longest way: `rm` fails, so it looks once more
    spec = providers.ComputationSpec("python3", "print(1)", timeout=30)
    result = docker_runtime(docker).execute("slow", language=spec.language,
                                            source=spec.code, timeout=spec.timeout)
    longest = strict_service.MAX_BODY_READ_SECONDS + sum(allowed)
    check("the slowest run still has its result", result.get("verdict") == "OK"
          and bool(result.get("cleanup_error")))

    waits: dict[str, float] = {}

    def transport(method, path, headers, payload, timeout):
        waits[path.rpartition("/")[2]] = timeout
        if path == "/v1/health":
            return {"interface_version": providers.PROVIDER_INTERFACE_VERSION,
                    "provider_id": "linux-strict", "ready": True, "strict": True,
                    "isolation_profile": ISOLATION_PROFILE,
                    "enforcement": dict.fromkeys(ENFORCEMENT_CONTROLS, True)}
        return {"ok": True, "verdict": "OK", "stdout": "", "unenforced": [],
                "enforcement": dict.fromkeys(ENFORCEMENT_CONTROLS, True)}

    provider = providers.RemoteStrictExecutionProvider(
        client_platform="macos", base_url="https://strict.example",
        authorization=f"Bearer {TOKEN}", transport=transport)
    registry = providers.ProviderRegistry(default_provider_id=provider.provider_id)
    registry.register(provider)

    class Supervisor(run_supervisor.RunSupervisor):
        def wait(self, run_id, *, timeout=None, **options):
            waits["supervisor"] = timeout
            return super().wait(run_id, timeout=timeout, **options)

    with run_state_dir("codecalc-strict-wait-") as root:
        service = execution_service.ExecutionService(
            registry, supervisor=Supervisor(registry, state_dir=Path(root)))
        service.execute(spec)
    check("the client waits longer than the service may take",
          longest < waits["execute"] < longest + 60, f"-> {waits} against {longest}")
    check("the caller waits longer than the client's two requests",
          waits["health"] + waits["execute"] < waits["supervisor"] < waits["execute"] + 120,
          f"-> {waits}")


def test_serve_strict_starts_without_docker() -> None:
    """No `docker` program is a host that is not ready, like a Docker that is
    down: the service says so and serves /v1/health, which is not ready."""
    with tempfile.TemporaryDirectory(prefix="codecalc-no-docker-") as empty, \
            socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
        probe.close()
        env = {**os.environ, "PATH": empty, strict_service.STRICT_SERVICE_TOKEN_ENV: TOKEN,
               "PYTHONPATH": str(Path(__file__).resolve().parents[1])}
        proc = subprocess.Popen(
            [sys.executable, "-m", "codecalc.server", "serve-strict", "--port", str(port)],
            env=env, cwd=empty, stderr=subprocess.PIPE, text=True)
        health: dict = {}
        try:
            until = time.monotonic() + 60
            while time.monotonic() < until and proc.poll() is None and not health:
                try:
                    health = _ask(f"http://127.0.0.1:{port}", "/v1/health", "GET")[1]
                except OSError:
                    time.sleep(0.1)
        finally:
            proc.terminate()
            said = proc.communicate(timeout=30)[1]
    check("without docker the service starts and is not ready",
          health.get("ready") is False and "Docker" in str(health.get("error")),
          f"-> {health}")
    check("it does not end with a traceback", "Traceback" not in said, f"-> {said[-400:]}")
    if os.name != "nt":
        # Windows also looks in its system folder, and docker.exe can be there.
        check("it says plainly that docker could not be run",
              "could not run 'docker'" in said, f"-> {said[-400:]}")
    missing = "codecalc-no-such-docker"
    try:
        DockerGVisorRuntime(
            GVisorConfig(image="codecalc-exec@sha256:" + "a" * 64, docker=missing)).recover_orphans()
        why = "no error"
    except StrictRuntimeUnavailable as exc:
        why = str(exc)
    check("looking for leftovers names a docker program that is not there",
          f"could not run {missing!r}" in why, f"-> {why}")


def test_cancel_without_docker_is_a_clear_503() -> None:
    def gone(argv, **_kwargs):
        raise FileNotFoundError(2, "No such file or directory", argv[0])

    def silent(argv, **_kwargs):
        raise subprocess.TimeoutExpired(argv, 10)

    for what, docker, words in (("no docker program", gone, "could not run 'docker'"),
                                ("a silent docker", silent, "did not answer in time")):
        server, url = serve(docker_runtime(docker))
        try:
            status, answer = _ask(url, "/v1/runs/some-run/cancel")
        finally:
            server.shutdown()
            server.server_close()
        check(f"cancel with {what}: 503 in plain words",
              status == 503 and words in str(answer.get("error"))
              and "Errno" not in str(answer) and answer.get("cancelled") is False,
              f"-> {status} {answer}")


def test_cancel_while_the_daemon_is_down_is_a_503() -> None:
    """The docker program is there, but its daemon does not answer: also when
    that starts between two of the calls that a cancel makes."""
    class DownFrom(FakeDocker):
        def __init__(self, call: int) -> None:
            super().__init__()
            self.left = call

        def __call__(self, argv, **kwargs):
            self.down = self.left <= 0
            self.left -= 1
            return super().__call__(argv, **kwargs)

    for state, calls in (("running", 0), ("running", 1), ("created", 3), ("created", 4)):
        docker = DownFrom(calls)
        docker.containers["some-run"] = state
        server, url = serve(docker_runtime(docker))
        try:
            status, answer = _ask(url, "/v1/runs/some-run/cancel")
        finally:
            server.shutdown()
            server.server_close()
        check(f"cancel of a {state} run, daemon down after {calls} calls: 503",
              status == 503 and answer.get("cancelled") is False
              and "ownership" not in str(answer), f"-> {status} {answer}")

    class NoLabels(FakeDocker):
        def __call__(self, argv, **kwargs):
            if "{{json .Config.Labels}}" in argv:
                return subprocess.CompletedProcess(argv, 1, "", "template parsing error")
            return super().__call__(argv, **kwargs)

    docker = NoLabels()
    docker.containers["some-run"] = "running"
    server, url = serve(docker_runtime(docker))
    try:
        status, answer = _ask(url, "/v1/runs/some-run/cancel")
    finally:
        server.shutdown()
        server.server_close()
    check("cancel when Docker has the container but not its labels: 503 that says so",
          status == 503 and "could not read its labels" in str(answer.get("error"))
          and answer.get("reason") == "docker_unavailable"
          and answer.get("cancelled") is False and docker.containers["some-run"] == "running",
          f"-> {status} {answer}")

    class GoneMeanwhile(FakeDocker):
        def __call__(self, argv, **kwargs):
            answer = super().__call__(argv, **kwargs)
            if argv[1] == "kill":
                del self.containers["some-run"]
            return answer

    class BadLabels(FakeDocker):
        def __call__(self, argv, **kwargs):
            answer = super().__call__(argv, **kwargs)
            if "{{json .Config.Labels}}" in argv and answer.returncode == 0:
                return subprocess.CompletedProcess(argv, 0, "{cut off", "")
            return answer

    docker = BadLabels()
    docker.containers["some-run"] = "running"
    server, url = serve(docker_runtime(docker))
    try:
        status, answer = _ask(url, "/v1/runs/some-run/cancel")
        ran, result = _ask(url, "/v1/runs/another/execute",
                           body={"language": "python3", "code": "x"})
    finally:
        server.shutdown()
        server.server_close()
    check("cancel when the container's labels are not JSON: 503, and it is left alone",
          status == 503 and answer.get("reason") == "docker_unavailable"
          and docker.containers["some-run"] == "running", f"-> {status} {answer}")
    check("a run that went well keeps its result when the labels are not JSON afterwards",
          ran == 200 and result.get("verdict") == "OK" and bool(result.get("cleanup_error")),
          f"-> {ran} {result}")

    docker = FakeDocker()
    docker.down = True
    server, url = serve(docker_runtime(docker))
    try:
        client(url).cancel("some-run")
        why = ""
    except providers.ProviderOperationFailure as exc:
        why = str(exc)
    finally:
        server.shutdown()
        server.server_close()
    check("the client says that the service could not use Docker",
          "could not use Docker" in why, f"-> {why!r}")

    for state in ("created", "exited"):
        docker = GoneMeanwhile()
        docker.containers["some-run"] = state
        server, url = serve(docker_runtime(docker))
        try:
            status, answer = _ask(url, "/v1/runs/some-run/cancel")
        finally:
            server.shutdown()
            server.server_close()
        check(f"cancel of a {state} container that is removed meanwhile: there is no such run",
              status == 404 and answer.get("reason") == "no_such_run", f"-> {status} {answer}")

    docker = FakeDocker()
    docker.containers["some-run"] = "foreign"
    server, url = serve(docker_runtime(docker))
    try:
        status, answer = _ask(url, "/v1/runs/some-run/cancel")
    finally:
        server.shutdown()
        server.server_close()
    check("a container that is not ours is still refused with 409",
          status == 409 and "ownership" in str(answer), f"-> {status} {answer}")


def becomes_ready(service: StrictService, limit: float = 20) -> bool:
    """Recovery goes on beside the requests, so this asks until it is done."""
    until = time.monotonic() + limit
    while time.monotonic() < until:
        if service.dispatch("GET", "/v1/health", {"Authorization": f"Bearer {TOKEN}"}, b"")[1]["ready"]:
            return True
        time.sleep(0.02)
    return False


def test_leftovers_are_looked_for_once_docker_is_back() -> None:
    class Listing(FakeDocker):
        def __init__(self) -> None:
            super().__init__()
            self.looked = 0

        def __call__(self, argv, **kwargs):
            if argv[1] == "ps" and not self.down:
                self.looked += 1
                return subprocess.CompletedProcess(
                    argv, 0, "\n".join(f"codecalc-{r}" for r in self.containers), "")
            if argv[1] == "ps":
                return subprocess.CompletedProcess(argv, 1, "", "Cannot connect")
            return super().__call__(argv, **kwargs)

    headers = {"Authorization": f"Bearer {TOKEN}"}
    body = json.dumps({"language": "python3", "code": "x"}).encode()
    docker = Listing()
    docker.containers["from-before"], docker.down = "running", True
    service = StrictService(token=TOKEN, runtime=docker_runtime(docker))
    said = io.StringIO()
    with contextlib.redirect_stderr(said):
        service.recover_orphans()
        down = service.dispatch("GET", "/v1/health", headers, b"")[1]
        refused, _ = service.dispatch("POST", "/v1/runs/early/execute", headers, body)
        docker.down = False
        is_ready = becomes_ready(service)
        status, _ = service.dispatch("POST", "/v1/runs/new/execute", headers, body)
        service.dispatch("GET", "/v1/health", headers, b"")
        service.close()
    check("while Docker is down: not ready, and a run gets 503",
          down["ready"] is False and refused == 503, f"-> {down} {refused}")
    check("once Docker is back the leftovers go before the first run, and once",
          is_ready and status == 200 and "from-before" not in docker.containers
          and docker.looked == 1 and docker.ran == ["new"],
          f"-> {is_ready} {status} {docker.containers} looked {docker.looked} times")
    check("stderr says both", "skipped" in said.getvalue()
          and "recovered 1" in said.getvalue(), f"-> {said.getvalue()!r}")


def test_a_slow_recovery_holds_up_no_request() -> None:
    """The client gives health 10 seconds. However long the leftovers take, it
    has its answer at once, and nothing starts behind its back."""
    class Slow(FakeDocker):
        def __init__(self) -> None:
            super().__init__()
            self.sweeps, self.at_once, self.most = 0, 0, 0
            self.reached, self.go_on = threading.Event(), threading.Event()
            self.containers.update({"old-1": "running", "old-2": "running"})

        def __call__(self, argv, **kwargs):
            if argv[1] == "ps" and not self.down:
                self.sweeps += 1
                return subprocess.CompletedProcess(
                    argv, 0, "\n".join(f"codecalc-{r}" for r in self.containers), "")
            if argv[-1].startswith("codecalc-old-") and not self.down:
                self.at_once += 1
                self.most = max(self.most, self.at_once)
                self.reached.set()
                self.go_on.wait(60)
                self.at_once -= 1
            return super().__call__(argv, **kwargs)

    for ending in ("the leftovers go", "the service stops"):
        docker = Slow()
        docker.down = True
        server, url = serve(docker_runtime(docker))
        remote = client(url)
        with contextlib.redirect_stderr(io.StringIO()):
            server.service.recover_orphans()
            docker.down = False
            swept = docker.reached.wait(20)
            began = time.monotonic()
            health = [remote.health() for _ in range(3)]
            ran = remote.execute(providers.ComputationSpec("python3", "print(1)"))
            status, answer = _ask(url, "/v1/runs/direct/execute",
                                  body={"language": "python3", "code": "x"})
            took = time.monotonic() - began
            check(f"{ending}: during a slow recovery health and runs are answered at once",
                  swept and took < 5 and not any(h["ready"] for h in health)
                  and not any("health check failed" in h["error"] for h in health)
                  and ran.get("ok") is False and status == 503
                  and "earlier service" in answer.get("error", ""),
                  f"-> {took:.1f}s {health[0]} {ran.get('error')} {status} {answer}")
            check(f"{ending}: one recovery at a time, and no run started",
                  docker.sweeps == 1 and docker.most == 1 and not docker.ran,
                  f"-> {docker.sweeps} {docker.most} {docker.ran}")
            thread = server.service._recovery_thread
            if ending == "the leftovers go":
                docker.go_on.set()
                is_ready = becomes_ready(server.service)
                result = remote.execute(providers.ComputationSpec("python3", "print(1)"))
                check("then the service is ready, and the run goes through",
                      is_ready and result.get("ok") is True and len(docker.ran) == 1
                      and not any(c.startswith("old-") for c in docker.containers),
                      f"-> {is_ready} {result} {docker.containers}")
                server.shutdown()
                server.server_close()
            else:
                server.shutdown()
                began = time.monotonic()
                server.server_close()
                took = time.monotonic() - began
                docker.go_on.set()
                thread.join(20)
                check("a stop does not wait for a slow Docker for long", took < 10, f"-> {took:.1f}s")
                check("and nothing is removed after it, not even the container it was asking about",
                      set(docker.containers) == {"old-1", "old-2"}, f"-> {docker.containers}")
            thread.join(20)
            check(f"{ending}: no recovery thread is left", not thread.is_alive())


def test_leftovers_stay_owed_until_docker_has_answered_for_each() -> None:
    class Sweep(FakeDocker):
        """Goes down after `answers` calls; `hung` never gets an answer."""

        def __init__(self, answers: int | None = None, hung: str | None = None) -> None:
            super().__init__()
            self.answers, self.hung = answers, hung
            self.containers.update({"old-1": "running", "old-2": "running"})

        def __call__(self, argv, **kwargs):
            if self.answers is not None:
                self.down = self.answers <= 0
                self.answers -= 1
            if self.hung is not None and argv[-1] == f"codecalc-{self.hung}":
                raise subprocess.TimeoutExpired(argv, 10)
            if argv[1] == "ps" and not self.down:
                return subprocess.CompletedProcess(
                    argv, 0, "\n".join(f"codecalc-{r}" for r in self.containers), "")
            return super().__call__(argv, **kwargs)

    headers = {"Authorization": f"Bearer {TOKEN}"}
    body = json.dumps({"language": "python3", "code": "x"}).encode()

    # ps, then inspect and rm for each of the two.
    for answers in range(1, 5):
        docker = Sweep(answers)
        service = StrictService(token=TOKEN, runtime=docker_runtime(docker))
        said = io.StringIO()
        with contextlib.redirect_stderr(said):
            service.recover_orphans()
            left = set(docker.containers)
            docker.answers, docker.down = None, False
            becomes_ready(service)
            status, _ = service.dispatch("POST", "/v1/runs/new/execute", headers, body)
            service.close()
        check(f"Docker gone after {answers} calls: the rest goes before the first run",
              bool(left) and status == 200 and not docker.containers
              and "skipped" in said.getvalue(), f"-> {left} {status} {docker.containers}")

    # What one container is like must not keep the service from working.
    for what, docker, left in (("cannot be removed", Sweep(), {"old-1", "old-2"}),
                               ("never gets an answer", Sweep(hung="old-1"), {"old-1"})):
        docker.stuck = docker.hung is None
        service = StrictService(token=TOKEN, runtime=docker_runtime(docker))
        said = io.StringIO()
        with contextlib.redirect_stderr(said):
            service.recover_orphans()
            is_ready = becomes_ready(service)
            service.close()
        check(f"a container that {what}: it is named, and the service is ready",
              is_ready and set(docker.containers) == left
              and all(said.getvalue().count(f"orphaned strict container codecalc-{r}:") == 1 for r in left),
              f"-> {is_ready} {docker.containers} {said.getvalue()!r}")


def test_a_whole_strict_call_fits_the_tools_time_limit() -> None:
    from codecalc import mcp_middleware
    waits: dict[str, float] = {}

    class Supervisor(run_supervisor.RunSupervisor):
        def wait(self, run_id, *, timeout=None, queue_timeout=None):
            waits.update(run=timeout, queue=queue_timeout)
            return {"ok": True, "verdict": "OK", "stdout": "", "unenforced": []}

    class Quick(providers.RemoteStrictExecutionProvider):
        def execute_managed(self, run_id, spec):
            return {"ok": True}

        def cleanup(self, run_id):
            return None

    provider = Quick(client_platform="macos", base_url="https://strict.example",
                     authorization=f"Bearer {TOKEN}", transport=lambda *_a: {})
    registry = providers.ProviderRegistry(default_provider_id=provider.provider_id)
    registry.register(provider)
    with run_state_dir("codecalc-strict-total-") as root:
        service = execution_service.ExecutionService(
            registry, supervisor=Supervisor(registry, state_dir=Path(root)))
        for timeout in (1, 10, 120, 300, 600):
            service.execute(providers.ComputationSpec("python3", "x", timeout=timeout))
            total = waits["queue"] + waits["run"] + providers._CLEANUP_TIMEOUT_S
            check(f"timeout {timeout}: waiting, running and clean-up fit in the tool's limit",
                  waits["queue"] > 0 and total < mcp_middleware.DEFAULT_TIMEOUT_SECONDS,
                  f"-> {waits} {total}")


def test_waiting_for_a_worker_does_not_use_up_the_runs_time() -> None:
    release = threading.Event()

    class Slow(providers.RemoteStrictExecutionProvider):
        def execute_managed(self, run_id, spec):
            if spec.code == "first":
                release.wait(30)
            return {"ok": True, "verdict": "OK", "stdout": spec.code, "unenforced": []}

        def cleanup(self, run_id):
            return None

    provider = Slow(client_platform="macos", base_url="https://strict.example",
                    authorization=f"Bearer {TOKEN}", transport=lambda *_a: {})
    registry = providers.ProviderRegistry(default_provider_id=provider.provider_id)
    registry.register(provider)
    saved = providers.MANAGED_RUN_OVERHEAD_S
    providers.MANAGED_RUN_OVERHEAD_S = 0
    try:
        with run_state_dir("codecalc-strict-queue-") as root:
            supervisor = run_supervisor.RunSupervisor(registry, state_dir=Path(root), workers=1)
            service = execution_service.ExecutionService(registry, supervisor=supervisor)
            first = supervisor.start(providers.ComputationSpec("python3", "first", timeout=30))
            threading.Timer(2.5, release.set).start()
            try:
                result = service.execute(providers.ComputationSpec("python3", "second", timeout=1))
            except TimeoutError as exc:
                result = {"raised": repr(exc)}
            release.set()
            supervisor.wait(first.run_id, timeout=30)
    finally:
        providers.MANAGED_RUN_OVERHEAD_S = saved
        release.set()
    check("a run that had to wait for a worker keeps its result",
          result.get("stdout") == "second", f"-> {result}")


def _runsc_registered() -> bool:
    try:
        proc = subprocess.run(["docker", "info", "--format", "{{json .Runtimes}}"],
                              capture_output=True, text=True, timeout=15, check=False)
    except (OSError, subprocess.SubprocessError):
        return False
    if proc.returncode != 0:
        return False
    try:
        return "runsc" in (json.loads(proc.stdout) or {})
    except json.JSONDecodeError:
        return False


def _container_runtime(run_id: str) -> str | None:
    proc = subprocess.run(
        ["docker", "inspect", "--format", "{{.HostConfig.Runtime}}",
         f"codecalc-{run_id}"],
        capture_output=True, text=True, timeout=10, check=False)
    return (proc.stdout or "").strip() or None if proc.returncode == 0 else None


def test_real_runsc_end_to_end() -> None:
    if not _runsc_registered():
        print("SKIP real-runsc end-to-end — the 'runsc' runtime is not registered "
              "with Docker (expected off Cave / a gVisor host); the protocol and "
              "auth planes above cover everything that does not need real gVisor")
        return
    if published_strict_image() is None:
        print("SKIP real-runsc end-to-end — no published, digest-pinned strict "
              "image is resolvable (docker/executor-image.lock)")
        return

    from codecalc.strict_runtime import DockerGVisorRuntime, strict_execution_config
    runtime = DockerGVisorRuntime(strict_execution_config())
    service = StrictService(token=TOKEN, runtime=runtime)
    server = StrictHTTPServer(("127.0.0.1", 0), service)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        remote = client(url)
        check("real health is ready under runsc", remote.health()["ready"] is True)

        run_id = "e2e-" + uuid.uuid4().hex
        result = remote.execute_managed(
            run_id, providers.ComputationSpec("python3", "print(42)", timeout=30))
        check("real gVisor run returns the payload output",
              "42" in result.get("stdout", "") and result.get("verdict") == "OK")
        check("real run carries a verified strict receipt",
              result["strict_receipt"]["verified"] is True)
        remote.cleanup(run_id)

        # Prove the runtime is GENUINELY runsc, out of band: start a long run in a
        # thread and read docker's own record of the container's runtime.
        sleep_id = "e2e-" + uuid.uuid4().hex
        errors: list[str] = []

        def _run_sleep() -> None:
            try:
                remote.execute_managed(sleep_id, providers.ComputationSpec(
                    "python3", "import time; time.sleep(20)", timeout=25))
            except Exception as exc:
                errors.append(str(exc))

        worker = threading.Thread(target=_run_sleep, daemon=True)
        worker.start()
        observed = None
        for _ in range(80):
            observed = _container_runtime(sleep_id)
            if observed is not None:
                break
            time.sleep(0.25)
        check("the live container genuinely ran under runsc (docker inspect)",
              observed == "runsc", f"observed={observed!r}")
        remote.cancel(sleep_id)
        worker.join(timeout=15)
        remote.cleanup(sleep_id)
        check("cancel killed the live run", not worker.is_alive())

        # A fork bomb is CONTAINED: the pids limit holds and the call returns
        # rather than taking the host down.
        bomb_id = "e2e-" + uuid.uuid4().hex
        bomb = ("import os\nwhile True:\n"
                "    try:\n        os.fork()\n    except Exception:\n        pass\n")
        started = time.time()
        try:
            remote.execute_managed(bomb_id, providers.ComputationSpec(
                "python3", bomb, timeout=15))
        except Exception:
            # Fork-bomb run may raise or abort under sandbox limits; elapsed time and cleanup assert containment.
            pass
        remote.cleanup(bomb_id)
        check("a fork bomb is contained (the call returned, host unaffected)",
              time.time() - started < 40)
    finally:
        server.shutdown()
        server.server_close()


if __name__ == "__main__":
    test_full_client_flow_against_inprocess_service()
    test_cleanup_is_idempotent()
    test_a_run_that_is_gone_is_recovered()
    test_a_run_declared_over_does_not_start_afterwards()
    test_a_run_without_its_container_yet_is_not_reported_deleted()
    test_a_token_inside_a_protocol_word_does_not_change_it()
    test_a_cancel_before_the_run_arrives_is_not_reported_as_done()
    test_a_failed_removal_is_reported()
    test_a_later_removal_clears_the_cleanup_error()
    test_bearer_auth_is_required()
    test_broken_health_makes_client_refuse_before_payload()
    test_oversized_content_length_rejected_before_read_and_before_auth()
    test_stalled_body_read_is_bounded_by_a_deadline()
    test_run_registry_does_not_grow_without_bound()
    test_concurrent_run_cap_returns_429()
    test_unencodable_text_is_refused_before_a_run_starts()
    test_non_strict_runtime_exception_releases_the_concurrency_slot()
    test_timeout_above_ceiling_is_clamped()
    test_max_cpu_is_forwarded_and_clamped()
    test_empty_controls_receipt_yields_empty_enforcement()
    test_empty_controls_fails_client_attestation()
    test_unavailable_runtime_reports_not_ready()
    test_service_never_leaks_the_credential()
    test_missing_authorization_never_reaches_the_runtime()
    test_serve_strict_refuses_without_a_token()
    test_the_client_waits_as_long_as_the_service_may_take()
    test_serve_strict_starts_without_docker()
    test_cancel_without_docker_is_a_clear_503()
    test_cancel_while_the_daemon_is_down_is_a_503()
    test_leftovers_are_looked_for_once_docker_is_back()
    test_a_slow_recovery_holds_up_no_request()
    test_leftovers_stay_owed_until_docker_has_answered_for_each()
    test_a_whole_strict_call_fits_the_tools_time_limit()
    test_waiting_for_a_worker_does_not_use_up_the_runs_time()
    test_real_runsc_end_to_end()
    sys.exit(1 if FAILS else 0)
