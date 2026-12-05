"""`keel serve` tells the operator when its own profile has stopped cycling (#1027).

#1024's outage, as data: the live agent hung inside one Coinbase read on 2026-11-21 and launchd
skipped every later trigger because the hung instance was still alive. The wrapper's own
escalation never ran again -- a process that never exits never fails -- so nothing said anything
for 13 days, while `keel doctor` would have reported the stall to anyone who typed it.

The watch lives in `keel serve` because serve is the one process that is up while the agent's job
is wedged. It judges with doctor's own `collect_profiles` rows and doctor's own WARN threshold, so
"stalled" has one definition, and every collaborator that touches the machine (launchd, the
plists, osascript, the clock) is injected here.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from keel.commands import stall_watch
from keel.commands.doctor import STALL_WARN_INTERVALS, ProfileHealth

DAY = 86_400
NOW = 1_800_000_000
LIVE_DB = "keel-live.db"


def _profile(
    *,
    label: str = "com.keel.live",
    db_file: str = LIVE_DB,
    scheduled: bool | None = True,
    last_cycle_ts: int | None,
    cadence_sec: int = DAY,
) -> ProfileHealth:
    return ProfileHealth(
        label=label,
        runner="keel-live-run.sh",
        db_file=db_file,
        scheduled=scheduled,
        last_cycle_ts=last_cycle_ts,
        cadence_sec=cadence_sec,
    )


class _Clock:
    def __init__(self, now: int) -> None:
        self.now = now

    def __call__(self) -> float:
        return float(self.now)


def _watch(
    profiles: list[ProfileHealth], clock: _Clock, *, db_file: str = LIVE_DB
) -> tuple[stall_watch.StallWatch, list[str], list[Any]]:
    """A watch over `profiles` whose notifier and profile collector are recorded."""
    sent: list[str] = []
    collected: list[Any] = []

    def collect(deployment_dir: Path, loaded: Any, now_ts: int):
        collected.append((deployment_dir, loaded, now_ts))
        return list(profiles), []

    watch = stall_watch.StallWatch(
        Path("/deploy"),
        db_file,
        notify=sent.append,
        collect=collect,
        loaded_labels=lambda: frozenset({"com.keel.live"}),
        clock=clock,
    )
    return watch, sent, collected


STALE = NOW - (STALL_WARN_INTERVALS * DAY + 1)


def test_a_stalled_scheduled_profile_notifies_once_naming_it_and_its_age() -> None:
    clock = _Clock(NOW)
    watch, sent, collected = _watch([_profile(last_cycle_ts=STALE)], clock)

    watch.check()
    clock.now += 900
    watch.check()

    assert len(collected) == 2, "the collector never ran -- the assertions below prove nothing"
    assert collected[0] == (Path("/deploy"), frozenset({"com.keel.live"}), NOW)
    assert len(sent) == 1
    assert "com.keel.live" in sent[0]
    assert "2d" in sent[0]


def test_it_reminds_again_after_a_day_while_still_stalled() -> None:
    clock = _Clock(NOW)
    watch, sent, _ = _watch([_profile(last_cycle_ts=STALE)], clock)

    watch.check()
    clock.now += stall_watch.REALERT_SEC - 1
    watch.check()
    assert len(sent) == 1
    clock.now += 1
    watch.check()
    assert len(sent) == 2


def test_the_threshold_is_doctors_warn_not_a_second_definition() -> None:
    """Exactly `STALL_WARN_INTERVALS` cadences is not yet a stall; one second past it is."""
    at_edge = _Clock(NOW)
    watch, sent, _ = _watch([_profile(last_cycle_ts=NOW - STALL_WARN_INTERVALS * DAY)], at_edge)
    watch.check()
    assert sent == []

    past = _Clock(NOW)
    watch, sent, _ = _watch([_profile(last_cycle_ts=STALE)], past)
    watch.check()
    assert len(sent) == 1


def test_a_legitimate_late_catch_up_cycle_does_not_alert() -> None:
    """Why not 26h: the live wrapper catches up all UTC day, so a cycle at 01:20 one day and,
    after a machine that was off, at 23:20 the next is 46h apart and entirely healthy."""
    clock = _Clock(NOW)
    watch, sent, _ = _watch([_profile(last_cycle_ts=NOW - 46 * 3600)], clock)
    watch.check()
    assert sent == []


def test_a_profile_not_loaded_in_launchd_is_never_alerted() -> None:
    """paper-hourly was unloaded on purpose (2026-09-26) while its serve kept running; an
    unloaded job is doctor's `profile.scheduled` finding, not a stall to page about."""
    clock = _Clock(NOW)
    for scheduled in (False, None):
        watch, sent, _ = _watch([_profile(scheduled=scheduled, last_cycle_ts=STALE)], clock)
        watch.check()
        assert sent == [], f"scheduled={scheduled} alerted"


