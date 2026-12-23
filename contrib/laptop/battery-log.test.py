#!/usr/bin/env python3
"""Tests of battery-log.py against a fake /sys, /proc and /run tree and a synthetic samples file.

Run: python3 -I contrib/laptop/battery-log.test.py   (no root, no battery, no network needed)
"""
import contextlib
import importlib.util
import io
import os
import shutil
import tempfile
import threading
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
SPEC = importlib.util.spec_from_file_location("battery_log", os.path.join(HERE, "battery-log.py"))
bl = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(bl)


def put(root, path, text):
    full = root + path
    os.makedirs(os.path.dirname(full), exist_ok=True)
    with open(full, "w") as fh:
        fh.write(text)


def fixture(root, ac=0, status="Discharging", power_uw=6_500_000):
    put(root, "/sys/class/power_supply/AC/type", "Mains\n")
    put(root, "/sys/class/power_supply/AC/online", f"{ac}\n")
    for name, value in {"type": "Battery", "status": status, "capacity": "71", "energy_now": "35500000",
                        "energy_full": "50300000", "power_now": str(power_uw), "voltage_now": "12000000"}.items():
        put(root, f"/sys/class/power_supply/BAT0/{name}", f"{value}\n")
    # a peripheral's battery must never be taken for the system battery
    put(root, "/sys/class/power_supply/hidpp_battery_0/type", "Battery\n")
    put(root, "/sys/class/power_supply/hidpp_battery_0/scope", "Device\n")
    put(root, "/sys/class/power_supply/hidpp_battery_0/capacity", "10\n")
    put(root, "/sys/class/backlight/intel_backlight/brightness", "4800\n")
    put(root, "/sys/class/backlight/intel_backlight/max_brightness", "19200\n")
    put(root, "/sys/class/drm/card0-eDP-1/dpms", "On\n")
    for i, (kind, soft) in enumerate([("wlan", 0), ("bluetooth", 0), ("wwan", 1)]):
        put(root, f"/sys/class/rfkill/rfkill{i}/type", kind + "\n")
        put(root, f"/sys/class/rfkill/rfkill{i}/soft", f"{soft}\n")
        put(root, f"/sys/class/rfkill/rfkill{i}/hard", "0\n")
    put(root, "/sys/class/powercap/intel-rapl:0/name", "package-0\n")
    put(root, "/sys/class/powercap/intel-rapl:0/energy_uj", "1000000\n")
    put(root, "/sys/class/powercap/intel-rapl:0/max_energy_range_uj", "262143328850\n")
    put(root, "/sys/devices/system/cpu/cpu0/cpufreq/energy_performance_preference", "balance_power\n")
    put(root, "/run/tlp/last_pwr", "1 1\n")
    put(root, "/proc/stat", "cpu  1000 0 1000 8000 0 0 0 0 0 0\ncpu0 1 2 3\n")
    proc(root, 100, "firefox", 1000)
    proc(root, 200, "scroll", 100)
    proc(root, 300, ".wluma-wrapped", 10)  # the real comm: Nix wraps the binary
    proc(root, 400, "Web Content", 50)  # a comm with a space


def proc(root, pid, comm, ticks):
    # pid (comm) state ppid pgrp session tty tpgid flags minflt cminflt majflt cmajflt utime stime ... starttime(22)
    fields = ["S", "1", "1", "1", "0", "-1", "0", "0", "0", "0", "0", str(ticks), "0", "0", "0", "20", "0", "1", "5000"]
    put(root, f"/proc/{pid}/stat", f"{pid} ({comm}) " + " ".join(fields) + " 0 0\n")


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="battery-log-test-")
        self.root = os.path.join(self.tmp, "root")
        os.makedirs(self.root)
        bl.ROOT = self.root
        bl.LOG_DIR = os.path.join(self.tmp, "log")

    def tearDown(self):
        shutil.rmtree(self.tmp)

    def pair(self, dt=60.0, slept=0.0):
        """Two snapshots dt awake seconds apart, with the fixture's counters moved on in between."""
        prev = bl.Snapshot()
        put(self.root, "/sys/class/powercap/intel-rapl:0/energy_uj", f"{1_000_000 + 180_000_000}\n")  # +180 J
        put(self.root, "/proc/stat", "cpu  1120 0 1200 8680 0 0 0 0 0 0\n")                       # 320 busy of 1000
        proc(self.root, 100, "firefox", 1000 + 3000)   # 3000 ticks = 30 s of CPU
        proc(self.root, 200, "scroll", 100 + 600)      # 6 s
        proc(self.root, 500, "newcomer", 90)           # started within the interval: its whole life counts
        cur = bl.Snapshot()
        prev.mono, prev.boot, prev.wall = 1000.0, 1000.0, 1_800_000_000.0
        cur.mono, cur.boot, cur.wall = 1000.0 + dt, 1000.0 + dt + slept, 1_800_000_000.0 + dt + slept
        return prev, cur


