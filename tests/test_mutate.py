"""Tests for scripts/mutate.py — the `just mutate` recipe.

Covers the decisions that go wrong without failing: which tests a module is checked
against, the command and config handed to cosmic-ray, and how a session's outcomes
are counted. Starting and stopping the workers needs cosmic-ray, which no CI job
installs; it is exercised by running the recipe."""

import sqlite3
import tomllib
from contextlib import closing
from pathlib import Path

import pytest

from scripts import mutate


class TestWhatRuns:
    def test_the_mirrored_test_file(self) -> None:
        assert mutate.mirrored_tests(Path("src/guild_queue.py")) == Path(
            "tests/test_guild_queue.py"
        )
        assert mutate.mirrored_tests(Path("src/commands/play.py")) == Path(
            "tests/commands/test_play.py"
        )

    def test_run_directory_names_the_module(self) -> None:
        assert mutate.run_name(Path("src/guild_queue.py")) == "guild_queue"
        assert mutate.run_name(Path("src/commands/play.py")) == "commands.play"

    def test_timeout_is_ten_baselines_with_a_30_second_floor(self) -> None:
        assert mutate.mutant_timeout(2.5) == 30.0
        assert mutate.mutant_timeout(4.2) == 42.0

    def test_extra_arguments_widen_the_mirrored_file(self) -> None:
        command = mutate.command_for(
            Path("tests/test_wire.py"), ["tests/test_guild_state.py", "-k", "a b"]
        )
        argv = command.split(" ", 1)[1]
        assert argv.startswith("-q --no-cov -p no:cacheprovider -x tests/test_wire.py")
        assert argv.endswith("tests/test_guild_state.py -k 'a b'")

    def test_the_copy_imports_its_own_src(self, tmp_path: Path) -> None:
        assert mutate.copy_env(tmp_path)["PYTHONPATH"] == str(tmp_path)


def test_config_round_trips_through_toml() -> None:
    command = mutate.command_for(Path("tests/test_wire.py"), ["-k", 'x"y\\z'])
    config = tomllib.loads(
        mutate.config_toml(Path("src/wire.py"), command, 30.0, [9870, 9871])
    )["cosmic-ray"]
    assert config["module-path"] == "src/wire.py"
    assert config["test-command"] == command
    assert config["timeout"] == 30.0
    assert config["distributor"] == {
        "name": "http",
        "http": {"worker-urls": ["http://127.0.0.1:9870", "http://127.0.0.1:9871"]},
    }


@pytest.fixture
def session(tmp_path: Path) -> Path:
    """The three tables the counts read, with cosmic-ray's enum names."""
    path = tmp_path / "session.sqlite"
    results = [
        ("a", 10, "KILLED", "NORMAL", "1 failed"),
        ("b", 12, "KILLED", "NORMAL", "timeout"),
        ("c", 20, "SURVIVED", "NORMAL", ""),
        ("d", 20, "SURVIVED", "NORMAL", ""),
        ("e", 31, "SURVIVED", "NORMAL", ""),
        ("f", 40, "INCOMPETENT", "NORMAL", ""),
        ("g", 41, None, "ABNORMAL", ""),
    ]
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("create table work_items (job_id text)")
        db.execute("create table mutation_specs (job_id text, start_pos_row int)")
        db.execute(
            "create table work_results"
            " (job_id text, test_outcome text, worker_outcome text, output text)"
        )
        for job, line, test, worker, output in results:
            db.execute("insert into work_items values (?)", (job,))
            db.execute("insert into mutation_specs values (?, ?)", (job, line))
            db.execute(
                "insert into work_results values (?, ?, ?, ?)",
                (job, test, worker, output),
            )
        db.execute("insert into work_items values ('pending')")
    return path


def test_outcomes_are_counted(session: Path) -> None:
    assert mutate.tally(session) == {
        "mutants": 8,
        "done": 7,
        "killed": 1,
        "timed out": 1,
        "survived": 3,
        "incompetent": 1,
        "worker errors": 1,
    }


def test_survivors_and_timeouts_are_listed_by_line(session: Path) -> None:
    assert mutate.outcome_lines(session, "survived") == "20x2 31"
    assert mutate.outcome_lines(session, "timed out") == "12"


class TestArguments:
    @pytest.mark.parametrize(
        "path", ["tests/test_wire.py", "src/does_not_exist.py", "pyproject.toml"]
    )
    def test_only_a_module_under_src(self, path: str) -> None:
        assert mutate.main([path]) == 2

    def test_worker_count_must_be_a_positive_integer(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv(mutate.WORKERS_ENV, "0")
        assert mutate.main(["src/wire.py"]) == 2

    def test_no_arguments_prints_usage(self) -> None:
        assert mutate.main([]) == 2
