"""Mutation testing for one src module — `just mutate <path> [pytest args...]`.

Runs cosmic-ray against a module: each mutant is applied in a worker's private copy
of the working tree and the module's tests run against it, so a mutant the tests
still pass on (a survivor) names behaviour no test pins. The checkout is never
modified. The tests are the module's mirror, tests/<same dir>/test_<stem>.py; extra
arguments are appended to that pytest command to widen it. Results, with each
survivor's diff, land in mutants/<module>/. See .claude/rules/testing.md.
"""

import json
import os
import shlex
import shutil
import signal
import socket
import sqlite3
import subprocess
import sys
import tempfile
import textwrap
import time
from contextlib import closing
from pathlib import Path
from types import FrameType
from typing import Final

ROOT: Final = Path(__file__).resolve().parent.parent
# The venv's own bin/: the recipe runs this file with the venv's python, and
# resolving the symlink would land on the base interpreter's bin/ instead.
VENV_BIN: Final = Path(sys.executable).parent
COSMIC_RAY: Final = VENV_BIN / "cosmic-ray"
CR_REPORT: Final = VENV_BIN / "cr-report"
PYTEST: Final = VENV_BIN / "pytest"

WORKERS_ENV: Final = "MUTATE_WORKERS"
READY_TIMEOUT_SECS: Final = 60.0
PROGRESS_EVERY_SECS: Final = 15.0