class RowTests(Base):
    def test_every_field_of_a_battery_row(self):
        fixture(self.root)
        prev, cur = self.pair()
        sup = bl.supplies()
        self.assertEqual(sup["battery"], "/sys/class/power_supply/BAT0")
        row = bl.build_row(1_800_000_000, "sample", sup, [6.0, 7.0, 6.5], prev, cur)
        want = {"ev": "sample", "status": "discharging", "cap": "71", "e_wh": "35.500", "e_full_wh": "50.300",
                "w_mean": "6.50", "w_max": "7.00", "pkg_w": "3.00", "cpu_pct": "32.0", "dt": "60.0", "slept": "0",
                "epp": "balance_power", "profile": "balanced@bat", "bright": "25", "lcd": "on", "wluma": "1",
                "radios": "bluetooth,wlan"}
        for key, value in want.items():
            self.assertEqual(row[key], value, key)
        # firefox 30 s / 60 s = 50 %, scroll 10 %, newcomer 90 ticks = 0.9 s = 1.5 %
        self.assertEqual(row["top"], "firefox:50.0;scroll:10.0;newcomer:1.5")
        self.assertEqual(list(row), bl.COLUMNS)

    def test_nix_wrapped_programs_keep_their_own_name(self):
        self.assertEqual([bl.canon(c) for c in (".wluma-wrapped", ".firefox-wrapped", "wluma", "Web Content", ".hidden", "x-wrapped")],
                         ["wluma", "firefox", "wluma", "Web Content", ".hidden", "x-wrapped"])
        fixture(self.root)
        proc(self.root, 600, ".busy-wrapped", 0)
        prev = bl.Snapshot()
        proc(self.root, 600, ".busy-wrapped", 4500)  # 45 s of CPU in the 60 s interval
        cur = bl.Snapshot()
        prev.mono, cur.mono, prev.boot, cur.boot = 0.0, 60.0, 0.0, 60.0
        self.assertTrue(cur.wluma)
        self.assertEqual(bl.deltas(prev, cur)["top"], "busy:75.0")

    def test_a_suspend_inside_the_interval_is_counted_and_keeps_rapl_out(self):
        fixture(self.root)
        prev, cur = self.pair(dt=30.0, slept=3600.0)
        row = bl.build_row(1, "sample", bl.supplies(), [5.0], prev, cur)
        self.assertEqual(row["slept"], "3600")
        self.assertEqual(row["dt"], "30.0")
        self.assertEqual(row["pkg_w"], "-")

    def test_a_short_interval_has_no_rates(self):
        fixture(self.root)
        prev, cur = self.pair(dt=2.0)
        row = bl.build_row(1, "end", bl.supplies(), [], prev, cur)
        self.assertEqual((row["pkg_w"], row["cpu_pct"], row["top"], row["w_mean"], row["w_max"]), ("-", "-", "-", "-", "-"))

    def test_current_times_voltage_when_there_is_no_power_now(self):
        fixture(self.root)
        os.remove(self.root + "/sys/class/power_supply/BAT0/power_now")
        put(self.root, "/sys/class/power_supply/BAT0/current_now", "500000\n")  # 0.5 A x 12 V
        self.assertAlmostEqual(bl.battery_power_w(bl.supplies()), 6.0)

    def test_a_host_with_no_sources_yields_dashes_not_a_crash(self):
        snap = bl.Snapshot()
        row = bl.build_row(1, "start", bl.supplies(), [], None, snap)
        for key in ("status", "cap", "e_wh", "pkg_w", "cpu_pct", "dt", "epp", "profile", "bright", "lcd", "radios", "top", "w_mean"):
            self.assertEqual(row[key], "-", key)
        self.assertEqual((row["slept"], row["wluma"]), ("0", "0"))

    def test_panel_off_and_power_saver_profile(self):
        fixture(self.root)
        put(self.root, "/sys/class/drm/card0-eDP-1/dpms", "Off\n")
        put(self.root, "/run/tlp/last_pwr", "2 1\n")
        self.assertEqual((bl.panel_state(), bl.tlp_profile()), ("off", "power-saver@bat"))


