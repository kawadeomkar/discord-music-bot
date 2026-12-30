"""Tests for src/config.py — the Spotify toggle, environment resolution, the
Postgres knobs, and the default-credential detector."""

import importlib
import os
import re
import shutil
import subprocess
from pathlib import Path
from collections.abc import Iterator
from types import ModuleType
from typing import Any, Optional, cast

import pytest

from unittest.mock import MagicMock

import src.config
from src import config
from src.config import (
    DEFAULT_POSTGRES_PASSWORD,
    SPOTIFY_TEST_TRACK_ID,
    SpotifyStatus,
    _endpoints_env,
    _float_env,
    _int_env,
    debug_mode_default,
    debug_prometheus_url,
    history_archive_enabled,
    observability_enabled,
    postgres_url,
    spotify_enabled,
    using_default_postgres_password,
)


def _parsed(module: ModuleType, name: str) -> float:
    """What `module` parsed from the environment for `name`: a settable knob's
    baseline, else the module constant."""
    knob = module.KNOBS.get(name.lower())
    return getattr(module, name) if knob is None else knob.baseline


class TestSpotifyEnabled:
    def test_enabled_when_both_credentials_present(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("SPOTIFY_CLIENT_ID", "id")
        monkeypatch.setenv("SPOTIFY_CLIENT_SECRET", "secret")
        assert spotify_enabled() is True

    def test_disabled_when_both_absent(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("SPOTIFY_CLIENT_ID", raising=False)
        monkeypatch.delenv("SPOTIFY_CLIENT_SECRET", raising=False)
        assert spotify_enabled() is False

    def test_disabled_when_only_id_present(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("SPOTIFY_CLIENT_ID", "id")
        monkeypatch.delenv("SPOTIFY_CLIENT_SECRET", raising=False)
        assert spotify_enabled() is False

    def test_disabled_when_only_secret_present(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("SPOTIFY_CLIENT_ID", raising=False)
        monkeypatch.setenv("SPOTIFY_CLIENT_SECRET", "secret")
        assert spotify_enabled() is False

    def test_disabled_when_credentials_are_empty_strings(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """An exported-but-empty var (`SPOTIFY_CLIENT_ID=`) must count as absent —
        otherwise a blank line in .env would 'enable' Spotify and then 400 on auth."""
        monkeypatch.setenv("SPOTIFY_CLIENT_ID", "")
        monkeypatch.setenv("SPOTIFY_CLIENT_SECRET", "")
        assert spotify_enabled() is False

    def test_read_at_call_time_not_cached(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The gate must reflect the live environment on each call, not a value
        frozen at import."""
        monkeypatch.delenv("SPOTIFY_CLIENT_ID", raising=False)
        monkeypatch.delenv("SPOTIFY_CLIENT_SECRET", raising=False)
        assert spotify_enabled() is False
        monkeypatch.setenv("SPOTIFY_CLIENT_ID", "id")
        monkeypatch.setenv("SPOTIFY_CLIENT_SECRET", "secret")
        assert spotify_enabled() is True


class TestSpotifyConfigConstants:
    def test_probe_track_id_is_the_documented_track(self) -> None:
        # "Never Gonna Give You Up" — a permanent public track used as the
        # startup credential probe. Guards against an accidental edit.
        assert SPOTIFY_TEST_TRACK_ID == "4PTG3Z6ehGkBFwjybzWkR8"

    def test_status_has_three_distinct_states(self) -> None:
        assert {s.value for s in SpotifyStatus} == {"disabled", "invalid", "enabled"}


class TestEnvironmentResolution:
    """ENVIRONMENT must be a plain env-var read — no subprocess at import."""

    @pytest.fixture(autouse=True)
    def _restore_config_module(self) -> Iterator[None]:
        """These tests reload src.config, which rebinds a module-level constant
        for the whole session. Put it back so later tests (and any module that
        late-binds config.ENVIRONMENT) see the original value."""
        import importlib

        original = config.ENVIRONMENT
        yield
        importlib.reload(config)
        config.ENVIRONMENT = original

    def test_importing_config_runs_no_subprocess(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The actual regression: a production process must not depend on a git
        binary and a repo, and the old import-time call raised a RuntimeWarning
        that `filterwarnings = ["error"]` turned into a collection failure in
        any detached worktree."""
        import importlib
        import subprocess

        calls: list[Any] = []

        def _boom(*args: Any, **kwargs: Any) -> None:
            calls.append(args)
            raise AssertionError("config imported must not shell out")

        monkeypatch.setattr(subprocess, "run", _boom)
        monkeypatch.delenv("ENVIRONMENT", raising=False)
        importlib.reload(config)
        assert calls == []
        assert config.ENVIRONMENT == "development"

    def test_env_var_wins(self, monkeypatch: pytest.MonkeyPatch) -> None:
        import importlib

        monkeypatch.setenv("ENVIRONMENT", "production")
        importlib.reload(config)
        assert config.ENVIRONMENT == "production"

    def test_empty_env_var_falls_back_to_development(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """An empty string is a misconfiguration, not a valid environment name
        — it would render as `environment: ` in -ping and in every log line."""
        import importlib

        monkeypatch.setenv("ENVIRONMENT", "")
        importlib.reload(config)
        assert config.ENVIRONMENT == "development"


class TestInferEnvironmentFromGit:
    """Dev-only convenience, called from main() and never at import."""

    def _run(self, monkeypatch: pytest.MonkeyPatch, stdout: str, rc: int = 0) -> Any:
        import subprocess

        result = MagicMock()
        result.stdout = stdout
        result.returncode = rc
        monkeypatch.setattr(subprocess, "run", lambda *a, **k: result)
        return config.infer_environment_from_git()

    def test_main_branch_is_production(self, monkeypatch: pytest.MonkeyPatch) -> None:
        assert self._run(monkeypatch, "main\n") == "production"

    def test_feature_branch_slashes_become_dashes(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        assert self._run(monkeypatch, "task/some-feature\n") == "task-some-feature"

    def test_long_branch_name_is_truncated(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        assert len(self._run(monkeypatch, "x" * 200)) == 50

    def test_detached_head_returns_none(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """`git rev-parse --abbrev-ref HEAD` prints "HEAD" when detached — a
        normal state for a worktree, and previously the trigger for the warning
        that killed the suite."""
        assert self._run(monkeypatch, "HEAD\n") is None

    def test_non_zero_exit_returns_none(self, monkeypatch: pytest.MonkeyPatch) -> None:
        assert self._run(monkeypatch, "", rc=128) is None

    def test_empty_output_returns_none(self, monkeypatch: pytest.MonkeyPatch) -> None:
        assert self._run(monkeypatch, "  \n") is None

    def test_missing_git_binary_returns_none(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import subprocess

        def _missing(*a: Any, **k: Any) -> None:
            raise FileNotFoundError("git")

        monkeypatch.setattr(subprocess, "run", _missing)
        assert config.infer_environment_from_git() is None

    def test_timeout_returns_none(self, monkeypatch: pytest.MonkeyPatch) -> None:
        import subprocess

        def _slow(*a: Any, **k: Any) -> None:
            raise subprocess.TimeoutExpired(cmd="git", timeout=2)

        monkeypatch.setattr(subprocess, "run", _slow)
        assert config.infer_environment_from_git() is None


class TestPostgresUrl:
    def test_returns_none_when_unset(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("POSTGRES_URL", raising=False)
        assert postgres_url() is None

    def test_returns_the_dsn_when_set(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("POSTGRES_URL", "postgresql://u@h/db")
        assert postgres_url() == "postgresql://u@h/db"

    def test_empty_string_counts_as_unset(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """An exported-but-empty `POSTGRES_URL=` must read as absent, same rule as
        the Spotify credentials above: `""` is not None, so without the guard the
        Optional[str] return type is a lie and catching an empty DSN depends on
        each caller spelling its check as truthiness rather than `is None`."""
        monkeypatch.setenv("POSTGRES_URL", "")
        assert postgres_url() is None

    def test_read_at_call_time_not_cached(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("POSTGRES_URL", raising=False)
        assert postgres_url() is None
        monkeypatch.setenv("POSTGRES_URL", "postgresql://u@h/db")
        assert postgres_url() == "postgresql://u@h/db"


class TestHistoryArchiveEnabled:
    """The consent gate for long-term storage. Fail-closed: absence of a choice
    must mean no collection, so unset and empty are False. Strict parse: a
    lenient anything-but-true-is-False rule turns a typo into an operator who
    believes archiving is on while every play goes unrecorded, so garbage raises.
    """

    @pytest.mark.parametrize("raw", ["true", "TRUE", "True", "1", "yes", "YES"])
    def test_truthy_spellings(self, raw: str, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("HISTORY_ARCHIVE_ENABLED", raw)
        assert history_archive_enabled() is True

    @pytest.mark.parametrize("raw", ["false", "FALSE", "False", "0", "no", "NO"])
    def test_falsy_spellings(self, raw: str, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("HISTORY_ARCHIVE_ENABLED", raw)
        assert history_archive_enabled() is False

    def test_unset_is_false(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("HISTORY_ARCHIVE_ENABLED", raising=False)
        assert history_archive_enabled() is False

    @pytest.mark.parametrize("raw", ["", "   "])
    def test_empty_reads_as_unset(
        self, raw: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """`HISTORY_ARCHIVE_ENABLED=` is the bare KEY= shape .env.example
        models for POSTGRES_PASSWORD — same tolerance rule as _int_env."""
        monkeypatch.setenv("HISTORY_ARCHIVE_ENABLED", raw)
        assert history_archive_enabled() is False

    def test_surrounding_whitespace_is_stripped(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("HISTORY_ARCHIVE_ENABLED", "  true  ")
        assert history_archive_enabled() is True

    @pytest.mark.parametrize("raw", ["on", "enabled", "ture", "2", "y", "t"])
    def test_garbage_raises_naming_the_variable(
        self, raw: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Includes near-misses an operator would plausibly type (`on`, `y`,
        `enabled`): every one silently disables archiving under a lenient
        parser, which is the failure the strict parse exists to prevent."""
        monkeypatch.setenv("HISTORY_ARCHIVE_ENABLED", raw)
        with pytest.raises(ValueError, match="HISTORY_ARCHIVE_ENABLED"):
            history_archive_enabled()

    def test_read_at_call_time_not_cached(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("HISTORY_ARCHIVE_ENABLED", raising=False)
        assert history_archive_enabled() is False
        monkeypatch.setenv("HISTORY_ARCHIVE_ENABLED", "true")
        assert history_archive_enabled() is True


class TestObservabilityEnabled:
    """The switch for OTLP export. Off when unset, because a default deployment
    runs no collector; strict like HISTORY_ARCHIVE_ENABLED, because the deploy
    derives the `observability` profile from the same value."""

    @pytest.mark.parametrize("raw", ["true", "TRUE", "1", "yes"])
    def test_truthy_spellings(self, raw: str, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("OBSERVABILITY_ENABLED", raw)
        assert observability_enabled() is True

    @pytest.mark.parametrize("raw", ["false", "0", "no", ""])
    def test_falsy_spellings(self, raw: str, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("OBSERVABILITY_ENABLED", raw)
        assert observability_enabled() is False

    def test_unset_is_false(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("OBSERVABILITY_ENABLED", raising=False)
        assert observability_enabled() is False

    def test_garbage_raises_naming_the_variable(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("OBSERVABILITY_ENABLED", "on")
        with pytest.raises(ValueError, match="OBSERVABILITY_ENABLED"):
            observability_enabled()


class TestDebugModeDefault:
    """The process-wide default behind debug mode. Shares history_archive_enabled's
    strict grammar, so the failure direction is the same: a typo raises rather than
    reading as off and leaving an operator waiting for footers that never come."""

    @pytest.mark.parametrize("raw", ["true", "TRUE", "1", "yes", "  true  "])
    def test_truthy_spellings(self, raw: str, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("DEBUG_MODE", raw)
        assert debug_mode_default() is True

    @pytest.mark.parametrize("raw", ["false", "FALSE", "0", "no"])
    def test_falsy_spellings(self, raw: str, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("DEBUG_MODE", raw)
        assert debug_mode_default() is False

    @pytest.mark.parametrize("raw", ["", "   "])
    def test_unset_or_empty_is_false(
        self, raw: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("DEBUG_MODE", raising=False)
        assert debug_mode_default() is False
        monkeypatch.setenv("DEBUG_MODE", raw)
        assert debug_mode_default() is False

    @pytest.mark.parametrize("raw", ["on", "enabled", "y", "2"])
    def test_garbage_raises_naming_the_variable(
        self, raw: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The message must name DEBUG_MODE: MusicBot.__init__ is the only reader,
        so this surfaces as a load_extension failure at startup, where the variable
        name is the whole diagnosis."""
        monkeypatch.setenv("DEBUG_MODE", raw)
        with pytest.raises(ValueError, match="DEBUG_MODE"):
            debug_mode_default()


class TestIntEnv:
    """The parser behind both archive tunables.

    It runs at import, before structlog or OTel exist, so its failures are stderr
    tracebacks in a compose restart loop — hence empty is tolerated, garbage is not.
    """

    def test_unset_returns_the_default(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("KNOB", raising=False)
        assert _int_env("KNOB", 7) == 7

    @pytest.mark.parametrize("raw", ["", "   "])
    def test_empty_reads_as_unset(
        self, raw: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """`KNOB=` is the bare shape .env.example already models for
        POSTGRES_PASSWORD. Raising here would crash-loop the bot before any log
        pipeline exists — same rule postgres_url() applies to a blank DSN."""
        monkeypatch.setenv("KNOB", raw)
        assert _int_env("KNOB", 7) == 7

    def test_parses_a_set_value(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("KNOB", "5000")
        assert _int_env("KNOB", 0) == 5000

    def test_negative_is_refused(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """-1 is the universal "no limit" idiom, so it is what an operator reaches
        for to spell out HISTORY_OUTBOX_MAX's default. Downstream it means the
        opposite: the drainer treats it as an active cap, computes
        dropped = depth + 1, and trims the outbox to empty every cycle."""
        monkeypatch.setenv("KNOB", "-1")
        with pytest.raises(ValueError, match="KNOB must be >= 0"):
            _int_env("KNOB", 0)

    @pytest.mark.parametrize("raw", ["abc", "100mb", "1e6", "0x10", "3.5"])
    def test_malformed_raises_naming_the_variable(
        self, raw: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # A bare "invalid literal for int() with base 10" does not say which of
        # the environment's variables is at fault, and there is no logger
        # attached at import to add that context.
        monkeypatch.setenv("KNOB", raw)
        with pytest.raises(ValueError, match="KNOB must be an integer"):
            _int_env("KNOB", 0)


class TestUrlEndpoint:
    """The (host, port) both host guards compare against."""

    @pytest.mark.parametrize(
        ("url", "expected"),
        [
            ("http://192.168.1.10", ("192.168.1.10", 80)),
            ("https://nas.lan", ("nas.lan", 443)),
            ("http://NAS.lan.:8096/x", ("nas.lan", 8096)),
            ("http://[fd00::5]:8096", ("fd00::5", 8096)),
            (" http://127.0.0.1:4416 ", ("127.0.0.1", 4416)),
        ],
    )
    def test_reads_the_endpoint(self, url: str, expected: tuple[str, int]) -> None:
        assert config.url_endpoint(url) == expected

    @pytest.mark.parametrize(
        "url",
        [
            "",
            "192.168.1.10",
            "nas.lan:8096",
            "ftp://nas.lan/",
            "http://",
            "http://x:99999",
        ],
    )
    def test_anything_else_reads_as_none(self, url: str) -> None:
        """A bare `192.168.1.10` would otherwise read as a path, and a bare
        `nas.lan:8096` as scheme `nas.lan`."""
        assert config.url_endpoint(url) is None


class TestEndpointsEnv:
    """HOSTGUARD_ALLOW_HOSTS. Parsed at import, like every knob here, so a bad
    entry refuses startup naming the variable."""

    def test_unset_and_empty_allow_nothing(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("ALLOW", raising=False)
        assert _endpoints_env("ALLOW") == frozenset()
        monkeypatch.setenv("ALLOW", " , ")
        assert _endpoints_env("ALLOW") == frozenset()

    def test_reads_each_entry(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("ALLOW", "http://192.168.1.10, https://nas.lan:8920")
        assert _endpoints_env("ALLOW") == {("192.168.1.10", 80), ("nas.lan", 8920)}

    def test_an_entry_it_cannot_read_refuses_startup(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Dropped silently, a typo would leave the endpoint refused with nothing
        saying why."""
        monkeypatch.setenv("ALLOW", "http://192.168.1.10,192.168.1.11")
        with pytest.raises(ValueError, match="ALLOW.*'192.168.1.11'"):
            _endpoints_env("ALLOW")


class TestFloatEnv:
    """The parser behind the four live-dashboard knobs. Same import-time constraints
    as _int_env, plus two failure shapes int() cannot express."""

    def test_unset_returns_the_default(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("KNOB", raising=False)
        assert _float_env("KNOB", 1.5, minimum=0.05) == 1.5

    @pytest.mark.parametrize("raw", ["", "   "])
    def test_empty_reads_as_unset(
        self, raw: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("KNOB", raw)
        assert _float_env("KNOB", 1.5, minimum=0.05) == 1.5

    def test_parses_a_set_value(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("KNOB", "2.5")
        assert _float_env("KNOB", 1.0, minimum=0.05) == 2.5

    @pytest.mark.parametrize("raw", ["0", "-1", "0.001"])
    def test_below_the_floor_is_refused(
        self, raw: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A tick of 0 makes the dashboard's timed wait return instantly forever —
        a hot loop for the whole deadline, on the loop carrying voice heartbeats."""
        monkeypatch.setenv("KNOB", raw)
        with pytest.raises(ValueError, match="KNOB must be >= 0.05"):
            _float_env("KNOB", 1.0, minimum=0.05)

    def test_a_default_under_a_derived_floor_is_refused(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """QUEUE_PROGRESS_MAX_SECS's floor is DELAY + TICK, so raising the tick
        alone could sink the untouched 300s default beneath it and start a card
        that is born stalled."""
        monkeypatch.delenv("KNOB", raising=False)
        with pytest.raises(
            ValueError, match="KNOB must be >= 400.0; its default is 300.0"
        ):
            _float_env("KNOB", 300.0, minimum=400.0)

    @pytest.mark.parametrize("raw", ["inf", "-inf", "nan", "Infinity"])
    def test_non_finite_is_refused(
        self, raw: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """float() accepts all of these. A deadline of inf never expires, so the
        command holds its max_concurrency slot forever and every later run in that
        guild answers "already running" — a floor alone would not catch it."""
        monkeypatch.setenv("KNOB", raw)
        with pytest.raises(ValueError, match="KNOB must be a finite number"):
            _float_env("KNOB", 1.0, minimum=0.05)

    @pytest.mark.parametrize("raw", ["abc", "1.0s", "half"])
    def test_malformed_raises_naming_the_variable(
        self, raw: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("KNOB", raw)
        with pytest.raises(ValueError, match="KNOB must be a number"):
            _float_env("KNOB", 1.0, minimum=0.05)

    def test_above_the_maximum_is_refused(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("KNOB", "60.5")
        with pytest.raises(ValueError, match="KNOB must be <= 60.0"):
            _float_env("KNOB", 1.0, minimum=1.0, maximum=60.0)

    @pytest.mark.parametrize("raw", ["1.0", "60.0"])
    def test_both_bounds_are_inclusive(
        self, raw: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("KNOB", raw)
        assert _float_env("KNOB", 5.0, minimum=1.0, maximum=60.0) == float(raw)

    def test_no_maximum_leaves_the_top_open(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Optional, so the existing minimum-only knobs keep accepting any finite
        value above their floor."""
        monkeypatch.setenv("KNOB", "1e9")
        assert _float_env("KNOB", 1.0, minimum=0.05) == 1e9


class TestPlayBounds:
    """The two -play knobs, and the floor that keeps them meaningful."""

    @pytest.fixture(autouse=True)
    def _restore(self, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
        """Undo BEFORE the reload: fixture teardown runs ahead of monkeypatch's
        own, so a reload here would re-read the very value under test and raise
        out of teardown."""
        import importlib

        yield
        monkeypatch.undo()
        importlib.reload(config)

    def test_defaults(self) -> None:
        assert config.play_inflight_max.baseline == 16
        assert config.play_resolve_concurrency.baseline == 2

    @pytest.mark.parametrize("name", ["PLAY_INFLIGHT_MAX", "PLAY_RESOLVE_CONCURRENCY"])
    def test_zero_is_refused_at_import(
        self, monkeypatch: pytest.MonkeyPatch, name: str
    ) -> None:
        """Floored at 1, and loudly. Zero admits nothing: every -play in every
        guild declined, or every resolve waiting on a semaphore that never opens,
        with no error to say why."""
        import importlib

        monkeypatch.setenv(name, "0")
        with pytest.raises(ValueError, match=name):
            importlib.reload(config)


class TestEnvFloors:
    """Knobs refused at import below their floor, so a value that would spin a
    loop or leave a pool of zero never reaches one."""

    @pytest.fixture(autouse=True)
    def _restore(self, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
        """Undo BEFORE the reload, as TestPlayBounds does: teardown runs ahead of
        monkeypatch's own, so a reload here would re-read the value under test."""
        yield
        monkeypatch.undo()
        importlib.reload(config)

    @staticmethod
    def _reload(monkeypatch: pytest.MonkeyPatch) -> ModuleType:
        monkeypatch.setenv("ENVIRONMENT", "development")
        return importlib.reload(config)

    @pytest.mark.parametrize(
        ("name", "default"),
        [
            ("NOW_PLAYING_UPDATE_INTERVAL_SECS", 3.0),
            ("STREAM_PROBE_TIMEOUT_SECS", 2.0),
            ("YTDLP_POOL_WORKERS", 4),
        ],
    )
    @pytest.mark.parametrize("raw", [None, "", "   "])
    def test_unset_or_empty_is_the_default(
        self,
        name: str,
        default: float,
        raw: Optional[str],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        if raw is None:
            monkeypatch.delenv(name, raising=False)
        else:
            monkeypatch.setenv(name, raw)
        assert _parsed(self._reload(monkeypatch), name) == default

    @pytest.mark.parametrize(
        ("name", "raw", "message"),
        [
            ("NOW_PLAYING_UPDATE_INTERVAL_SECS", "0.5", ">= 1.0"),
            ("NOW_PLAYING_UPDATE_INTERVAL_SECS", "0", ">= 1.0"),
            ("STREAM_PROBE_TIMEOUT_SECS", "0.05", ">= 0.1"),
            ("YTDLP_POOL_WORKERS", "0", ">= 1"),
        ],
    )
    def test_outside_the_bounds_refuses_startup(
        self, name: str, raw: str, message: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv(name, raw)
        with pytest.raises(ValueError, match=f"{name} must be {re.escape(message)}"):
            self._reload(monkeypatch)

    @pytest.mark.parametrize(
        "name",
        [
            "NOW_PLAYING_UPDATE_INTERVAL_SECS",
            "STREAM_PROBE_TIMEOUT_SECS",
        ],
    )
    @pytest.mark.parametrize(
        ("raw", "message"),
        [
            ("nan", "a finite number"),
            ("inf", "a finite number"),
            ("3s", "a number"),
        ],
    )
    def test_non_finite_or_garbage_names_the_variable(
        self, name: str, raw: str, message: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv(name, raw)
        with pytest.raises(ValueError, match=f"{name} must be {message}"):
            self._reload(monkeypatch)

    def test_a_fractional_worker_count_names_the_variable(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("YTDLP_POOL_WORKERS", "2.5")
        with pytest.raises(ValueError, match="YTDLP_POOL_WORKERS must be an integer"):
            self._reload(monkeypatch)


class TestArchiveTunables:
    """The env -> constant path, which asserting the defaults alone cannot pin.

    `assert HISTORY_OUTBOX_MAX == 0` passes even if the constant stops reading its
    variable (a plain literal is also 0), and fails wherever that variable happens
    to be exported. Reloading under a controlled environment fixes both.
    """

    @pytest.fixture(autouse=True)
    def _restore_config_module(self) -> Iterator[None]:
        # Snapshot rather than rely on monkeypatch teardown ordering: the module
        # must be left holding the constants the rest of the session imported.
        original = os.environ.copy()
        yield
        os.environ.clear()
        os.environ.update(original)
        importlib.reload(src.config)

    @staticmethod
    def _reload(monkeypatch: pytest.MonkeyPatch) -> ModuleType:
        # Pin ENVIRONMENT so the reload never shells out to git, and never trips
        # config's detached-HEAD RuntimeWarning that pytest promotes to an error.
        monkeypatch.setenv("ENVIRONMENT", "development")
        return importlib.reload(src.config)

    @pytest.mark.parametrize(
        ("name", "default", "override", "expected"),
        [
            # 0 is the durability contract: an entry only leaves the outbox once
            # Postgres has it. A non-zero default would silently discard plays.
            ("HISTORY_OUTBOX_MAX", 0, "5000", 5000),
            # Matches asyncpg's own default; 0 is the PgBouncer setting.
            ("POSTGRES_STATEMENT_CACHE", 100, "0", 0),
        ],
    )
    def test_default_and_override(
        self,
        name: str,
        default: int,
        override: str,
        expected: int,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.delenv(name, raising=False)
        assert getattr(self._reload(monkeypatch), name) == default
        monkeypatch.setenv(name, override)
        assert getattr(self._reload(monkeypatch), name) == expected

    def test_a_negative_cap_fails_at_import(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Startup refusal is the point: the alternative is a drainer that wipes
        the outbox every cycle while the bot reports healthy."""
        monkeypatch.setenv("HISTORY_OUTBOX_MAX", "-1")
        with pytest.raises(ValueError, match="HISTORY_OUTBOX_MAX must be >= 0"):
            self._reload(monkeypatch)


class TestDefaultPostgresPassword:
    """compose defaults POSTGRES_PASSWORD so `docker compose up` works with only a
    Discord token, and the bot has to be able to tell that it did.

    Scoped to the DSNs this project's tooling assembles from `.env`, the only
    supported place the password is set — shapes asyncpg accepts but compose and
    `just run` cannot emit are deliberately undetected (see the function).
    """

    def test_true_when_the_dsn_carries_the_default(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv(
            "POSTGRES_URL",
            f"postgresql://musicbot:{DEFAULT_POSTGRES_PASSWORD}@127.0.0.1:5432/musicbot",
        )
        assert using_default_postgres_password() is True

    def test_false_for_a_real_password(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv(
            "POSTGRES_URL", "postgresql://musicbot:9f3a1c@127.0.0.1:5432/musicbot"
        )
        assert using_default_postgres_password() is False

    def test_false_when_unset(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # Nothing configured is not the same as configured badly — and the
        # missing-URL case has its own, louder failure in setup_hook.
        monkeypatch.delenv("POSTGRES_URL", raising=False)
        assert using_default_postgres_password() is False

    def test_reads_the_dsn_not_the_password_variable(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # The bot only ever sees the assembled DSN: compose builds it and the
        # password variable is usually absent from the bot's own environment.
        # A check that read POSTGRES_PASSWORD would report "fine" for a stack
        # that is in fact running on the default.
        monkeypatch.setenv("POSTGRES_PASSWORD", "a-real-secret")
        monkeypatch.setenv(
            "POSTGRES_URL",
            f"postgresql://musicbot:{DEFAULT_POSTGRES_PASSWORD}@127.0.0.1:5432/musicbot",
        )
        assert using_default_postgres_password() is True

    def test_url_encoded_default_is_still_recognised(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # asyncpg unquotes the netloc password, so an escaped form is the same
        # credential and must not slip past. The detector has to unquote it
        # ITSELF: SplitResult.password does not percent-decode.
        monkeypatch.setenv(
            "POSTGRES_URL", "postgresql://musicbot:%70assword@127.0.0.1:5432/musicbot"
        )
        assert using_default_postgres_password() is True

    @pytest.mark.parametrize(
        "url",
        [
            "not-a-url",
            "postgresql://",
            "postgresql://user@host/db",
            "://[bad",
            # The one that actually reaches the except arm: urlsplit only raises
            # on a malformed IPv6 literal in the NETLOC, and every other case
            # above returns normally. Without it the `except ValueError` branch
            # was dead — deleting it, and making it `return True`, both passed.
            "postgresql://[::1@h/db",
        ],
    )
    def test_never_raises_on_a_malformed_dsn(
        self, monkeypatch: pytest.MonkeyPatch, url: str
    ) -> None:
        # It feeds a startup warning and a -ping row; a malformed DSN is the
        # archive's problem to report, not this function's.
        monkeypatch.setenv("POSTGRES_URL", url)
        assert using_default_postgres_password() is False


# ── The compose contract ──────────────────────────────────────────────────────
#
# Nothing else in CI or tests/ reads docker-compose.yml, which is how a missed
# `${POSTGRES_PASSWORD:?}` on db-backfill shipped: it broke `docker compose up`
# for a token-only stack while every test, ruff and pyright stayed green.
_COMPOSE = Path(__file__).resolve().parent.parent / "docker-compose.yml"


def _compose_directives() -> str:
    """docker-compose.yml with comment lines removed.

    The file DESCRIBES the old mandatory form (`${VAR:?}`) in comments, so a naive
    scan of the raw text reports a violation that does not exist. Whole-line
    stripping is enough — Compose has no inline-comment-after-value form here.
    """
    return "\n".join(
        line
        for line in _COMPOSE.read_text().splitlines()
        if not line.lstrip().startswith("#")
    )


def _service_block(name: str) -> str:
    """The directive lines of one top-level compose service (comments already
    stripped). Regex, not a YAML parser, on the same terms as everything else
    in this file: nothing in the repo's dependency set reads YAML, and adding
    a parser for a contract test would be the tail wagging the dog."""
    match = re.search(
        rf"^  {re.escape(name)}:\n(.*?)(?=^  \S|\Z)",
        _compose_directives(),
        re.S | re.M,
    )
    assert match is not None, f"service {name} not found in docker-compose.yml"
    return match.group(1)


def _building_services() -> dict[str, str]:
    """name → block, for every top-level service that declares a `build:`. Named
    rather than listed so a fourth build block has to satisfy the same contract
    as the three that exist."""
    # Scoped to the `services:` mapping: the top-level `volumes:` names sit at the
    # same indent and would otherwise be looked up as services and not found.
    section = re.search(
        r"^services:\n(.*?)(?=^\S|\Z)", _compose_directives(), re.S | re.M
    )
    assert section is not None, "docker-compose.yml has no services: mapping"
    blocks = {
        name: _service_block(name)
        for name in re.findall(r"^  (\S+):$", section.group(1), re.M)
    }
    return {n: b for n, b in blocks.items() if re.search(r"^    build:$", b, re.M)}


class TestComposeArchiveProfile:
    """The deployment half of the opt-in archive: postgres and db-migrate exist in
    the model only while the `archive` profile is active, so a token-only
    `docker compose up` deploys no long-term storage. Nothing in CI parses
    compose, so the contract is asserted against the real file."""

    def test_postgres_and_db_migrate_are_archive_profiled(self) -> None:
        # The profile is the deployment gate: without it, a default `up`
        # deploys a database nobody opted in to and the consent story is
        # app-side only.
        for service in ("postgres", "db-migrate"):
            assert 'profiles: ["archive"]' in _service_block(service), service

    def test_the_bot_does_not_depend_on_the_profiled_services(self) -> None:
        """regression guard: an un-profiled service with depends_on on a profiled
        one makes the whole project invalid while the profile is inactive — even
        `docker compose config` fails ("depends on undefined service") — so
        re-adding either dependency breaks token-only `up` outright."""
        bot = _service_block("discord-music-bot")
        depends = re.search(r"depends_on:\n((?:      .*\n)*)", bot)
        assert depends is not None
        assert "postgres" not in depends.group(1)
        assert "db-migrate" not in depends.group(1)
        # redis stays: it is un-profiled, so the rule does not apply to it.
        assert "redis:" in depends.group(1)

    def test_db_backfill_stays_on_ops_not_archive(self) -> None:
        """`up` starts every service of an active profile, so db-backfill joining
        `archive` would run a full Redis keyspace walk on every enabled `up`. Its
        own profile means it runs only when explicitly targeted (`docker compose
        run` auto-activates a target's own profiles)."""
        backfill = _service_block("db-backfill")
        assert 'profiles: ["ops"]' in backfill
        assert "archive" not in backfill

    # `just down` must pass --profile archive or it leaves a running postgres
    # behind; that is pinned by the exact-string assertion in
    # TestComposeMetricsProfile::test_just_down_also_stops_it below, which covers
    # both profiles of the one `down` recipe. A second, weaker copy lived here.


class TestComposeMetricsProfile:
    """The docker-socket sidecar is opt-in for the same reason the archive tier is:
    `:ro` restricts the socket INODE, not the Docker API, so anything holding it can
    create a privileged container. That is not a cost to add to every deploy."""

    def test_otelcol_metrics_is_profiled(self) -> None:
        assert 'profiles: ["metrics"]' in _service_block("otelcol-metrics")

    def test_it_is_the_only_service_mounting_the_docker_socket(self) -> None:
        """If a second service ever mounts it, this profile stops being the gate
        and the reasoning above quietly becomes false."""
        directives = _compose_directives()
        mounts = [ln for ln in directives.splitlines() if "docker.sock" in ln]
        assert len(mounts) == 1, mounts

    def test_just_down_also_stops_it(self) -> None:
        """A `down` that leaves the socket-mounted container running is the one
        that matters most to get right."""
        justfile = (Path(__file__).resolve().parent.parent / "justfile").read_text()
        assert (
            "--profile archive --profile observability --profile metrics down"
            in justfile
        )


def _service_names() -> list[str]:
    """Every top-level compose service, in file order."""
    section = re.search(
        r"^services:\n(.*?)(?=^\S|\Z)", _compose_directives(), re.S | re.M
    )
    assert section is not None, "docker-compose.yml has no services: mapping"
    return re.findall(r"^  (\S+):$", section.group(1), re.M)


class TestComposeDefaultStack:
    """A raw `docker compose up` deploys the minimum the bot plays with: itself,
    Redis and the PO-token sidecar. Every other service sits behind a profile an
    operator opts in to, so a new service lands in the default only by an edit
    to this set."""

    def test_only_the_minimum_is_unprofiled(self) -> None:
        unprofiled = {
            name
            for name in _service_names()
            if not re.search(r"^    profiles:", _service_block(name), re.M)
        }
        assert unprofiled == {"discord-music-bot", "redis", "bgutil-pot-provider"}


class TestComposeObservabilityProfile:
    """otel-lgtm is opt-in: a ~1 GB stack a default deployment has no use for.
    The bot exports only while OBSERVABILITY_ENABLED is true, and the deploy
    derives the profile from the same flag."""

    def test_otel_lgtm_is_on_the_observability_profile_only(self) -> None:
        """The flag is the one thing that deploys it, and Grafana with it. On
        `metrics` too, a deployment without the flag would run Grafana with no
        traces or logs to show."""
        block = _service_block("otel-lgtm")
        assert 'profiles: ["observability"]' in block

    def test_otelcol_metrics_does_not_depend_on_it(self) -> None:
        """Compose rejects a project whose active service depends on an inactive
        one, and the raw recipes (`just logs`, `just ps`) read `metrics` from .env
        without ever activating `observability`. The resolver enforces the pairing
        instead."""
        block = _service_block("otelcol-metrics")
        assert "depends_on" not in block

    def test_the_bot_does_not_depend_on_it(self) -> None:
        # Same rule as the archive services: an un-profiled service depending on
        # a profiled one invalidates the whole project while the profile is off.
        bot = _service_block("discord-music-bot")
        depends = re.search(r"depends_on:\n((?:      .*\n)*)", bot)
        assert depends is not None
        assert "otel-lgtm" not in depends.group(1)

    @pytest.mark.parametrize(
        "name", ["OTEL_EXPORTER_OTLP_ENDPOINT", "OTEL_SERVICE_NAME"]
    )
    def test_the_otel_settings_are_interpolated_not_hardcoded(self, name: str) -> None:
        """A valued `environment:` entry beats env_file, so a literal here would
        ignore a collector address set in .env."""
        bot = _service_block("discord-music-bot")
        line = next(ln for ln in bot.splitlines() if f"- {name}=" in ln)
        assert f"${{{name}:-" in line, line

    def test_the_example_env_leaves_it_off(self) -> None:
        """setup_env.sh copies .env.example into .env, so a live assignment there
        would opt every new install in."""
        example = (Path(__file__).resolve().parent.parent / ".env.example").read_text()
        assert not re.search(r"^\s*OBSERVABILITY_ENABLED=", example, re.M)
        assert re.search(r"^# OBSERVABILITY_ENABLED=true$", example, re.M)


class TestComposeCapsEveryLog:
    """A crash-looping container writes to the same disk that is usually why it is
    crashing, so an uncapped json-file log wedges the host it reports from. The cap
    is an anchor rather than eight copies: a ninth service picks it up only by
    saying so, which is what this pins."""

    def test_every_service_takes_the_logging_anchor(self) -> None:
        section = re.search(
            r"^services:\n(.*?)(?=^\S|\Z)", _compose_directives(), re.S | re.M
        )
        assert section is not None
        names = re.findall(r"^  (\S+):$", section.group(1), re.M)
        assert names, "no services found"
        missing = [n for n in names if "<<: *logging" not in _service_block(n)]
        assert not missing, missing

    def test_the_anchor_caps_total_size(self) -> None:
        """10m x 3 files. Raising either without the other moves the real ceiling
        somewhere the comment above no longer describes."""
        directives = _compose_directives()
        assert 'max-size: "10m"' in directives
        assert 'max-file: "3"' in directives


class TestComposeBakesTheCommit:
    """`-debug` reports the commit it is running by reading the GIT_SHA ENV baked
    into the image — the OCI label the Dockerfile also stamps is invisible from
    inside a container. compose's build blocks passed no `args:` at all, so
    anything built through compose answered `unknown` while wearing a SHA tag."""

    def test_every_service_that_builds_passes_the_commit(self) -> None:
        """The three build blocks tag ONE image name, so `docker compose build`
        builds that name three times and the last write wins: a block missing the
        arg silently retags the bot's image from a GIT_SHA-less build."""
        building = _building_services()
        # Non-empty guard: a helper that matched nothing passes the loop.
        assert len(building) >= 3, building
        for name, block in building.items():
            assert "image: discord-music-bot:" in block, name
            assert "GIT_SHA: ${GIT_SHA:-unknown}" in block, name

    def test_the_fallback_is_readable_rather_than_empty_or_mandatory(self) -> None:
        """A bare `${GIT_SHA}` bakes an empty string, which -debug renders as a
        blank commit; `:?` would fail `up` for everyone who builds outside the
        deploy scripts. The image TAG's own `:-latest` is a different question —
        a tag has to name something pullable."""
        fallbacks = set(
            re.findall(r"GIT_SHA: \$\{GIT_SHA([^}]*)\}", _compose_directives())
        )
        assert fallbacks == {":-unknown"}

    def test_the_deploy_script_bakes_the_same_fallback(self) -> None:
        """compose and build_common.sh are two independent paths onto one image
        name, and neither can read the other's default. Drift means the same
        unbuilt-from-a-deploy image reports two different things."""
        preflight = (
            Path(__file__).resolve().parent.parent / "build_common.sh"
        ).read_text()
        assert 'GIT_SHA="${GIT_SHA:-unknown}"' in preflight


class TestComposeDebugPrometheusUrl:
    """A VALUED `environment:` entry beats env_file AND the process environment, so
    a bare literal here would silently override the .env setting .env.example tells
    operators to use. That is how the knob shipped inert."""

    def test_the_url_is_interpolated_not_hardcoded(self) -> None:
        bot = _service_block("discord-music-bot")
        line = next(ln for ln in bot.splitlines() if "DEBUG_PROMETHEUS_URL" in ln)
        assert "${DEBUG_PROMETHEUS_URL" in line, line

    def test_it_defaults_rather_than_requiring_the_variable(self) -> None:
        """`:-` not `:?`: unset must degrade that one -debug row to `n/a`, never
        fail the whole `up`."""
        bot = _service_block("discord-music-bot")
        line = next(ln for ln in bot.splitlines() if "DEBUG_PROMETHEUS_URL" in ln)
        assert ":-" in line and ":?" not in line

    def test_the_published_port_is_a_variable_and_loopback_only(self) -> None:
        """9090 is exactly the port an already-installed local Prometheus owns, and
        a collision fails the entire `up` — same reasoning as POSTGRES_HOST_PORT."""
        lgtm = _service_block("otel-lgtm")
        line = next(ln for ln in lgtm.splitlines() if ":9090" in ln)
        assert "127.0.0.1:" in line
        assert "${PROMETHEUS_HOST_PORT" in line

    def test_the_default_url_follows_the_published_port(self) -> None:
        """Two knobs that must agree: moving the port without moving the URL points
        the bot at a port nothing listens on."""
        bot = _service_block("discord-music-bot")
        line = next(ln for ln in bot.splitlines() if "DEBUG_PROMETHEUS_URL" in ln)
        assert "${PROMETHEUS_HOST_PORT:-9090}" in line


class TestComposeMatchesTheDefault:
    """The two halves of the first-run promise, asserted against the real file:
    `docker compose up` must work with nothing configured but DISCORD_TOKEN, and
    the password it falls back to must be the one the bot warns about. Both are
    invisible to every other check in the repo.
    """

    def test_no_postgres_password_interpolation_is_mandatory(self) -> None:
        """regression: db-backfill kept `:?` when the other three services moved.
        Compose interpolates the whole document before profile filtering, so an
        `ops`-profiled service with a mandatory variable fails `up`, `ps`, `logs`
        and `config` alike.
        """
        mandatory = re.findall(
            r"\$\{POSTGRES_PASSWORD:\?[^}]*\}", _compose_directives()
        )
        assert mandatory == []

    def test_every_fallback_is_the_password_the_bot_warns_about(self) -> None:
        """The drift check. DEFAULT_POSTGRES_PASSWORD is duplicated across
        config.py, build_common.sh and three compose services with nothing holding
        them together, and drift fails open: change compose's fallback alone and
        the detector goes permanently silent on a known credential.
        """
        fallbacks = set(
            re.findall(r"\$\{POSTGRES_PASSWORD:-([^}]*)\}", _compose_directives())
        )
        # Non-empty guard: a regex that matched nothing would make the equality
        # below trivially true, which is how this kind of test rots.
        assert len(fallbacks) >= 1
        assert fallbacks == {DEFAULT_POSTGRES_PASSWORD}

    def test_the_build_preflight_checks_for_the_same_password(self) -> None:
        """build_common.sh hardcodes the literal too — the fifth copy. Drifting
        compose's fallback would leave the build-time warning checking for a value
        no deployment uses, silently and fail-open. A shell script cannot import
        config.py, so the coupling is asserted here instead of enforced there.
        """
        preflight = (
            Path(__file__).resolve().parent.parent / "build_common.sh"
        ).read_text()
        assert f'= "{DEFAULT_POSTGRES_PASSWORD}"' in preflight

    def test_the_justfile_dsn_uses_the_same_default(self) -> None:
        """The SIXTH copy, and the only one nothing held: `_dotenv`'s
        `${POSTGRES_PASSWORD:-password}` states the coupling in a comment with
        nothing enforcing it. Rotate the default in the three copies the tests
        above cover and every test stays green while `just run`/`db-*` build a
        DSN the database rejects — surfacing later as a drainer backoff loop.
        """
        justfile = (Path(__file__).resolve().parent.parent / "justfile").read_text()
        fallbacks = set(re.findall(r"\$\{POSTGRES_PASSWORD:-([^}]*)\}", justfile))
        assert len(fallbacks) >= 1  # non-empty guard, as above
        assert fallbacks == {DEFAULT_POSTGRES_PASSWORD}

    def test_the_bot_and_the_migration_tiers_all_carry_a_default(self) -> None:
        # Count rather than merely "none mandatory": a service whose
        # POSTGRES_URL was deleted outright would also pass the first test.
        # Four interpolations = the bot, the postgres service, and the two
        # one-shots' DSNs.
        assert len(re.findall(r"\$\{POSTGRES_PASSWORD:", _compose_directives())) >= 4


class _FlagProfileDerivation:
    """The contract every flag-derived compose profile meets: the flag is the
    ONLY switch, and build_common.sh turns it into its profile on every deploy
    path, so opting in never means editing a tracked file.

    Run rather than grepped. The parser duplicates config._parse_bool_env in
    shell — a language that cannot import it — and a wrong answer is silent in
    both directions: a truthy spelling that resolves to no profile leaves an
    enabled bot without its service, and a falsy one deploys a service nobody
    opted in to. Subclasses name the resolver, the flag and the profile.
    """

    FUNCTION: str
    FLAG: str
    PROFILE: str

    def _resolve(
        self, tmp_path: Path, dotenv: str = "", script: str = "", **env: str
    ) -> subprocess.CompletedProcess[str]:
        """Run `script` (default: this resolver, then print COMPOSE_PROFILES)
        against a throwaway .env. Deliberately NOT inheriting os.environ: this
        machine's own shell exports POSTGRES_* and could export the flag too,
        which would make the cases below assert against the developer's
        environment."""
        root = Path(__file__).resolve().parent.parent
        shutil.copy(root / "build_common.sh", tmp_path / "build_common.sh")
        (tmp_path / ".env").write_text(dotenv)
        script = script or f'{self.FUNCTION}; printf "%s" "$COMPOSE_PROFILES"'
        return subprocess.run(
            ["bash", "-c", f"source ./build_common.sh; {script}"],
            cwd=tmp_path,
            env={"PATH": os.environ.get("PATH", "")} | env,
            capture_output=True,
            text=True,
        )

    @pytest.mark.parametrize("value", ["true", "TRUE", "True", "1", "yes", " true "])
    def test_truthy_spellings_activate_the_profile(
        self, value: str, tmp_path: Path
    ) -> None:
        # Every spelling config.py accepts, or the deploy silently disagrees with
        # the bot it is deploying.
        result = self._resolve(tmp_path, **{self.FLAG: value})
        assert result.returncode == 0
        assert result.stdout == self.PROFILE

    @pytest.mark.parametrize("value", ["false", "FALSE", "0", "no", ""])
    def test_falsy_spellings_deactivate_it(self, value: str, tmp_path: Path) -> None:
        result = self._resolve(tmp_path, **{self.FLAG: value})
        assert result.returncode == 0
        assert result.stdout == ""

    def test_unset_is_the_off_default(self, tmp_path: Path) -> None:
        # Fail-closed, matching the bot: absence of a choice deploys nothing.
        assert self._resolve(tmp_path).stdout == ""

    def test_the_flag_is_read_from_dotenv(self, tmp_path: Path) -> None:
        # The operator sets it in .env and runs a deploy script; nothing exports
        # it into that script's environment.
        result = self._resolve(tmp_path, dotenv=f"{self.FLAG}=true\n")
        assert result.stdout == self.PROFILE

    def test_the_environment_wins_over_dotenv(self, tmp_path: Path) -> None:
        # Compose's own precedence, and the same order warn_default_postgres_password
        # uses. The bot agrees: the compose file passes the flag through
        # valuelessly, so a set one overrides env_file for the container too.
        result = self._resolve(
            tmp_path, dotenv=f"{self.FLAG}=true\n", **{self.FLAG: "false"}
        )
        assert result.stdout == ""

    def test_garbage_refuses_the_deploy(self, tmp_path: Path) -> None:
        """The bot raises on `on`/`maybe` rather than picking a side, so the
        deploy must too — deploying for a bot that will refuse to start is worse
        than failing here, where the message is on screen."""
        result = self._resolve(tmp_path, **{self.FLAG: "on"})
        assert result.returncode == 1
        assert self.FLAG in result.stderr

    def test_other_profiles_survive(self, tmp_path: Path) -> None:
        # Only this resolver's element is owned. Clobbering the list would
        # silently drop an operator's own profile on every deploy.
        result = self._resolve(tmp_path, COMPOSE_PROFILES="ops", **{self.FLAG: "true"})
        assert result.stdout == f"ops,{self.PROFILE}"

    def test_a_stale_entry_is_removed_when_the_flag_is_off(
        self, tmp_path: Path
    ) -> None:
        """The migration path: installs that predate the derivation carry the
        profile in .env's COMPOSE_PROFILES. Flipping the flag to false has to
        override it, which works only because the export happens even when the
        resulting list is EMPTY — the process environment beats .env in compose,
        an unset variable does not."""
        result = self._resolve(
            tmp_path,
            dotenv=f"COMPOSE_PROFILES=ops,{self.PROFILE}\n",
            **{self.FLAG: "false"},
        )
        assert result.stdout == "ops"

    def test_the_profile_is_not_duplicated(self, tmp_path: Path) -> None:
        # Runs on every deploy, and build_docker.sh resolves before exec'ing
        # deploy_docker.sh, which resolves again over the exported result.
        result = self._resolve(
            tmp_path, COMPOSE_PROFILES=self.PROFILE, **{self.FLAG: "1"}
        )
        assert result.stdout == self.PROFILE

    @pytest.mark.parametrize("script", ["deploy_docker.sh", "build_docker.sh"])
    def test_both_pipelines_resolve_the_profile(self, script: str) -> None:
        """deploy_docker.sh is the only script that starts containers, so a
        missing call there is the whole feature missing; build_docker.sh calls it
        early so a garbage flag fails before the gate and the image build."""
        text = (Path(__file__).resolve().parent.parent / script).read_text()
        assert self.FUNCTION in text

    def test_the_deploy_resolves_before_it_starts_containers(self) -> None:
        # Order, not presence: an export after `docker compose up` is a no-op.
        # Anchored because the file quotes this command inside comments too,
        # and matching one of those checks an ordering nobody cares about.
        text = (Path(__file__).resolve().parent.parent / "deploy_docker.sh").read_text()
        up = re.search(r"^docker compose up -d", text, re.M)
        assert up is not None
        assert text.index(self.FUNCTION) < up.start()

    def test_the_bot_receives_the_same_flag_it_deploys_on(self) -> None:
        """The compose file must pass the flag through VALUELESSLY. Written with
        a value it would ignore .env; omitted entirely, an exported flag would
        steer the profile while the container still read .env — the two-switch
        drift this whole mechanism exists to remove, reintroduced between the
        deploy shell and the bot."""
        assert re.search(rf"^\s*- {self.FLAG}$", _compose_directives(), re.M)


class TestArchiveProfileDerivation(_FlagProfileDerivation):
    """`HISTORY_ARCHIVE_ENABLED` → the `archive` profile (postgres + db-migrate),
    plus the archive-only deploy steps: the external DSN and the migration gate."""

    FUNCTION = "resolve_archive_profile"
    FLAG = "HISTORY_ARCHIVE_ENABLED"
    PROFILE = "archive"

    def test_an_external_postgres_needs_no_tracked_file_edit(self) -> None:
        """The BOT's DSN is ${POSTGRES_URL:-<parts>}, so a URL in .env wins. The
        old instruction was to comment out that line, which conflicted on every
        `git pull`.

        Exactly one service, and that is the invariant. The bot has host
        networking, so .env's loopback DSN is right for it. The two compose-network
        one-shots must NOT take it: 127.0.0.1 inside them is themselves, and
        giving them .env's URL broke the migration with connection refused
        against a healthy database. They address postgres by service name, and
        the deploy passes a genuinely external DSN in explicitly.
        """
        overridable = re.findall(
            r"- POSTGRES_URL=\$\{POSTGRES_URL:-", _compose_directives()
        )
        assert len(overridable) == 1
        for service in ("db-migrate", "db-backfill"):
            block = _service_block(service)
            assert "POSTGRES_URL=${POSTGRES_URL" not in block, service
            assert "@postgres:5432" in block, service

    def test_every_deploy_migrates_before_it_starts_the_new_bot(self) -> None:
        """A `git pull` can bring new migrations with new code, so the deploy
        applies them — and BEFORE `up`, because the bot refuses to archive
        against a schema older than its build. Recreating the bot first would
        leave it archiving nothing until someone read the logs."""
        text = (Path(__file__).resolve().parent.parent / "deploy_docker.sh").read_text()
        # The `up` anchored to the start of a line is the COMMAND; the file also
        # quotes `docker compose up -d` inside comments, and matching one of
        # those instead made this pass on ordering it never checked.
        up = re.search(r"^docker compose up -d", text, re.M)
        migrate = re.search(r"docker compose run --rm -T .*db-migrate", text)
        assert up is not None and migrate is not None
        assert migrate.start() < up.start()

    def test_the_migration_step_is_gated_on_the_archive_being_enabled(self) -> None:
        # No archive, no database, nothing to migrate — the step must sit inside
        # the ARCHIVE_ENABLED branch, not run unconditionally.
        text = (Path(__file__).resolve().parent.parent / "deploy_docker.sh").read_text()
        branch = re.search(
            r'if \[ "\$ARCHIVE_ENABLED" -eq 1 \]; then\n(.*?)\nfi\n', text, re.S
        )
        assert branch is not None
        assert "db-migrate" in branch.group(1)

    def test_a_failed_migration_stops_the_deploy(self) -> None:
        """The gate is the point: `run --rm` reports the runner's exit status,
        and a non-zero one must leave the running bot untouched rather than
        deploy code against a schema that was not applied."""
        text = (Path(__file__).resolve().parent.parent / "deploy_docker.sh").read_text()
        assert re.search(
            r"if ! docker compose run --rm -T .*db-migrate; then(?:.|\n)*?exit 1", text
        )

    @staticmethod
    def _external_env(tmp_path: Path, dotenv: str = "", **env: str) -> str:
        """What resolve_external_postgres_env would add to a `docker compose run`."""
        root = Path(__file__).resolve().parent.parent
        shutil.copy(root / "build_common.sh", tmp_path / "build_common.sh")
        (tmp_path / ".env").write_text(dotenv)
        result = subprocess.run(
            [
                "bash",
                "-c",
                "source ./build_common.sh; resolve_external_postgres_env; "
                'printf "%s" "${EXTERNAL_PG_ENV[*]-}"',
            ],
            cwd=tmp_path,
            env={"PATH": os.environ.get("PATH", "")} | env,
            capture_output=True,
            text=True,
            check=True,
        )
        return result.stdout

    @pytest.mark.parametrize(
        "url",
        [
            "postgresql://u:p@127.0.0.1:5432/db",
            "postgresql://u:p@localhost:5432/db",
            "postgres://u:p@127.0.0.1/db",
            "postgresql://u:p@[::1]:5432/db",
            "postgresql://127.0.0.1:5432/db",
            # A literal `@` in the password: credentials are stripped to the LAST
            # one, or the host reads as `ss@127.0.0.1` and this misfires in the
            # only direction that breaks a working deployment.
            "postgresql://u:p@ss@127.0.0.1:5432/db",
        ],
    )
    def test_a_loopback_dsn_is_never_handed_to_a_container(
        self, url: str, tmp_path: Path
    ) -> None:
        """This is the regression. .env holds the HOST-form DSN — the
        host-networked bot needs one, and `just run` derives one — and passing it
        into a compose-network container points that container at itself. The
        symptom was the migration failing with connection refused while postgres
        was healthy, which reads as a database problem and is not one."""
        assert self._external_env(tmp_path, POSTGRES_URL=url) == ""

    @pytest.mark.parametrize(
        "url",
        ["postgresql://u:p@db.example.com:5432/hist", "postgresql://u:p@10.0.0.5/hist"],
    )
    def test_an_external_dsn_is_passed_through(self, url: str, tmp_path: Path) -> None:
        # Otherwise the deploy's migration gate silently migrates the BUNDLED
        # database while the bot runs against the external one — the schema
        # error surfaces later, at runtime, as a refusal to archive.
        assert (
            self._external_env(tmp_path, POSTGRES_URL=url) == f"-e POSTGRES_URL={url}"
        )

    def test_no_url_means_the_service_default_stands(self, tmp_path: Path) -> None:
        # The bundled stack, which is the common case: the compose file's own
        # service-name DSN is correct and nothing should override it.
        assert self._external_env(tmp_path) == ""

    def test_the_url_is_read_from_dotenv_too(self, tmp_path: Path) -> None:
        assert (
            self._external_env(
                tmp_path, dotenv="POSTGRES_URL=postgresql://u:p@db.example.com/hist\n"
            )
            == "-e POSTGRES_URL=postgresql://u:p@db.example.com/hist"
        )

    @pytest.mark.parametrize(
        ("path", "command"),
        [
            ("deploy_docker.sh", "docker compose run --rm -T"),
            ("justfile", "docker compose run --rm"),
        ],
    )
    def test_both_container_one_shots_resolve_the_external_dsn(
        self, path: str, command: str
    ) -> None:
        """db-migrate (deploy) and db-backfill (recipe) are the two commands that
        run this image against the archive from inside the compose network."""
        text = (Path(__file__).resolve().parent.parent / path).read_text()
        assert "resolve_external_postgres_env" in text
        assert f'{command} ${{EXTERNAL_PG_ENV[@]+"${{EXTERNAL_PG_ENV[@]}}"}}' in text

    def test_the_docs_no_longer_ship_a_second_switch(self) -> None:
        """`.env.example` is copied verbatim into .env by setup_env.sh, so a
        commented-out COMPOSE_PROFILES line there is an invitation to uncomment
        one — recreating the pair the derivation replaced."""
        example = (Path(__file__).resolve().parent.parent / ".env.example").read_text()
        assert not re.search(r"^#?\s*COMPOSE_PROFILES=", example, re.M)


class TestObservabilityProfileDerivation(_FlagProfileDerivation):
    """`OBSERVABILITY_ENABLED` → the `observability` profile (otel-lgtm), resolved
    beside the archive's on every path that starts containers."""

    FUNCTION = "resolve_observability_profile"
    FLAG = "OBSERVABILITY_ENABLED"
    PROFILE = "observability"

    _BOTH = "resolve_archive_profile; resolve_observability_profile; "

    def _resolve_both(self, tmp_path: Path, dotenv: str = "", **env: str) -> str:
        """Both resolvers in deploy order, as every caller runs them."""
        script = self._BOTH + 'printf "%s" "$COMPOSE_PROFILES"'
        result = self._resolve(tmp_path, dotenv, script, **env)
        assert result.returncode == 0, result.stderr
        return result.stdout

    def test_both_tiers_coexist(self, tmp_path: Path) -> None:
        result = self._resolve_both(
            tmp_path, HISTORY_ARCHIVE_ENABLED="true", OBSERVABILITY_ENABLED="true"
        )
        assert result == "archive,observability"

    def test_the_second_resolver_keeps_the_first_ones_removal(
        self, tmp_path: Path
    ) -> None:
        """The archive resolver exports an EMPTY list after removing a stale
        `archive`; reading that as unset would fall back to .env and put
        `archive` back on the list."""
        result = self._resolve_both(
            tmp_path,
            dotenv="COMPOSE_PROFILES=archive\nOBSERVABILITY_ENABLED=true\n",
        )
        assert result == "observability"

    @pytest.mark.parametrize(
        ("dotenv", "env"),
        [
            ("COMPOSE_PROFILES=metrics\n", {}),
            ("", {"COMPOSE_PROFILES": "ops,metrics"}),
            (
                "COMPOSE_PROFILES=metrics\nOBSERVABILITY_ENABLED=true\n",
                {"OBSERVABILITY_ENABLED": "false"},
            ),
        ],
    )
    def test_metrics_without_the_flag_refuses(
        self, tmp_path: Path, dotenv: str, env: dict[str, str]
    ) -> None:
        """otelcol-metrics pushes into otel-lgtm, which only the flag deploys, so
        `metrics` alone would run a sidecar with nowhere to send. From .env or the
        process environment alike, and the environment's `false` wins."""
        result = self._resolve(tmp_path, dotenv, self._BOTH + "echo deployed", **env)
        assert result.returncode == 1
        assert "deployed" not in result.stdout
        assert "OBSERVABILITY_ENABLED=true" in result.stderr
        assert "remove `metrics`" in result.stderr

    def test_metrics_with_the_flag_deploys_both(self, tmp_path: Path) -> None:
        result = self._resolve_both(
            tmp_path, "COMPOSE_PROFILES=metrics\nOBSERVABILITY_ENABLED=true\n"
        )
        assert result == "metrics,observability"

    def test_the_password_preflight_keeps_the_archive_removal(
        self, tmp_path: Path
    ) -> None:
        """A stale `archive` in .env, removed by the resolver, must not trip the
        default-password warning for a Postgres this deploy does not run."""
        dotenv = "COMPOSE_PROFILES=archive\nHISTORY_ARCHIVE_ENABLED=false\n"
        script = self._BOTH + "warn_default_postgres_password"
        result = self._resolve(tmp_path, dotenv, script)
        assert result.returncode == 0
        assert "POSTGRES_PASSWORD" not in result.stderr
        # Control: the same .env with the archive enabled does warn.
        enabled = self._resolve(
            tmp_path, dotenv, script, HISTORY_ARCHIVE_ENABLED="true"
        )
        assert "POSTGRES_PASSWORD is unset" in enabled.stderr

    @pytest.mark.parametrize("recipe", ["services", "compose"])
    def test_the_compose_recipes_resolve_it(self, recipe: str) -> None:
        justfile = (Path(__file__).resolve().parent.parent / "justfile").read_text()
        body = re.search(rf"^{recipe}\b.*:\n((?:    .*\n|\n)*)", justfile, re.M)
        assert body is not None, recipe
        assert "resolve_observability_profile" in body.group(1)


class TestSetupEnvTightensTheEnvFile:
    """setup_env.sh is the escape hatch from the shared default, so the file it
    writes the replacement into must not be world-readable.

    Run rather than grepped, unlike the drift checks above: the behaviour is an
    interaction between `stat`, `chmod` and `mv` across two platforms' stat
    spellings, which no source-text assertion pins. Copied into a tmpdir first —
    the script `cd`s to its own directory and would otherwise rewrite the real .env.
    """

    @staticmethod
    def _run(mode: int, tmp_path: Path) -> int:
        root = Path(__file__).resolve().parent.parent
        for name in ("setup_env.sh", "build_common.sh", ".env.example"):
            shutil.copy(root / name, tmp_path / name)
        env = tmp_path / ".env"
        env.write_text("DISCORD_TOKEN=x\n")
        env.chmod(mode)
        subprocess.run(
            ["bash", str(tmp_path / "setup_env.sh"), "--force"],
            check=True,
            capture_output=True,
        )
        assert "POSTGRES_PASSWORD=" in env.read_text()
        return env.stat().st_mode & 0o777

    def test_a_hand_made_world_readable_env_is_narrowed(self, tmp_path: Path) -> None:
        # `cp .env.example .env` by hand lands at 644 under the usual umask, and
        # this script is what then writes a freshly generated credential into it.
        assert self._run(0o644, tmp_path) == 0o600

    def test_a_stricter_mode_survives(self, tmp_path: Path) -> None:
        # Narrowing only: go-rwx clears bits and never sets them, so an operator
        # who chose 400 keeps 400.
        assert self._run(0o400, tmp_path) == 0o400


class TestDebugPrometheusUrl:
    """The opt-in knob behind -debug's container-metrics row. Unset is the
    feature being off, not a misconfiguration."""

    def test_unset_is_none(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("DEBUG_PROMETHEUS_URL", raising=False)
        assert debug_prometheus_url() is None

    def test_empty_reads_as_unset(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """The bare `KEY=` shape .env models elsewhere, and compose interpolates
        an unset variable to exactly that."""
        monkeypatch.setenv("DEBUG_PROMETHEUS_URL", "   ")
        assert debug_prometheus_url() is None

    def test_returns_the_configured_url(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("DEBUG_PROMETHEUS_URL", " http://localhost:9090 ")
        assert debug_prometheus_url() == "http://localhost:9090"


class TestBotKnobDeclarations:
    """The names -settings may override, and what the registry asserts against."""

    def test_every_baseline_is_of_its_knobs_kind(self) -> None:
        for field, knob in config.KNOBS.items():
            assert type(knob.baseline) is knob.kind, field

    def test_the_count_knobs(self) -> None:
        counts = {field for field, knob in config.KNOBS.items() if knob.kind is int}
        assert counts == {
            "play_inflight_max",
            "play_resolve_concurrency",
            "short_link_concurrency",
        }

    def test_baseline_is_read_at_call_time(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setitem(config._BASELINES, "PING_TICK_SECS", 2.5)
        assert config.ping_tick_secs.baseline == 2.5

    @pytest.mark.parametrize(
        ("knob", "floor"),
        [
            ("NOW_PLAYING_UPDATE_INTERVAL_SECS", 1.0),
            ("HEARTBEAT_INTERVAL_SECS", 0.5),
            ("STREAM_PROBE_TIMEOUT_SECS", 0.1),
            ("PING_TICK_SECS", 0.05),
            ("PLAY_INFLIGHT_MAX", 1),
        ],
    )
    def test_floor_is_the_minimum_the_parse_enforced(
        self, knob: str, floor: float
    ) -> None:
        assert config.KNOBS[knob.lower()].floor == floor


class TestKnobHandle:
    """A knob is a handle: the name, the kind and the floor. Its values are held by
    the module, which is what lets a handle outlive a reload."""

    def test_a_handle_names_its_variable_field_kind_and_floor(self) -> None:
        knob = config.play_inflight_max
        assert (knob.env, knob.field) == ("PLAY_INFLIGHT_MAX", "play_inflight_max")
        assert knob.kind is int
        assert knob.floor == 1
        assert config.KNOBS[knob.field] is knob

    def test_every_handle_is_the_module_global_named_as_its_field(self) -> None:
        assert len(config.KNOBS) == 18
        for field, knob in config.KNOBS.items():
            assert getattr(config, field) is knob, field

    def test_a_dependent_floor_reads_the_baselines_it_is_built_from(self) -> None:
        assert config.queue_progress_max_secs.floor == (
            config.queue_progress_delay_secs.baseline
            + config.queue_progress_tick_secs.baseline
        )

    def test_a_handle_held_across_a_reload_reads_the_reloaded_module(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The -settings registry holds handles built at its own import, and this
        suite reloads config under it."""
        held = config.heartbeat_interval_secs
        # Read first: a handle that kept what it read would pass a test that only
        # reads afterwards.
        assert (held.baseline, held()) == (3.0, 3.0)
        monkeypatch.setenv("HEARTBEAT_INTERVAL_SECS", "4.0")
        try:
            importlib.reload(config)
            assert held is not config.heartbeat_interval_secs
            assert held.baseline == 4.0
            config.heartbeat_interval_secs.set_override(9.0)
            assert (held(), held.override()) == (9.0, 9.0)
            held.clear_override()
            assert config.heartbeat_interval_secs() == 4.0
        finally:
            monkeypatch.delenv("HEARTBEAT_INTERVAL_SECS")
            importlib.reload(config)


class TestBotKnobOverrides:
    """The override maps behind -settings bot. Tests set a knob through
    set_override, which type-checks the value; conftest clears every override after
    each test."""

    @pytest.mark.parametrize("field", sorted(config.KNOBS))
    def test_each_knob_returns_the_override_then_the_baseline(self, field: str) -> None:
        knob = cast(config.Knob[float], config.KNOBS[field])
        assert knob() == knob.baseline
        value = knob.kind(knob.baseline + 1)
        knob.set_override(value)
        assert (knob(), knob.override()) == (value, value)
        assert type(knob()) is knob.kind
        knob.clear_override()
        assert knob() == knob.baseline
        assert knob.override() is None

    def test_the_baseline_is_read_at_call_time(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setitem(config._BASELINES, "PING_TICK_SECS", 2.5)
        assert config.ping_tick_secs() == 2.5

    def test_an_int_knob_refuses_a_float_and_a_bool(self) -> None:
        with pytest.raises(TypeError):
            config.play_inflight_max.set_override(2.5)  # pyright: ignore[reportArgumentType]
        with pytest.raises(TypeError):
            config.play_inflight_max.set_override(True)
        assert config.play_inflight_max.override() is None

    def test_a_float_knob_takes_an_int_as_a_float_and_refuses_a_bool(self) -> None:
        config.ping_tick_secs.set_override(2)
        assert type(config.ping_tick_secs()) is float
        with pytest.raises(TypeError):
            config.ping_tick_secs.set_override(True)

    def test_no_bounds_are_checked(self) -> None:
        """The registry owns the bounds; tests drive sub-floor values through here."""
        config.ping_tick_secs.set_override(0.0)
        assert config.ping_tick_secs() == 0.0

    def test_an_int_knob_keeps_its_type(self) -> None:
        config.play_resolve_concurrency.set_override(3)
        assert type(config.play_resolve_concurrency()) is int
        assert type(config.play_resolve_concurrency()) is int

    def test_a_reload_drops_every_override(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Both maps are rebound empty and the baselines re-parsed, so no captured
        value goes stale. An accessor imported by name before the reload still
        reads the reloaded module."""
        import importlib

        accessor = config.heartbeat_interval_secs
        config.heartbeat_interval_secs.set_override(9.0)
        monkeypatch.setenv("HEARTBEAT_INTERVAL_SECS", "4.0")
        try:
            importlib.reload(config)
            assert config.heartbeat_interval_secs.override() is None
            assert accessor() == 4.0
        finally:
            monkeypatch.delenv("HEARTBEAT_INTERVAL_SECS")
            importlib.reload(config)


class TestBotSettingsOverridesIgnored:
    @pytest.mark.parametrize(
        ("raw", "ignored"),
        [(None, False), ("", False), ("apply", False), (" Ignore ", True)],
    )
    def test_the_accepted_values(
        self, monkeypatch: pytest.MonkeyPatch, raw: Optional[str], ignored: bool
    ) -> None:
        if raw is None:
            monkeypatch.delenv("BOT_SETTINGS_OVERRIDES", raising=False)
        else:
            monkeypatch.setenv("BOT_SETTINGS_OVERRIDES", raw)
        assert config.bot_settings_overrides_ignored() is ignored

    @pytest.mark.parametrize("raw", ["true", "ignored", "off"])
    def test_anything_else_raises_naming_the_variable(
        self, monkeypatch: pytest.MonkeyPatch, raw: str
    ) -> None:
        monkeypatch.setenv("BOT_SETTINGS_OVERRIDES", raw)
        with pytest.raises(ValueError, match="BOT_SETTINGS_OVERRIDES"):
            config.bot_settings_overrides_ignored()


class TestLivenessInterval:
    """The touch cadence is refused at import outside 1-60s, so a value that would
    spin the loop or outlast the HEALTHCHECK's 90s staleness window never runs."""

    @pytest.fixture(autouse=True)
    def _restore(self, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
        """Undo BEFORE the reload, as TestPlayBounds does: teardown runs ahead of
        monkeypatch's own, so a reload here would re-read the value under test."""
        yield
        monkeypatch.undo()
        importlib.reload(config)

    @staticmethod
    def _reload(monkeypatch: pytest.MonkeyPatch) -> ModuleType:
        monkeypatch.setenv("ENVIRONMENT", "development")
        return importlib.reload(config)

    @pytest.mark.parametrize("raw", [None, "", "   "])
    def test_unset_or_empty_is_the_default(
        self, raw: Optional[str], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        if raw is None:
            monkeypatch.delenv("LIVENESS_INTERVAL_SECS", raising=False)
        else:
            monkeypatch.setenv("LIVENESS_INTERVAL_SECS", raw)
        assert self._reload(monkeypatch).LIVENESS_INTERVAL_SECS == 15.0

    @pytest.mark.parametrize(
        ("raw", "message"),
        [("0.5", ">= 1.0"), ("0", ">= 1.0"), ("61", "<= 60.0"), ("90", "<= 60.0")],
    )
    def test_outside_the_bounds_refuses_startup(
        self, raw: str, message: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("LIVENESS_INTERVAL_SECS", raw)
        with pytest.raises(
            ValueError,
            match=f"LIVENESS_INTERVAL_SECS must be {re.escape(message)}",
        ):
            self._reload(monkeypatch)

    @pytest.mark.parametrize(
        ("raw", "message"),
        [("nan", "a finite number"), ("inf", "a finite number"), ("3s", "a number")],
    )
    def test_non_finite_or_garbage_names_the_variable(
        self, raw: str, message: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("LIVENESS_INTERVAL_SECS", raw)
        with pytest.raises(
            ValueError, match=f"LIVENESS_INTERVAL_SECS must be {message}"
        ):
            self._reload(monkeypatch)


class TestGuildReadyTimeout:
    """The shard-ready wait is refused at import outside 0.1-10s. It is charged to
    every start, so a stray `50` for `5.0` would make startup look wedged."""

    @pytest.fixture(autouse=True)
    def _restore(self, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
        """Undo BEFORE the reload, as TestLivenessInterval does: teardown runs ahead
        of monkeypatch's own, so a reload here would re-read the value under test."""
        yield
        monkeypatch.undo()
        importlib.reload(config)

    @staticmethod
    def _reload(monkeypatch: pytest.MonkeyPatch) -> ModuleType:
        monkeypatch.setenv("ENVIRONMENT", "development")
        return importlib.reload(config)

    @pytest.mark.parametrize("raw", [None, "", "   "])
    def test_unset_or_empty_is_the_default(
        self, raw: Optional[str], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        if raw is None:
            monkeypatch.delenv("GUILD_READY_TIMEOUT_SECS", raising=False)
        else:
            monkeypatch.setenv("GUILD_READY_TIMEOUT_SECS", raw)
        assert self._reload(monkeypatch).GUILD_READY_TIMEOUT_SECS == 0.5

    @pytest.mark.parametrize(
        ("raw", "message"),
        [("0", ">= 0.1"), ("0.05", ">= 0.1"), ("11", "<= 10.0"), ("50", "<= 10.0")],
    )
    def test_outside_the_bounds_refuses_startup(
        self, raw: str, message: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("GUILD_READY_TIMEOUT_SECS", raw)
        with pytest.raises(
            ValueError,
            match=f"GUILD_READY_TIMEOUT_SECS must be {re.escape(message)}",
        ):
            self._reload(monkeypatch)

    @pytest.mark.parametrize(
        ("raw", "message"),
        [("nan", "a finite number"), ("inf", "a finite number"), ("2s", "a number")],
    )
    def test_non_finite_or_garbage_names_the_variable(
        self, raw: str, message: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("GUILD_READY_TIMEOUT_SECS", raw)
        with pytest.raises(
            ValueError, match=f"GUILD_READY_TIMEOUT_SECS must be {message}"
        ):
            self._reload(monkeypatch)

    def test_a_raised_value_is_accepted(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """The documented response to a guild missing from bot.guilds at on_ready is
        to raise this, so the library's own 2.0 has to be reachable."""
        monkeypatch.setenv("GUILD_READY_TIMEOUT_SECS", "2.0")
        assert self._reload(monkeypatch).GUILD_READY_TIMEOUT_SECS == 2.0