def default_workers() -> int:
    """Two thirds of the cores: each worker runs one serial pytest at a time, and
    the rest keep the machine usable. 12 on an 18-core Mac, where guild_queue.py's
    807 mutants took 177 s."""
    return max(1, (os.process_cpu_count() or 1) * 2 // 3)


def mutant_timeout(baseline_secs: float) -> float:
    """Per-mutant limit: ten unmutated runs, never under 30 s. The baseline runs
    alone and the mutants on most cores at once, so a correct run takes longer; the
    limit is for a mutant that deletes an `asyncio.timeout()` guard and hangs."""
    return round(max(30.0, 10 * baseline_secs), 1)


def mirrored_tests(module: Path) -> Path:
    """tests/<same dir under src>/test_<stem>.py for a repo-relative src module."""
    inner = module.relative_to("src")
    return Path("tests", *inner.parent.parts, f"test_{inner.stem}.py")


def run_name(module: Path) -> str:
    """The run's directory under mutants/: `guild_queue`, `commands.play`."""
    return ".".join(module.relative_to("src").with_suffix("").parts)


def command_for(tests: Path, extra: list[str]) -> str:
    """Serial and uncovered: parallelism comes from the workers, and -x ends a
    run at the first failing test, which is all a kill needs."""
    argv = [str(PYTEST), "-q", "--no-cov", "-p", "no:cacheprovider", "-x"]
    return shlex.join([*argv, str(tests), *extra])


def config_toml(module: Path, command: str, timeout: float, ports: list[int]) -> str:
    """cosmic-ray reads only its own TOML file, and the module changes per run.
    JSON string escapes are valid TOML basic strings."""
    urls = ", ".join(json.dumps(f"http://127.0.0.1:{p}") for p in ports)
    return (
        "[cosmic-ray]\n"
        f"module-path = {json.dumps(module.as_posix())}\n"
        f"timeout = {timeout}\n"
        "excluded-modules = []\n"
        f"test-command = {json.dumps(command)}\n\n"
        '[cosmic-ray.distributor]\nname = "http"\n\n'
        f"[cosmic-ray.distributor.http]\nworker-urls = [{urls}]\n"
    )


def tree_files() -> list[str]:
    """The working tree as it stands: tracked files plus untracked ones git does
    not ignore, so uncommitted edits are what gets mutated and tested."""
    out = subprocess.run(
        ["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard"],
        cwd=ROOT,
        capture_output=True,
        check=True,
    ).stdout
    names = out.decode().split("\0")
    return [n for n in names if n and os.path.lexists(ROOT / n)]


def copy_tree(files: list[str], dest: Path) -> None:
    for name in files:
        target = dest / name
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(ROOT / name, target, follow_symlinks=False)


def free_ports(count: int) -> list[int]:
    """Distinct loopback ports, held open together so none is handed out twice."""
    socks = [socket.socket(socket.AF_INET, socket.SOCK_STREAM) for _ in range(count)]
    try:
        for s in socks:
            s.bind(("127.0.0.1", 0))
        return [s.getsockname()[1] for s in socks]
    finally:
        for s in socks:
            s.close()


def copy_env(copy: Path) -> dict[str, str]:
    """PYTHONPATH pins `import src` to the copy: the venv's editable install
    points at the checkout, which would otherwise test the unmutated code."""
    return {**os.environ, "PYTHONPATH": str(copy), "PYTHONDONTWRITEBYTECODE": "1"}


def descendants(roots: set[int]) -> set[int]:
    """Empty when `ps` fails, so the caller's teardown still reaches the workers."""
    try:
        out = subprocess.run(
            ["ps", "-A", "-o", "pid=,ppid="],
            capture_output=True,
            text=True,
            check=True,
            timeout=10,
        ).stdout
        pairs = [
            tuple(int(field) for field in line.split()) for line in out.splitlines()
        ]
    except OSError, subprocess.SubprocessError, ValueError:
        return set()
    children: dict[int, list[int]] = {}
    for pid, ppid in pairs:
        children.setdefault(ppid, []).append(pid)
    found: set[int] = set()
    stack = list(roots)
    while stack:
        for child in children.get(stack.pop(), ()):
            if child not in found:
                found.add(child)
                stack.append(child)
    return found


def processes_under(root: Path) -> set[int]:
    """This user's processes whose working directory is inside `root`: every test
    run a worker started there, including those a crashed worker left behind. Empty
    when `lsof` is missing or fails."""
    try:
        out = subprocess.run(
            ["lsof", "-a", "-d", "cwd", "-u", str(os.getuid()), "-Fn", "-w"],
            capture_output=True,
            text=True,
            timeout=10,
        ).stdout
    except OSError, subprocess.SubprocessError:
        return set()
    prefix = str(root.resolve())
    found: set[int] = set()
    pid = 0
    for line in out.splitlines():
        if line.startswith("p") and line[1:].isdigit():
            pid = int(line[1:])
        elif line.startswith("n") and (
            line[1:] == prefix or line[1:].startswith(prefix + os.sep)
        ):
            found.add(pid)
    return found - {0, os.getpid()}


def signal_group(pgid: int, sig: signal.Signals) -> None:
    try:
        os.killpg(pgid, sig)
    except ProcessLookupError, PermissionError:
        pass


def alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


class Workers:
    """cosmic-ray http workers, one per copy, each leading its own process group."""

    def __init__(self, log_dir: Path) -> None:
        self.log_dir = log_dir
        self.procs: list[subprocess.Popen[bytes]] = []
        self.ports: list[int] = []

    def start(self, copies: list[Path]) -> None:
        self.ports = free_ports(len(copies))
        self.log_dir.mkdir(parents=True, exist_ok=True)
        for i, (copy, port) in enumerate(zip(copies, self.ports, strict=True)):
            argv = [str(COSMIC_RAY), "--verbosity", "WARNING", "http-worker"]
            argv += ["--port", str(port), "--host", "127.0.0.1"]
            with (self.log_dir / f"w{i}.log").open("wb") as log:
                self.procs.append(
                    subprocess.Popen(
                        argv,
                        cwd=copy,
                        env=copy_env(copy),
                        stdin=subprocess.DEVNULL,
                        stdout=log,
                        stderr=subprocess.STDOUT,
                        start_new_session=True,
                    )
                )

    def wait_ready(self) -> None:
        deadline = time.monotonic() + READY_TIMEOUT_SECS
        pending = set(range(len(self.procs)))
        while pending:
            for i in sorted(pending):
                if self.procs[i].poll() is not None:
                    raise RuntimeError(
                        f"worker {i} exited ({self.procs[i].returncode}); "
                        f"see {self.log_dir / f'w{i}.log'}"
                    )
                try:
                    socket.create_connection(("127.0.0.1", self.ports[i]), 0.2).close()
                    pending.discard(i)
                except OSError:
                    pass
            if pending and time.monotonic() > deadline:
                raise RuntimeError(f"{len(pending)} worker(s) not listening after 60 s")
            if pending:
                time.sleep(0.2)

    def stop(self, root: Path) -> int:
        """Stop every worker and the test runs started in `root`; return how many
        are left.

        cosmic-ray starts each test run in its own session, so killing a worker's
        group misses it: runs are found as the workers' descendants and by working
        directory. The workers are frozen first so none starts another run."""
        pids = {p.pid for p in self.procs if p.poll() is None}
        for pid in pids:
            signal_group(pid, signal.SIGSTOP)
        runs: set[int] = set()
        try:
            runs = (descendants(pids) | processes_under(root)) - pids
            for pid in runs:
                try:
                    signal_group(os.getpgid(pid), signal.SIGKILL)
                except ProcessLookupError:
                    pass
        finally:
            for pid in pids:
                signal_group(pid, signal.SIGTERM)
                signal_group(pid, signal.SIGCONT)
            deadline = time.monotonic() + 3
            for proc in self.procs:
                try:
                    proc.wait(timeout=max(0.0, deadline - time.monotonic()))
                except subprocess.TimeoutExpired:
                    signal_group(proc.pid, signal.SIGKILL)
                    proc.wait()
        return sum(alive(pid) for pid in pids | runs)


def read_session(session: Path) -> closing[sqlite3.Connection]:
    """Read-only, so polling it never contends with cosmic-ray's writes."""
    return closing(sqlite3.connect(f"file:{session}?mode=ro", uri=True))


def tally(session: Path) -> dict[str, int]:
    with read_session(session) as db:
        total = db.execute("select count(*) from work_items").fetchone()[0]
        rows = db.execute(
            "select test_outcome, worker_outcome, output = 'timeout', count(*)"
            " from work_results group by 1, 2, 3"
        ).fetchall()
    counts = dict.fromkeys(
        ("killed", "timed out", "survived", "incompetent", "worker errors"), 0
    )
    done = 0
    for test_outcome, worker_outcome, timed_out, n in rows:
        done += n
        if worker_outcome != "NORMAL":
            counts["worker errors"] += n
        elif test_outcome == "KILLED":
            counts["timed out" if timed_out else "killed"] += n
        elif test_outcome == "SURVIVED":
            counts["survived"] += n
        else:
            counts["incompetent"] += n
    return {"mutants": total, "done": done, **counts}


OUTCOME_WHERE: Final = {
    "survived": "r.test_outcome = 'SURVIVED'",
    "timed out": "r.test_outcome = 'KILLED' and r.output = 'timeout'",
}


def outcome_lines(session: Path, outcome: str) -> str:
    """`182 194x7 199`: each source line with a mutant of this outcome, and how
    many there are on it."""
    with read_session(session) as db:
        rows = db.execute(
            "select m.start_pos_row, count(*) from mutation_specs m"
            f" join work_results r using (job_id) where {OUTCOME_WHERE[outcome]}"
            " group by 1 order by 1"
        ).fetchall()
    return " ".join(f"{line}x{n}" if n > 1 else str(line) for line, n in rows)


def run_logged(
    argv: list[str], log: Path, cwd: Path = ROOT, env: dict[str, str] | None = None
) -> int:
    with log.open("wb") as out:
        return subprocess.run(
            argv, cwd=cwd, env=env, stdout=out, stderr=subprocess.STDOUT
        ).returncode


def raise_interrupt(signum: int, _frame: FrameType | None) -> None:
    raise KeyboardInterrupt(signum)


def fail(message: str) -> int:
    print(f"mutate: {message}", file=sys.stderr)
    return 1


def mutate(module: Path, extra: list[str], workers: int) -> int:
    tests = mirrored_tests(module)
    if not (ROOT / tests).is_file():
        return fail(f"no {tests}, the test file that mirrors {module}")
    out = ROOT / "mutants" / run_name(module)
    shutil.rmtree(out, ignore_errors=True)
    out.mkdir(parents=True)
    config, session = out / "cosmic-ray.toml", out / "session.sqlite"
    command = command_for(tests, extra)
    started = time.monotonic()
    tmp = Path(tempfile.mkdtemp(prefix="mutate-"))
    pool = Workers(out / "workers")
    coordinator: subprocess.Popen[bytes] | None = None
    try:
        files = tree_files()
        copies = [tmp / "w0"]
        copy_tree(files, copies[0])

        began = time.monotonic()
        rc = run_logged(
            shlex.split(command),
            out / "baseline.log",
            cwd=copies[0],
            env=copy_env(copies[0]),
        )
        baseline = time.monotonic() - began
        if rc != 0:
            return fail(
                f"the unmutated tests fail (exit {rc}); see {out / 'baseline.log'}"
            )
        probe = subprocess.run(
            [sys.executable, "-c", "import src; print(src.__file__)"],
            cwd=copies[0],
            env=copy_env(copies[0]),
            capture_output=True,
            text=True,
        ).stdout.strip()
        if not Path(probe).resolve().is_relative_to(copies[0].resolve()):
            return fail(f"`import src` resolves to {probe!r}, not the worker's copy")
        timeout = mutant_timeout(baseline)

        config.write_text(config_toml(module, command, timeout, []))
        rc = run_logged(
            [str(COSMIC_RAY), "init", str(config), str(session)],
            out / "init.log",
            cwd=copies[0],
        )
        if rc != 0:
            return fail(f"cosmic-ray init failed (exit {rc}); see {out / 'init.log'}")
        total = tally(session)["mutants"]
        if total == 0:
            print(f"mutate {module}: no mutants")
            return 0

        count = min(workers, total)
        for i in range(1, count):
            copies.append(tmp / f"w{i}")
            copy_tree(files, copies[i])
        pool.start(copies)
        config.write_text(config_toml(module, command, timeout, pool.ports))
        pool.wait_ready()

        print(
            f"mutate {module}: {total} mutants on {count} workers"
            f" (baseline {baseline:.1f} s, per-mutant limit {timeout:g} s)"
        )
        with (out / "exec.log").open("wb") as log:
            coordinator = subprocess.Popen(
                [str(COSMIC_RAY), "exec", str(config), str(session)],
                stdout=log,
                stderr=subprocess.STDOUT,
            )
            shown = -1
            while coordinator.poll() is None:
                time.sleep(PROGRESS_EVERY_SECS if shown >= 0 else 1.0)
                try:
                    done = tally(session)["done"]
                except sqlite3.OperationalError:
                    continue
                if done != shown:
                    print(f"  {done}/{total}", flush=True)
                    shown = done
        if coordinator.returncode != 0:
            return fail(
                f"cosmic-ray exec failed (exit {coordinator.returncode}); see {out / 'exec.log'}"
            )
    finally:
        signal.signal(signal.SIGINT, signal.SIG_IGN)
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        if coordinator is not None and coordinator.poll() is None:
            coordinator.terminate()
            try:
                coordinator.wait(timeout=5)
            except subprocess.TimeoutExpired:
                coordinator.kill()
                coordinator.wait()
        left = pool.stop(tmp)
        shutil.rmtree(tmp, ignore_errors=True)
        if left:
            print(
                f"mutate: {left} worker or test process(es) still running",
                file=sys.stderr,
            )

    counts = tally(session)
    report = out / "report.txt"
    run_logged(
        [str(CR_REPORT), "--show-diff", "--surviving-only", str(session)], report
    )
    print(f"done in {time.monotonic() - started:.0f} s")
    for key in ("killed", "timed out", "survived", "incompetent"):
        note = "  (counted as killed)" if key == "timed out" else ""
        print(f"  {key:<12}{counts[key]:>5}{note}")
    # Timed-out mutants are listed too: a slow mutant the tests pass on lands there.
    for key, label in (("survived", "survivors"), ("timed out", "timed out")):
        if counts[key]:
            lines = textwrap.fill(
                outcome_lines(session, key),
                width=88,
                initial_indent=f"{label} by line: ",
                subsequent_indent="  ",
            )
            print(lines)
    print(f"report: {report.relative_to(ROOT)} (each survivor's diff)")
    missing = counts["mutants"] - counts["done"]
    if counts["worker errors"] or missing:
        return fail(
            f"{counts['worker errors']} worker error(s), {missing} mutant(s) not run"
        )
    return 0


def main(argv: list[str]) -> int:
    if not argv or argv[0].startswith("-"):
        print(
            "usage: just mutate src/<module>.py [extra pytest args...]", file=sys.stderr
        )
        return 2
    module = Path(os.path.relpath(Path(argv[0]).resolve(), ROOT))
    if (
        module.parts[:1] != ("src",)
        or module.suffix != ".py"
        or not (ROOT / module).is_file()
    ):
        print(f"mutate: {argv[0]} is not a .py file under src/", file=sys.stderr)
        return 2
    workers = os.environ.get(WORKERS_ENV, "")
    if workers and not (workers.isdigit() and int(workers) > 0):
        print(
            f"mutate: {WORKERS_ENV}={workers!r} is not a positive integer",
            file=sys.stderr,
        )
        return 2
    missing = [p.name for p in (COSMIC_RAY, CR_REPORT, PYTEST) if not p.exists()]
    if missing:
        print(
            f"mutate: {', '.join(missing)} not in {VENV_BIN}: run 'just install'",
            file=sys.stderr,
        )
        return 2
    signal.signal(signal.SIGTERM, raise_interrupt)
    try:
        return mutate(module, argv[1:], int(workers) if workers else default_workers())
    except RuntimeError as exc:
        return fail(str(exc))
    except KeyboardInterrupt:
        print("mutate: interrupted; workers stopped", file=sys.stderr)
        return 130


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