class RunTests(Base):
    def run_loop(self, ac_after):
        stdout = io.StringIO()
        args = type("A", (), {"period": 0.4, "sub": 0.1})()
        timer = threading.Timer(ac_after, put, (self.root, "/sys/class/power_supply/AC/online", "1\n"))
        timer.start()
        try:
            with contextlib.redirect_stdout(stdout):
                code = bl.cmd_run(args)
        finally:
            timer.cancel()
        return code, stdout.getvalue()

    def rows(self):
        return [r for r in bl.load(bl.log_path())]

    def test_session_starts_logs_and_ends_itself_when_ac_returns(self):
        fixture(self.root)
        code, out = self.run_loop(ac_after=1.0)
        self.assertEqual(code, 0)
        rows = self.rows()
        self.assertEqual([r["ev"] for r in rows][0], "start")
        self.assertEqual(rows[-1]["ev"], "end")
        self.assertGreaterEqual(len(rows), 3)
        self.assertEqual(len({r["session"] for r in rows}), 1)
        self.assertEqual(rows[0]["w_mean"], "6.50")
        self.assertIn("started at 71 %", out)
        with open(bl.log_path()) as fh:
            self.assertTrue(fh.readline().startswith("#ts\tepoch\tsession"))
        self.assertEqual(oct(os.stat(bl.log_path()).st_mode & 0o777), "0o644")

    def test_a_changed_column_set_gets_a_fresh_header_and_old_rows_stay(self):
        fixture(self.root, ac=1)
        os.makedirs(bl.LOG_DIR)
        with open(bl.log_path(), "w") as fh:
            fh.write("#ts\tepoch\tsession\tev\n2026-01-01T00:00:00+01:00\t1\t1\tstart\n")
        self.run_loop(ac_after=99)
        with open(bl.log_path()) as fh:
            text = fh.read().splitlines()
        self.assertEqual(text[0], "#ts\tepoch\tsession\tev")
        self.assertEqual(sum(1 for line in text if line.startswith("#")), 2)
        self.assertEqual(text[1], "2026-01-01T00:00:00+01:00\t1\t1\tstart")
        self.assertEqual([r["ev"] for r in self.rows()][-2:], ["start", "end"])  # on AC the loop leaves after two readings

    def test_no_battery_means_no_file(self):
        code, out = self.run_loop(ac_after=99)
        self.assertEqual(code, 0)
        self.assertIn("no battery", out)
        self.assertFalse(os.path.exists(bl.log_path()))


def row(**kw):
    base = {c: "-" for c in bl.COLUMNS}
    base.update({"ev": "sample", "status": "discharging", "slept": "0", "epp": "balance_power", "profile": "balanced@bat",
                 "lcd": "on", "wluma": "1", "radios": "wlan", "bright": "40", "e_full_wh": "50.000", "cpu_pct": "3.0",
                 "top": "-", "pkg_w": "2.00", "w_mean": "6.00", "w_max": "7.50", "dt": "60.0"})
    base.update(kw)
    base["ts"] = base.get("ts") if base.get("ts") != "-" else "2026-11-12T09:00:00+01:00"
    return "\t".join(base[c] for c in bl.COLUMNS)


