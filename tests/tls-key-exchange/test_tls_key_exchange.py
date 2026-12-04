#!/usr/bin/env python3
"""Runs the script of tls-key-exchange.yml against local TLS servers: one that accepts X25519MLKEM768
and X25519, one that accepts only X25519, one that speaks only TLS 1.2, and a port nobody listens
on. Nothing leaves the machine.

Usage: test_tls_key_exchange.py [WORKFLOW]   (default: .github/workflows/tls-key-exchange.yml)

Needs yq (mikefarah) and OpenSSL 3.5 or newer on PATH.
"""
import os
import pathlib
import socket
import subprocess
import sys
import tempfile
import time

HERE = pathlib.Path(__file__).resolve().parent
WORKFLOW = HERE.parents[1] / ".github" / "workflows" / "tls-key-exchange.yml"
STEP = "Read the negotiated groups"
PATH = "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin"
GROUP = "X25519MLKEM768"

# A stand-in for openssl that answers `version` and does nothing else, as a broken install would.
FAKE_OPENSSL = """\
#!/bin/sh
[ "$1" = version ] && echo "OpenSSL 0.0.0 (stand-in)"
exit 0
"""

SCENARIOS = []


def scenario(fn):
    SCENARIOS.append(fn)
    return fn


def extract(workflow, dest):
    """Writes the run script of the step named STEP to dest."""
    script = subprocess.run(["yq", "-r", f'.jobs.check.steps[] | select(.name == "{STEP}") | .run', str(workflow)],
                            check=True, capture_output=True, text=True, env={"PATH": PATH}).stdout
    if len(script.strip()) < 100:
        sys.exit(f"No script found in the step named {STEP!r} of {workflow}")
    dest.write_text(script)
    return dest


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class Servers:
    """Local TLS servers for the scenarios, stopped together."""

    def __init__(self, workdir):
        self.workdir = workdir
        self.procs = []
        for kind, opts in (("ec", ["-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:P-256"]),
                           ("rsa", ["-newkey", "rsa:2048"])):
            subprocess.run(["openssl", "req", "-x509", *opts, "-nodes", "-days", "1", "-subj", "/CN=localhost",
                            "-keyout", f"{workdir}/{kind}-key.pem", "-out", f"{workdir}/{kind}-cert.pem"],
                           check=True, capture_output=True, env={"PATH": PATH})

    def start(self, kind, *args):
        port = free_port()
        proc = subprocess.Popen(["openssl", "s_server", "-accept", f"127.0.0.1:{port}", "-www",
                                 "-key", f"{self.workdir}/{kind}-key.pem", "-cert", f"{self.workdir}/{kind}-cert.pem",
                                 *args],
                                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                env={"PATH": PATH})
        self.procs.append(proc)
        for _ in range(100):
            if proc.poll() is not None:
                sys.exit(f"The test server {args} exited at once: is OpenSSL on PATH 3.5 or newer?")
            try:
                socket.create_connection(("127.0.0.1", port), timeout=1).close()
                return port
            except OSError:
                time.sleep(0.1)
        sys.exit(f"The test server {args} never listened")

    def stop(self):
        for proc in self.procs:
            proc.kill()
            proc.wait()


class Context:
    def __init__(self, script, workdir, servers):
        self.script = script
        self.workdir = workdir
        self.pq = servers.start("ec", "-tls1_3", "-groups", f"{GROUP}:X25519")
        self.classic = servers.start("ec", "-tls1_3", "-groups", "X25519")
        # RSA, because a TLS 1.2 ECDSA certificate needs its curve among the client's groups.
        self.tls12 = servers.start("rsa", "-tls1_2")
        self.closed = free_port()

    def run(self, hosts="", notice="", group=GROUP, path=PATH):
        summary = pathlib.Path(self.workdir) / "summary.md"
        summary.write_text("")
        r = subprocess.run([sys.executable, "-I", str(self.script)], capture_output=True, text=True, timeout=300,
                           env={"PATH": path, "HOSTS": hosts, "NOTICE_HOSTS": notice, "GROUP": group,
                                "GITHUB_STEP_SUMMARY": str(summary)})
        return r.returncode, r.stdout + r.stderr, summary.read_text()


def expect(cond, what, out):
    if not cond:
        raise AssertionError(f"{what}\n--- output ---\n{out}")


def controls_ran(out):
    return (f"server offers {GROUP}:X25519" in out and f"read {GROUP} over TLSv1.3, want {GROUP}" in out
            and "read X25519 over TLSv1.3, want X25519" in out)


@scenario
def hosts_that_negotiate_the_group_pass(c):
    code, out, summary = c.run(hosts=f"localhost:{c.pq}\n  LOCALHOST:{c.pq} ")
    expect(code == 0, "exit 0", out)
    expect(controls_ran(out), "both controls ran and passed", out)
    expect(f"All 2 host(s) negotiated {GROUP}." in out, "both hosts counted", out)
    expect("::error" not in out, "no error", out)
    expect(f"| localhost:{c.pq} | ok | TLSv1.3 | {GROUP} |" in summary, "the summary row", summary)


@scenario
def a_host_that_answers_classically_fails(c):
    code, out, _ = c.run(hosts=f"localhost:{c.pq} localhost:{c.classic}")
    expect(code == 1, "exit 1", out)
    expect(f"::error title=Key exchange::localhost:{c.classic} negotiated X25519 over TLSv1.3, not {GROUP}." in out,
           "an error that names the host and what it negotiated", out)
    expect(out.count("::error") == 1, "only the classical host fails", out)
    expect(f"1 of 2 host(s) did not negotiate {GROUP}." in out, "the count", out)


