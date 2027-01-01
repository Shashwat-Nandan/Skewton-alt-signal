"""scripts/retry_pair_screen.py: the live pair list must catch up with a late NSE
file, without being rewritten while the runners use it."""
import os
import re
import sys
from datetime import date, datetime
from pathlib import Path

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

from scripts import retry_pair_screen as rps

REPO = Path(__file__).resolve().parent.parent
HOLIDAYS = {date(2026, 12, 25)}
EVENING = datetime(2026, 12, 28, 20, 15)        # Monday
MORNING = datetime(2026, 12, 29, 7, 0)


@pytest.fixture
def host(tmp_path, monkeypatch):
    """A cache with Monday 28 Dec as a broker fallback and an older pair list."""
    raw = tmp_path / "bhavcopy_raw"
    raw.mkdir()
    monkeypatch.setattr(rps.fb, "CACHE_DIR", tmp_path)
    monkeypatch.setattr(rps.fb, "RAW_DIR", raw)
    monkeypatch.setattr(rps.fb, "load_holidays", lambda: HOLIDAYS)

    class Host:
        file = raw / "bhavcopy_fo_20261228.parquet"
        marker = file.with_suffix(".broker-fallback")
        listed = tmp_path / "pair_candidates_persistent.csv"
        published, asked, screens, code = False, [], 0, 0
        rebuilds = True         # False: the screen ran but left the list as it was

        def nse_arrives(self, at=2000):
            self.file.write_text("nse")
            os.utime(self.file, (at, at))
            self.marker.unlink(missing_ok=True)

    h = Host()
    h.asked = []
    h.file.write_text("kotak")
    h.marker.write_text("x")
    h.listed.write_text("old")
    os.utime(h.listed, (1000, 1000))

    def download(day, session):
        h.asked.append(day.date())
        if h.published:
            h.nse_arrives()

    def screen(cmd):
        h.screens += 1
        if h.rebuilds:
            os.utime(h.listed, (3000, 3000))
        return type("R", (), {"returncode": h.code})()
    monkeypatch.setattr(rps.fb, "_download_bhavcopy", download)
    monkeypatch.setattr(rps.subprocess, "run", screen)
    return h


def test_a_late_file_is_fetched_and_screened_once(host):
    """2026-12-28: NSE published at 19:29. The 20:15 run must rebuild the list,
    and the later runs must not spend another ten minutes on the same file."""
    host.published = True
    assert rps.run(EVENING, "screen") == 0
    assert host.asked == [date(2026, 12, 28)] and host.screens == 1
    assert rps.run(EVENING.replace(hour=23), "screen") == 0
    assert rps.run(MORNING, "screen") == 0
    assert host.screens == 1


def test_a_fallback_day_is_never_screened_as_nse(host):
    """The Kotak stand-in covers some NIFTY 50 names only, and the live list
    leaves it out: re-running the screen on it would change nothing."""
    assert rps.run(EVENING, "screen") == 0
    assert host.screens == 0


def test_still_missing_in_the_morning_is_an_alert(host):
    """The last retry before the open. Silence here is what let the live runner
    meet a 5-day-old list on 2026-12-29."""
    assert rps.run(MORNING, "screen") == 1
    assert host.asked == [date(2026, 12, 28)] and host.screens == 0


def test_a_screen_that_died_after_the_download_is_retried(host):
    """The file being in the cache is not proof that the list used it."""
    host.nse_arrives()
    host.code = 1
    assert rps.run(EVENING, "screen") == 1      # and its failure is not hidden
    assert host.screens == 1 and host.asked == []


@pytest.mark.parametrize("hhmm", [(8, 15), (9, 20), (17, 59)])
def test_never_rewrites_the_lists_near_or_in_market_hours(host, hhmm):
    """Persistent=true fires a missed run at boot. A reboot at 09:20 must not
    swap the pair list under the live book, but the owner must hear that the list
    is behind: silence is how 2026-12-29 happened (PR #46 review)."""
    host.published = True
    at = datetime(2026, 12, 29, *hhmm)
    assert rps.run(at, "screen") == 1                       # file still a fallback
    host.nse_arrives()
    assert rps.run(at, "screen") == 1                       # in, but not screened
    os.utime(host.listed, (3000, 3000))
    assert rps.run(at, "screen") == 0                       # up to date: no false alert
    assert host.screens == 0 and host.asked == []