def test_it_watches_only_its_own_profile() -> None:
    """Four serves run, one per profile; each must speak only for its own database, or one
    stall becomes four notifications."""
    clock = _Clock(NOW)
    other = _profile(label="com.keel.paperforward", db_file="keel.db", last_cycle_ts=STALE)
    mine = _profile(last_cycle_ts=NOW - 100)
    watch, sent, _ = _watch([other, mine], clock)
    watch.check()
    assert sent == []


def test_a_scheduled_profile_that_never_cycled_alerts() -> None:
    clock = _Clock(NOW)
    watch, sent, _ = _watch([_profile(last_cycle_ts=None)], clock)
    watch.check()
    assert len(sent) == 1
    assert "com.keel.live" in sent[0]


def test_recovery_resets_so_the_next_stall_alerts_at_once() -> None:
    clock = _Clock(NOW)
    profile = [_profile(last_cycle_ts=STALE)]
    watch, sent, _ = _watch(profile, clock)
    watch.check()
    profile[0] = _profile(last_cycle_ts=NOW + 600)
    clock.now += 900
    watch.check()
    profile[0] = _profile(last_cycle_ts=clock.now - (STALL_WARN_INTERVALS * DAY + 1))
    clock.now += 900
    watch.check()
    assert len(sent) == 2


def test_a_failing_check_never_raises_into_serve() -> None:
    def broken(*_args: Any) -> Any:
        raise OSError("plist unreadable")

    sent: list[str] = []
    watch = stall_watch.StallWatch(
        Path("/deploy"),
        LIVE_DB,
        notify=sent.append,
        collect=broken,
        loaded_labels=lambda: frozenset(),
        clock=_Clock(NOW),
    )
    watch.check()
    assert sent == []


def test_the_macos_notifier_passes_the_message_as_an_argument_not_as_script(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A label or path in the message must never be able to become AppleScript."""
    calls: list[list[str]] = []
    monkeypatch.setattr(stall_watch.subprocess, "run", lambda argv, **_kw: calls.append(list(argv)))
    message = 'com.keel.live: "quoted" end tell'

    stall_watch.macos_notify(message)

    assert len(calls) == 1
    argv = calls[0]
    assert argv[0] == "/usr/bin/osascript"
    assert argv[-1] == message
    script = " ".join(argv[:-1])
    assert message not in script


def test_serve_starts_the_watch_for_its_own_db_and_stops_it_on_exit(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from keel.web import server as web_server
    from keel.web.security import new_session_token

    started: list[Any] = []

    class _Handle:
        def __init__(self) -> None:
            self.stopped = 0

        def stop(self) -> None:
            self.stopped += 1

    handle = _Handle()

    def fake_start(cfg: Any) -> _Handle:
        started.append(cfg)
        return handle

    class _Stub:
        server_address = ("127.0.0.1", 8765)
        RequestHandlerClass = type("H", (), {"cfg": None})

        def serve_forever(self) -> None:
            assert len(started) == 1, "the watch was not running while serve was"
            raise KeyboardInterrupt

        def server_close(self) -> None:
            return None

    monkeypatch.setattr(web_server, "ensure_schema", lambda _p: None)
    monkeypatch.setattr(web_server, "build_server", lambda _cfg: _Stub())
    monkeypatch.setattr(stall_watch, "start", fake_start)
    cfg = web_server.ServeConfig(
        host="127.0.0.1",
        port=8765,
        token=new_session_token(),
        db_path=str(tmp_path / LIVE_DB),
        config_path=str(tmp_path / "config.live-sandbox.yaml"),
    )

    assert web_server.serve(cfg, echo=lambda _l: None) == 0
    assert len(started) == 1
    assert started[0].db_path == cfg.db_path
    assert handle.stopped == 1


def test_start_does_not_watch_from_a_source_checkout(tmp_path: Path) -> None:
    """The repo tracks the same `com.keel.*.plist` files the deployment loads, so a dev
    `keel serve` would read launchd's real jobs against the repo's stale databases and alert
    falsely. Only a release install is a deployment."""
    from types import SimpleNamespace

    cfg = SimpleNamespace(
        db_path=str(tmp_path / LIVE_DB),
        config_path=str(tmp_path / "c.yaml"),
        build_info=SimpleNamespace(source="checkout"),
    )
    assert stall_watch.start(cfg) is None