@scenario
def a_tls_1_2_host_fails(c):
    code, out, _ = c.run(hosts=f"localhost:{c.tls12}")
    expect(code == 1, "exit 1", out)
    expect(f"::error title=Key exchange::localhost:{c.tls12} negotiated X25519 over TLSv1.2, not {GROUP}." in out,
           "an error that says TLS 1.2", out)


@scenario
def a_host_with_no_handshake_fails_after_three_attempts(c):
    code, out, _ = c.run(hosts=f"localhost:{c.closed}")
    expect(code == 1, "exit 1", out)
    expect(f"::error title=Key exchange::localhost:{c.closed} negotiated no handshake after 3 attempts" in out,
           "an error that says no handshake", out)


@scenario
def notice_hosts_are_reported_and_never_fail(c):
    code, out, summary = c.run(hosts=f"localhost:{c.pq}",
                               notice=f"localhost:{c.classic} localhost:{c.tls12} localhost:{c.closed}")
    expect(code == 0, "exit 0", out)
    expect("::error" not in out, "no error", out)
    expect(f"::notice title=Key exchange::localhost:{c.classic} negotiates X25519 over TLSv1.3, not {GROUP}. "
           "Reported only." in out, "a notice for the classical host", out)
    expect(f"::notice title=Key exchange::localhost:{c.tls12} negotiates X25519 over TLSv1.2" in out,
           "a notice for the TLS 1.2 host", out)
    expect(f"::notice title=Key exchange::localhost:{c.closed}: no handshake after 3 attempts" in out,
           "a notice for the closed port", out)
    expect(f"| localhost:{c.classic} | notice | TLSv1.3 | X25519 |" in summary, "the summary row", summary)


@scenario
def a_notice_host_that_negotiates_the_group_says_so(c):
    code, out, _ = c.run(hosts=f"localhost:{c.pq}", notice=f"localhost:{c.pq}")
    expect(code == 0, "exit 0", out)
    expect(f"::notice title=Key exchange::localhost:{c.pq} now negotiates {GROUP}" in out,
           "a notice that it changed", out)


@scenario
def no_hosts_fails(c):
    code, out, _ = c.run(hosts="  \n ", notice=f"localhost:{c.pq}")
    expect(code == 1, "exit 1", out)
    expect("hosts is empty" in out, "says why", out)


@scenario
def a_malformed_host_fails_before_any_handshake(c):
    for spec, why in (("bad;host", "is not a host or host:port"), ("-connect", "is not a host or host:port"),
                      ("localhost:0", "has no valid port"), ("localhost:70000", "has no valid port")):
        code, out, _ = c.run(hosts=f"localhost:{c.pq} {spec}")
        expect(code == 1, f"exit 1 for {spec}", out)
        expect(why in out, f"says why for {spec}", out)
        expect("control" not in out, f"no handshake for {spec}", out)


@scenario
def a_malformed_group_fails(c):
    code, out, _ = c.run(hosts=f"localhost:{c.pq}", group="X25519MLKEM768:secp256r1")
    expect(code == 1, "exit 1", out)
    expect("is not a group name" in out, "says why", out)


@scenario
def a_broken_openssl_fails_the_controls(c):
    fake = pathlib.Path(c.workdir) / "fake-bin"
    fake.mkdir(exist_ok=True)
    (fake / "openssl").write_text(FAKE_OPENSSL)
    (fake / "openssl").chmod(0o755)
    code, out, _ = c.run(hosts=f"localhost:{c.pq}", path=f"{fake}:{PATH}")
    expect(code == 1, "exit 1", out)
    expect("::error title=Key exchange::The check is broken, so nothing was checked" in out, "says it is broken", out)
    expect(f"localhost:{c.pq}" not in out.split("broken", 1)[0], "no host was read", out)


@scenario
def a_group_the_hosts_do_not_offer_fails_them(c):
    # The controls offer whatever group is asked for, so they pass; the hosts here do not offer it.
    code, out, _ = c.run(hosts=f"localhost:{c.pq}", group="SecP256r1MLKEM768")
    expect(code == 1, "exit 1", out)
    expect("read SecP256r1MLKEM768 over TLSv1.3, want SecP256r1MLKEM768" in out, "the controls used the group", out)
    expect(f"::error title=Key exchange::localhost:{c.pq} negotiated X25519 over TLSv1.3, not SecP256r1MLKEM768."
           in out, "the host fails", out)


def main():
    workflow = pathlib.Path(sys.argv[1]).resolve() if len(sys.argv) > 1 else WORKFLOW
    version = subprocess.run(["openssl", "version"], capture_output=True, text=True, env={"PATH": PATH}).stdout.strip()
    print(f"{version}, workflow {workflow}")
    failed = 0
    with tempfile.TemporaryDirectory() as workdir:
        script = extract(workflow, pathlib.Path(workdir) / "check.py")
        servers = Servers(workdir)
        try:
            ctx = Context(script, workdir, servers)
            for fn in SCENARIOS:
                started = time.monotonic()
                try:
                    fn(ctx)
                    print(f"PASS {fn.__name__} ({time.monotonic() - started:.1f}s)")
                except AssertionError as e:
                    failed += 1
                    print(f"FAIL {fn.__name__}: {e}")
        finally:
            servers.stop()
    print(f"{len(SCENARIOS) - failed} of {len(SCENARIOS)} scenarios passed.")
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
