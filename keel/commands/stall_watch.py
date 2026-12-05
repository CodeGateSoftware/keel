"""Tell the operator when `keel serve`'s own profile has stopped cycling (#1027).

**Why it lives in serve.** On 2026-11-21 the live agent hung inside one Coinbase read (#1024).
launchd will not start a job whose previous instance is still alive, so every later trigger was
skipped -- and the wrapper's escalation never ran again either, because a process that never
exits never fails. Nothing said anything for 13 days. The alarm for "the job is not running"
cannot live in the job; `keel serve` is the process that stays up beside it, one per profile.

**One definition of stalled.** The profile rows come from doctor's own `collect_profiles`, and
the threshold is doctor's `STALL_WARN_INTERVALS` x the profile's own cadence: for the daily live
profile, 48h, i.e. a whole UTC day missed. Not a flat 26h: the live wrapper catches up all UTC
day, so a cycle at 01:20 and, after a machine that was off, the next at 23:20 the FOLLOWING day
are 46h apart and healthy. An alarm that fires on a healthy catch-up trains the operator to ignore
it -- see `doctor._runner_cadence_sec` for that failure mode in doctor's own history.

**What it does not page about.** A profile launchd has no job for (`scheduled is not True`):
that is doctor's `profile.scheduled` finding, and it is also how a profile is deliberately
decommissioned (paper-hourly, 2026-09-26) while its serve keeps running. Only this serve's OWN
profile -- the one whose database is its `--db` -- so four serves never send one stall four
times. And never from a source checkout: the repo tracks the same plists the deployment loads,
so a dev serve would judge launchd's real jobs against the repo's stale databases.

The watch reads only: doctor's collector opens each database `query_only`, and `launchctl list`
changes nothing. A failing check is logged and swallowed -- the console must never go down
because its watchdog could not read a plist.
"""

from __future__ import annotations

import logging
import subprocess
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from keel_core.telemetry import log_exception

from keel.commands.doctor import (
    STALL_WARN_INTERVALS,
    ProfileHealth,
    _human_duration,
    _loaded_launchd_labels,
    collect_profiles,
)

logger = logging.getLogger("keel.commands.stall_watch")

#: How often serve re-checks its profile. The stall threshold is two days on the live profile;
#: fifteen minutes of detection latency on top of that is immaterial, and the check is cheap.
CHECK_INTERVAL_SEC = 900

#: While a profile stays stalled, remind at most once a day: one notification per stall would be
#: missed by an operator away for the day it fired, one per check would be noise.
REALERT_SEC = 86_400


def stall_message(profile: ProfileHealth, now_ts: int) -> str | None:
    """The notification for `profile`, or `None` when it is not a stall this watch reports."""
    if profile.scheduled is not True:
        return None
    if profile.last_cycle_ts is None:
        return (
            f"{profile.label}: no completed cycle on record. "
            "The agent may be hung or not running -- run `keel doctor`."
        )
    age = now_ts - profile.last_cycle_ts
    if age <= STALL_WARN_INTERVALS * profile.cadence_sec:
        return None
    return (
        f"{profile.label}: last cycle {_human_duration(age)} ago "
        f"(cadence {_human_duration(profile.cadence_sec)}). "
        "The agent may be hung or not running -- run `keel doctor`."
    )


Collect = Callable[
    [Path, frozenset[str] | None, int], tuple[list[ProfileHealth], list[dict[str, str]]]
]


class StallWatch:
    """One serve's watch over its own profile. `check()` is one tick; `start()` runs the loop."""

    def __init__(
        self,
        deployment_dir: Path,
        db_file: str,
        *,
        notify: Callable[[str], None],
        collect: Collect = collect_profiles,
        loaded_labels: Callable[[], frozenset[str] | None] = _loaded_launchd_labels,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._dir = deployment_dir
        self._db_file = db_file
        self._notify = notify
        self._collect = collect
        self._loaded_labels = loaded_labels
        self._clock = clock
        self._last_alert: dict[str, int] = {}

    def check(self) -> None:
        try:
            self._check()
        except Exception:  # noqa: BLE001 -- a watchdog that cannot read must not stop serve
            log_exception(logger, "stall_watch.check_failed", db_file=self._db_file)

    def _check(self) -> None:
        now_ts = int(self._clock())
        profiles, _unreadable = self._collect(self._dir, self._loaded_labels(), now_ts)
        for profile in profiles:
            if profile.db_file != self._db_file:
                continue
            message = stall_message(profile, now_ts)
            if message is None:
                # Recovered (or never stalled): the next stall is news and alerts at once.
                self._last_alert.pop(profile.label, None)
                continue
            last = self._last_alert.get(profile.label)
            if last is not None and now_ts - last < REALERT_SEC:
                continue
            self._notify(message)
            self._last_alert[profile.label] = now_ts


def macos_notify(message: str) -> None:
    """A macOS notification carrying `message`, handed to AppleScript as an ARGUMENT -- never
    spliced into the script, so nothing in a label or path can become code. Best-effort: a
    notification that cannot be shown must not take anything else down with it."""
    try:
        subprocess.run(
            [
                "/usr/bin/osascript",
                "-e",
                "on run argv",
                "-e",
                'display notification (item 1 of argv) with title "keel" '
                'subtitle "profile stalled" sound name "Glass"',
                "-e",
                "end run",
                message,
            ],
            capture_output=True,
            timeout=10,
            check=False,
        )
    except Exception:  # noqa: BLE001 -- see the docstring
        log_exception(logger, "stall_watch.notify_failed")


class Handle:
    """A running watch. `stop()` ends the loop; the thread is a daemon either way."""

    def __init__(self, stop_event: threading.Event, thread: threading.Thread) -> None:
        self._stop_event = stop_event
        self.thread = thread

    def stop(self) -> None:
        self._stop_event.set()


def start(cfg: Any) -> Handle | None:
    """Start watching `cfg`'s own profile, or `None` when this serve is not a deployment's.

    The first check runs one `CHECK_INTERVAL_SEC` after start, not at once: a serve that a test,
    or a quick restart, brings up and down again never touches launchd or the notifier."""
    build = getattr(cfg, "build_info", None)
    if getattr(build, "source", None) != "release":
        return None
    watch = StallWatch(
        Path(cfg.config_path).resolve().parent,
        Path(cfg.db_path).name,
        notify=macos_notify,
    )
    stop_event = threading.Event()

    def loop() -> None:
        while not stop_event.wait(CHECK_INTERVAL_SEC):
            watch.check()

    thread = threading.Thread(target=loop, name="keel-stall-watch", daemon=True)
    thread.start()
    return Handle(stop_event, thread)