class SummaryTests(Base):
    def write(self, lines):
        os.makedirs(bl.LOG_DIR, exist_ok=True)
        with open(bl.log_path(), "w") as fh:
            fh.write("#" + "\t".join(bl.COLUMNS) + "\n")
            fh.write("\n".join(lines) + "\n")

    def summary(self, **kw):
        args = type("A", (), {"file": bl.log_path(), "min_minutes": kw.get("min_minutes", 5.0)})()
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            bl.cmd_summary(args)
        return out.getvalue()

    def test_a_clean_session_with_a_suspend(self):
        lines = [row(ts="2026-11-12T09:00:00+01:00", epoch="1000", session="1000", ev="start", e_wh="40.000", cap="80", dt="-")]
        energy = 40.0
        for i in range(1, 11):   # ten awake minutes: 0.1 Wh per minute = 6.00 W, package 2.00 W, firefox 20 % of a core
            energy -= 0.1
            lines.append(row(epoch=str(1000 + 60 * i), session="1000", e_wh=f"{energy:.3f}", cap="79", top="firefox:20.0;scroll:3.0"))
        # a one hour suspend: 0.5 Wh gone -> 0.49 W; the interval holds 2 s awake
        lines.append(row(epoch=str(1600 + 3660), session="1000", e_wh="38.500", cap="77", dt="2.0", slept="3660", w_mean="-", pkg_w="-", cpu_pct="-"))
        lines.append(row(ts="2026-11-12T10:12:00+01:00", epoch=str(1600 + 3720), session="1000", ev="end", status="charging", e_wh="38.490", cap="77", dt="60.0"))
        self.write(lines)
        out = self.summary()
        self.assertIn("## Session 2026-11-12 09:00 to 10:12: 80 % to 77 %", out)
        self.assertIn("ended by AC / shutdown", out)
        # the AC-return row (60 s, status charging) is not battery time: awake is the ten minutes, not eleven
        self.assertIn("| Wall / awake / suspended | 1 h 12 min / 10 min / 1 h 01 min |", out)
        self.assertIn("| Average discharge, energy integral (awake) | 6.00 W |", out)
        self.assertIn("| Average discharge, gauge power_now (awake) | 6.00 W |", out)
        self.assertIn("| Peak discharge, gauge (10 s readings) | 7.50 W |", out)
        self.assertIn("| CPU package (RAPL) / rest of the platform | 2.00 W / 4.00 W |", out)
        self.assertIn("(50.0 Wh) | 8.3 h |", out)
        self.assertIn("| idle (screen on, CPU busy < 5 %) | 100 % | 6.00 W | 2.00 W | 8.3 h |", out)
        self.assertIn("| firefox | 20.0 % |", out)
        self.assertIn("- 1 h 01 min: 0.50 Wh gone, 0.49 W on average", out)
        self.assertNotIn("All 1 sessions pooled", out)

    def test_two_sessions_pool_and_a_dead_battery_is_called_out(self):
        lines = [row(epoch="1000", session="1000", ev="start", e_wh="40.000", dt="-")]
        for i in range(1, 8):
            lines.append(row(epoch=str(1000 + 60 * i), session="1000", e_wh=f"{40 - 0.1 * i:.3f}"))
        lines.append(row(ts="2026-11-13T09:00:00+01:00", epoch="9000", session="9000", ev="start", e_wh="30.000", dt="-"))
        for i in range(1, 8):  # screen off, 3.00 W by the gauge, no energy figure
            lines.append(row(epoch=str(9000 + 60 * i), session="9000", e_wh=f"{30 - 0.05 * i:.3f}", lcd="off", w_mean="3.00", pkg_w="1.00"))
        lines += [row(epoch="20000", session="20000", ev="start", dt="-"), row(epoch="20060", session="20000")]  # too short
        self.write(lines)
        out = self.summary()
        self.assertEqual(out.count("## Session"), 2)
        self.assertEqual(out.count("NO end row"), 2)
        self.assertIn("## All 2 sessions pooled", out)
        self.assertIn("| screen off (internal panel DPMS off (lid closed or screen blanked)) | 50 % | 3.00 W | 1.00 W | 16.7 h |", out)
        self.assertIn("not analysed", out)

    def test_no_data_says_so(self):
        out = self.summary()
        self.assertIn("No battery session is logged yet", out)

    def test_foreign_and_torn_lines_are_skipped(self):
        self.write([row(epoch="1000", session="1000", ev="start", dt="-"), "garbage", "a\tb", row(epoch="x", session="1")])
        self.assertEqual(len(bl.load(bl.log_path())), 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