def test_a_screen_that_cannot_judge_is_not_repeated_all_night(host):
    """It fails and leaves the old list on purpose, so the list stays older than
    the file: every run repeated ten minutes of work and the alert."""
    host.nse_arrives()
    host.code, host.rebuilds = 1, False
    codes = [rps.run(EVENING.replace(hour=h), "screen") for h in (20, 21, 23)]
    codes.append(rps.run(MORNING, "screen"))
    assert codes == [1, 1, 0, 0] and host.screens == rps.MAX_TRIES == 2
    # The next session's file is a new input: screened as usual.
    host.code, host.rebuilds = 0, True
    host.nse_arrives(at=2500)
    assert rps.run(MORNING, "screen") == 0 and host.screens == 3


def test_a_damaged_tries_file_does_not_stop_the_retry(host):
    host.nse_arrives()
    (rps.fb.CACHE_DIR / rps.TRIES).write_text("{")
    assert rps.run(EVENING, "screen") == 0 and host.screens == 1


@pytest.mark.parametrize("now, want", [
    (datetime(2026, 12, 28, 18, 0), date(2026, 12, 28)),
    (datetime(2026, 12, 28, 7, 0), date(2026, 12, 24)),     # Fri holiday + weekend
    (datetime(2026, 12, 25, 20, 15), date(2026, 12, 24)),   # holiday evening
    (datetime(2026, 12, 26, 7, 0), date(2026, 12, 24)),     # Saturday
    (datetime(2027, 1, 2, 7, 0), date(2027, 1, 1)),
])
def test_latest_session(now, want):
    """Asking for a day NSE never publishes would alert every such morning."""
    assert rps.latest_session(now, HOLIDAYS) == want


def test_timer_runs_fit_the_script_and_the_runners():
    """Each run must be able to do its work: past the 19:00 screen's 45 minutes,
    and early enough that a full screen ends before the 09:05 runner."""
    timer = (REPO / "deploy/screen-pairs-retry.timer").read_text()
    times = [(int(h), int(m)) for h, m in re.findall(r"^OnCalendar=.* (\d\d):(\d\d):00 Asia/Kolkata$",
                                                     timer, re.M)]
    assert len(times) == 4
    for h, m in times:
        assert (h, m) >= (19, 50) or (h, m) < (rps.LAST_START.hour, rps.LAST_START.minute)
    assert any(h < 9 for h, _ in times)
    service = (REPO / "deploy/screen-pairs-retry.service").read_text()
    assert "TimeoutStartSec=45min" in service and "OnFailure=notify-failure@%n.service" in service
    # After a reboot both timers fire at once (PR #46 review).
    assert re.search(r"^After=.*\bscreen-pairs\.service", service, re.M)


@pytest.fixture
def screen_script(tmp_path):
    """Run the checked-in screen script with a fake python and clock."""
    import subprocess
    (tmp_path / "data_cache").mkdir()
    (tmp_path / ".venv/bin").mkdir(parents=True)
    (tmp_path / "bin").mkdir()
    calls = tmp_path / "calls"
    py = tmp_path / ".venv/bin/python"
    py.write_text(f'#!/bin/bash\necho "start $*" >> {calls}\nsleep 0.2\necho end >> {calls}\n')
    date_ = tmp_path / "bin/date"
    date_.write_text('#!/bin/bash\nif [ "$1" = +%H ]; then echo "$FAKE_HOUR"; '
                     'else exec /usr/bin/date "$@"; fi\n')
    for f in (py, date_):
        f.chmod(0o755)

    def start(hour):
        env = {**os.environ, "PROJECT_DIR": str(tmp_path), "FAKE_HOUR": hour,
               "PATH": f"{tmp_path}/bin:{os.environ['PATH']}"}
        return subprocess.Popen([str(REPO / "deploy/run_weekly_pair_screen.sh")], env=env,
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return start, calls


@pytest.mark.parametrize("hour, back", [("07", 1), ("09", 1), ("17", 1), ("18", 0), ("19", 0)])
def test_the_screen_never_asks_for_today_before_18_00(screen_script, hour, back):
    """Before the open NSE answers 404 and a broker stand-in for a session that has
    not traded would be cached and screened (PR #46 review)."""
    from datetime import timedelta, timezone
    start, calls = screen_script
    assert start(hour).wait(timeout=30) == 0
    today = datetime.now(timezone(timedelta(hours=5, minutes=30))).date()
    assert f"--to-date {today - timedelta(days=back)}" in calls.read_text()


def test_two_screens_never_run_at_once(screen_script):
    """Both write pair_candidates_persistent.csv.tmp, then rename it."""
    start, calls = screen_script
    runs = [start("19"), start("19")]
    assert [r.wait(timeout=30) for r in runs] == [0, 0]
    steps = [line.split()[0] for line in calls.read_text().splitlines()]
    assert steps == ["start", "end"] * 6
