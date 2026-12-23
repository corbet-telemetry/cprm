#!/usr/bin/env python3
"""battery-log: an automatic logger for discharge sessions of a laptop.

The deployment declares the unit and the udev rule. Nothing here runs while the laptop is on AC: a udev rule starts
`battery-log.service` the moment a mains supply goes offline (and the unit also starts at boot when the laptop boots on
battery), the same rule stops it when mains returns, and the loop leaves by itself if mains stays online.

    battery-log run        the daemon: one row per minute into /var/log/battery-log/samples.tsv until AC returns
    battery-log sample     print what one row would contain right now (nothing is written; works on AC)
    battery-log summary    read the file and print a Markdown report: sessions, watts by state, runtime, drains

One row per minute, tab separated, a `#`-prefixed header line first (a new header is appended when the columns change):

    ts epoch session ev        local ISO time, unix time, session id (= start epoch), start | sample | end
    status cap e_wh e_full_wh  battery status (lower case), percent, energy now / at full charge in Wh
    w_mean w_max               discharge power from the fuel gauge, mean and peak of the 10 s readings in the minute (W)
    pkg_w                      CPU package power from RAPL over the minute (W); `-` over a suspend
    cpu_pct dt slept           whole-machine CPU busy %, seconds awake in the interval, seconds suspended in it
    epp profile                cpu0 energy_performance_preference; TLP profile@source (performance|balanced|power-saver @ ac|bat)
    bright lcd wluma radios    backlight %, internal panel DPMS on|off, wluma running 1|0, unblocked rfkill types
    top                        the three biggest CPU consumers of the minute, `name:percent-of-one-core;...`

A missing source is `-`; one unreadable file never stops the logger. Cost on battery: six sysfs reads per minute plus one
pass over /proc per minute (about 10 ms of CPU); about 150 bytes per row, 0.2 MB per day of pure battery use; no deletion,
no rotation. Rows are fsynced, so a session that ends in an empty battery is on disk up to its last minute.

Environment (for tests only): BATLOG_ROOT prefixes /sys, /proc and /run; BATLOG_DIR replaces /var/log/battery-log.
"""
import argparse
import collections
import datetime
import os
import re
import signal
import sys
import threading
import time

ROOT = os.environ.get("BATLOG_ROOT", "")
LOG_DIR = os.environ.get("BATLOG_DIR", "/var/log/battery-log")
LOG_NAME = "samples.tsv"
SUB_S = 10          # gauge reading cadence
PERIOD_S = 60       # one row per period
MIN_DT = 5.0        # intervals shorter than this carry no CPU/RAPL/top figures
AC_STREAK_STOP = 2  # consecutive readings with mains online before the loop leaves by itself
CLK_TCK = os.sysconf("SC_CLK_TCK")

COLUMNS = [
    "ts", "epoch", "session", "ev", "status", "cap", "e_wh", "e_full_wh",
    "w_mean", "w_max", "pkg_w", "cpu_pct", "dt", "slept",
    "epp", "profile", "bright", "lcd", "wluma", "radios", "top",
]


# ---------------------------------------------------------------- sources

def p(path):
    return ROOT + path


def read_text(path):
    try:
        with open(p(path), "r", errors="replace") as fh:
            return fh.read().strip()
    except OSError:
        return None


def read_num(path):
    text = read_text(path)
    if text is None:
        return None
    try:
        return int(text)
    except ValueError:
        return None


def listdir(path):
    try:
        return sorted(os.listdir(p(path)))
    except OSError:
        return []


def supplies():
    """The first system battery (not a peripheral's) and every mains supply, as sysfs paths."""
    base = "/sys/class/power_supply"
    found = {"battery": None, "mains": []}
    for name in listdir(base):
        path = f"{base}/{name}"
        kind = read_text(path + "/type")
        if kind == "Battery" and read_text(path + "/scope") != "Device" and found["battery"] is None:
            found["battery"] = path
        elif kind == "Mains":
            found["mains"].append(path)
    return found


def on_ac(sup):
    return any(read_text(m + "/online") == "1" for m in sup["mains"])


def battery_power_w(sup):
    """Instantaneous discharge power in W: power_now, else current_now x voltage_now."""
    bat = sup["battery"]
    if bat is None:
        return None
    uw = read_num(bat + "/power_now")
    if uw is None:
        cur, volt = read_num(bat + "/current_now"), read_num(bat + "/voltage_now")
        if cur is None or volt is None:
            return None
        uw = cur * volt / 1e6  # uA x uV = pW; /1e6 -> uW
    return abs(uw) / 1e6


def norm(text):
    return re.sub(r"[^a-z0-9]+", "_", text.lower()).strip("_") if text else "-"


def tlp_profile():
    """/run/tlp/last_pwr is "<profile> <source>": profile 0 performance, 1 balanced, 2 power-saver; source 0 AC, 1 battery."""
    raw = read_text("/run/tlp/last_pwr")
    parts = raw.split() if raw else []
    if not parts:
        return "-"
    prof = {"0": "performance", "1": "balanced", "2": "power-saver"}.get(parts[0], parts[0])
    src = {"0": "ac", "1": "bat"}.get(parts[1], parts[1]) if len(parts) > 1 else "?"
    return f"{prof}@{src}"


def brightness_pct():
    base = "/sys/class/backlight"
    for name in listdir(base):
        cur = read_num(f"{base}/{name}/actual_brightness")
        if cur is None:
            cur = read_num(f"{base}/{name}/brightness")
        top = read_num(f"{base}/{name}/max_brightness")
        if cur is not None and top:
            return 100.0 * cur / top
    return None


def panel_state():
    """DPMS of the internal panel (eDP): the compositor's screen-off / lid-closed state."""
    base = "/sys/class/drm"
    for name in listdir(base):
        if "-eDP-" in name:
            value = read_text(f"{base}/{name}/dpms")
            if value is not None:
                return "on" if value.lower() == "on" else "off"
    return "-"


def radios():
    base = "/sys/class/rfkill"
    names = listdir(base)
    if not names:
        return "-"
    on = set()
    for name in names:
        kind = read_text(f"{base}/{name}/type")
        if kind and read_text(f"{base}/{name}/soft") == "0" and read_text(f"{base}/{name}/hard") == "0":
            on.add(kind)
    return ",".join(sorted(on)) or "none"


def cpu_times():
    """(total, busy) jiffies of all CPUs; iowait counts as idle."""
    text = read_text("/proc/stat")
    line = text.split("\n", 1)[0].split() if text else []
    if not line or line[0] != "cpu":
        return None
    try:
        vals = [int(v) for v in line[1:9]]
    except ValueError:
        return None
    vals += [0] * (8 - len(vals))
    total = sum(vals)
    return total, total - vals[3] - vals[4]


def rapl_energy():
    """(energy_uj, wrap range) of the package domain; None when unreadable (not root)."""
    base = "/sys/class/powercap"
    for name in listdir(base):
        if re.fullmatch(r"intel-rapl:\d+", name) and (read_text(f"{base}/{name}/name") or "").startswith("package"):
            uj = read_num(f"{base}/{name}/energy_uj")
            if uj is not None:
                return uj, read_num(f"{base}/{name}/max_energy_range_uj")
    return None


def canon(comm):
    """The program's own name: Nix wraps binaries, so wluma's comm is `.wluma-wrapped` (found live 2026-11-10)."""
    if comm.startswith(".") and comm.endswith("-wrapped"):
        return comm[1:-len("-wrapped")]
    return comm


def scan_procs():
    """{(pid, starttime): (canonical comm, utime+stime ticks)} and whether wluma runs."""
    procs, wluma = {}, False
    for pid in listdir("/proc"):
        if not pid.isdigit():
            continue
        try:
            with open(p(f"/proc/{pid}/stat"), "rb") as fh:
                raw = fh.read().decode("utf-8", "replace")
        except OSError:
            continue
        lpar, rpar = raw.find("("), raw.rfind(")")
        if lpar < 0 or rpar < lpar:
            continue
        rest = raw[rpar + 2:].split()
        if len(rest) < 20:
            continue
        try:
            ticks = int(rest[11]) + int(rest[12])  # fields 14 and 15 (utime, stime)
        except ValueError:
            continue
        comm = canon(raw[lpar + 1:rpar])
        procs[(pid, rest[19])] = (comm, ticks)  # field 22 (starttime) keeps a reused pid apart
        if comm == "wluma":
            wluma = True
    return procs, wluma


class Snapshot:
    def __init__(self):
        self.mono = time.monotonic()                        # excludes suspend
        self.boot = time.clock_gettime(time.CLOCK_BOOTTIME)  # includes suspend
        self.wall = time.time()
        self.cpu = cpu_times()
        self.rapl = rapl_energy()
        self.procs, self.wluma = scan_procs()


def deltas(prev, cur):
    out = {"dt": None, "slept": 0, "pkg_w": None, "cpu_pct": None, "top": "-"}
    if prev is None:
        return out
    dt = cur.mono - prev.mono
    slept = (cur.boot - cur.mono) - (prev.boot - prev.mono)
    out["dt"], out["slept"] = dt, max(0, round(slept))
    if dt < MIN_DT:
        return out
    if cur.cpu and prev.cpu and cur.cpu[0] > prev.cpu[0]:
        out["cpu_pct"] = 100.0 * (cur.cpu[1] - prev.cpu[1]) / (cur.cpu[0] - prev.cpu[0])
    if out["slept"] < 1 and cur.rapl and prev.rapl:  # energy counted during a suspend must not be spread over the awake time
        diff = cur.rapl[0] - prev.rapl[0]
        if diff < 0 and cur.rapl[1]:
            diff += cur.rapl[1]
        if diff >= 0:
            out["pkg_w"] = diff / 1e6 / dt
    used = collections.Counter()
    for key, (comm, ticks) in cur.procs.items():
        before = prev.procs.get(key)
        used[comm] += max(0, ticks - (before[1] if before else 0))
    top = [(re.sub(r"[\t\n;:]", "_", c), 100.0 * t / CLK_TCK / dt) for c, t in used.most_common(3)]
    out["top"] = ";".join(f"{name}:{pct:.1f}" for name, pct in top if pct >= 0.5) or "-"
    return out


def num(value, digits):
    return "-" if value is None else f"{value:.{digits}f}"


def build_row(session, ev, sup, powers, prev, cur):
    bat = sup["battery"]
    d = deltas(prev, cur)
    energy, full = (read_num(bat + "/energy_now"), read_num(bat + "/energy_full")) if bat else (None, None)
    cap = read_num(bat + "/capacity") if bat else None
    bright = brightness_pct()
    row = {
        "ts": datetime.datetime.fromtimestamp(cur.wall).astimezone().isoformat(timespec="seconds"),
        "epoch": str(int(cur.wall)),
        "session": str(session),
        "ev": ev,
        "status": norm(read_text(bat + "/status")) if bat else "-",
        "cap": "-" if cap is None else str(cap),
        "e_wh": num(None if energy is None else energy / 1e6, 3),
        "e_full_wh": num(None if full is None else full / 1e6, 3),
        "w_mean": num(sum(powers) / len(powers) if powers else None, 2),
        "w_max": num(max(powers) if powers else None, 2),
        "pkg_w": num(d["pkg_w"], 2),
        "cpu_pct": num(d["cpu_pct"], 1),
        "dt": num(d["dt"], 1),
        "slept": str(d["slept"]),
        "epp": read_text("/sys/devices/system/cpu/cpu0/cpufreq/energy_performance_preference") or "-",
        "profile": tlp_profile(),
        "bright": "-" if bright is None else str(round(bright)),
        "lcd": panel_state(),
        "wluma": "1" if cur.wluma else "0",
        "radios": radios(),
        "top": d["top"],
    }
    return row


# ---------------------------------------------------------------- the file

def log_path():
    return os.path.join(LOG_DIR, LOG_NAME)


def last_header():
    try:
        with open(log_path(), "r", errors="replace") as fh:
            header = None
            for line in fh:
                if line.startswith("#"):
                    header = line[1:].rstrip("\n")
            return header
    except OSError:
        return None


def append(row, with_header=False):
    fd = os.open(log_path(), os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o644)
    try:
        data = ""
        if with_header or os.fstat(fd).st_size == 0:
            data += "#" + "\t".join(COLUMNS) + "\n"
        data += "\t".join(row[c] for c in COLUMNS) + "\n"
        os.write(fd, data.encode())
        os.fsync(fd)
    finally:
        os.close(fd)


def say(message):
    print(f"battery-log: {message}", flush=True)


# ---------------------------------------------------------------- run / sample

def cmd_run(args):
    sup = supplies()
    if sup["battery"] is None:
        say("no battery here, nothing to log")
        return 0
    os.makedirs(LOG_DIR, exist_ok=True)
    stop = threading.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: stop.set())
    session = int(time.time())
    header_due = last_header() != "\t".join(COLUMNS)
    prev = Snapshot()
    first = battery_power_w(sup)
    append(build_row(session, "start", sup, [] if first is None else [first], None, prev), header_due)
    say(f"session {session} started at {read_text(sup['battery'] + '/capacity')} %")
    ac_streak = 0
    while True:
        powers = []
        deadline = time.monotonic() + args.period
        while not stop.is_set():
            left = deadline - time.monotonic()
            if left <= 0 or stop.wait(min(args.sub, left)):
                break
            watts = battery_power_w(sup)
            if watts is not None:
                powers.append(watts)
            ac_streak = ac_streak + 1 if on_ac(sup) else 0
            if ac_streak >= AC_STREAK_STOP:
                stop.set()
        cur = Snapshot()
        try:
            append(build_row(session, "end" if stop.is_set() else "sample", sup, powers, prev, cur))
        except OSError as err:
            say(f"cannot write {log_path()}: {err}")
        prev = cur
        if stop.is_set():
            break
    say(f"session {session} ended")
    return 0


def cmd_sample(args):
    sup = supplies()
    prev = Snapshot()
    time.sleep(args.seconds)
    cur = Snapshot()
    watts = battery_power_w(sup)
    row = build_row(0, "sample", sup, [] if watts is None else [watts], prev, cur)
    for col in COLUMNS:
        print(f"{col:10} {row[col]}")
    return 0


# ---------------------------------------------------------------- summary

def fnum(row, key):
    value = row.get(key, "-")
    if value in ("-", ""):
        return None
    try:
        return float(value)
    except ValueError:
        return None


def load(path):
    rows, cols = [], None
    try:
        with open(path, "r", errors="replace") as fh:
            for line in fh:
                line = line.rstrip("\n")
                if line.startswith("#"):
                    cols = line[1:].split("\t")
                    continue
                fields = line.split("\t")
                if cols is None or len(fields) != len(cols):
                    continue
                row = dict(zip(cols, fields))
                try:
                    int(row["epoch"])
                    int(row["session"])
                except (KeyError, ValueError):
                    continue
                rows.append(row)
    except OSError:
        pass
    return rows


def classify(row):
    if row.get("lcd") == "off":
        return "screen off"
    cpu = fnum(row, "cpu_pct")
    if cpu is None:
        return None
    return "idle" if cpu < 5 else "light" if cpu < 25 else "busy"


STATES = ["screen off", "idle", "light", "busy"]
STATE_NOTE = {
    "screen off": "internal panel DPMS off (lid closed or screen blanked)",
    "idle": "screen on, CPU busy < 5 %",
    "light": "screen on, CPU busy 5-25 %",
    "busy": "screen on, CPU busy >= 25 %",
}
STANDBY_MIN_S = 600


def new_acc():
    return {
        "awake_s": 0.0, "slept_s": 0, "wall_s": 0, "e_wh": 0.0, "e_s": 0.0,
        "w_sum": 0.0, "w_s": 0.0, "pkg_sum": 0.0, "pkg_s": 0.0, "peak": 0.0,
        "bright_sum": 0.0, "bright_s": 0.0, "wluma_s": 0.0, "screen_on_s": 0.0,
        "states": {s: {"s": 0.0, "w": 0.0, "w_s": 0.0, "pkg": 0.0, "pkg_s": 0.0} for s in STATES},
        "epp": collections.Counter(), "profile": collections.Counter(), "radios": collections.Counter(),
        "top": collections.Counter(), "standby": [], "e_full": None,
    }


def merge(into, other):
    for key in ("awake_s", "slept_s", "wall_s", "e_wh", "e_s", "w_sum", "w_s", "pkg_sum", "pkg_s",
                "bright_sum", "bright_s", "wluma_s", "screen_on_s"):
        into[key] += other[key]
    into["peak"] = max(into["peak"], other["peak"])
    for s in STATES:
        for k, v in other["states"][s].items():
            into["states"][s][k] += v
    for key in ("epp", "profile", "radios", "top"):
        into[key].update(other[key])
    into["standby"] += other["standby"]
    into["e_full"] = other["e_full"] or into["e_full"]


def analyse(rows):
    acc = new_acc()
    for a, b in zip(rows, rows[1:]):
        wall = int(b["epoch"]) - int(a["epoch"])
        dt, slept = fnum(b, "dt"), fnum(b, "slept") or 0
        ea, eb = fnum(a, "e_wh"), fnum(b, "e_wh")
        discharging = b.get("status") == "discharging"
        acc["wall_s"] += max(0, wall)
        acc["slept_s"] += slept
        if slept >= STANDBY_MIN_S and discharging and ea is not None and eb is not None:
            acc["standby"].append((wall, ea - eb))
        # An interval whose closing row is not "discharging" is the one mains returned in: it is part on AC, so no figure of it is a battery figure.
        if dt is None or slept >= 5 or not discharging:
            continue
        acc["awake_s"] += dt
        if ea is not None and eb is not None:
            acc["e_wh"] += ea - eb
            acc["e_s"] += dt
        wmean, wmax, pkg = fnum(b, "w_mean"), fnum(b, "w_max"), fnum(b, "pkg_w")
        if wmax is not None and wmax < 100:
            acc["peak"] = max(acc["peak"], wmax)
        state = classify(b)
        if wmean is not None:
            acc["w_sum"] += wmean * dt
            acc["w_s"] += dt
        if pkg is not None:
            acc["pkg_sum"] += pkg * dt
            acc["pkg_s"] += dt
        if state:
            st = acc["states"][state]
            st["s"] += dt
            if wmean is not None:
                st["w"] += wmean * dt
                st["w_s"] += dt
            if pkg is not None:
                st["pkg"] += pkg * dt
                st["pkg_s"] += dt
        bright = fnum(b, "bright")
        if b.get("lcd") != "off":
            acc["screen_on_s"] += dt
            if b.get("wluma") == "1":
                acc["wluma_s"] += dt
            if bright is not None:
                acc["bright_sum"] += bright * dt
                acc["bright_s"] += dt
        acc["epp"][b.get("epp", "-")] += dt
        acc["profile"][b.get("profile", "-")] += dt
        acc["radios"][b.get("radios", "-")] += dt
        for name, pct in parse_top(b.get("top", "-")):
            acc["top"][name] += pct / 100.0 * dt
    acc["e_full"] = fnum(rows[-1], "e_full_wh")
    return acc


def parse_top(text):
    out = []
    for item in text.split(";") if text not in ("-", "") else []:
        name, _, pct = item.rpartition(":")
        try:
            out.append((name, float(pct)))
        except ValueError:
            pass
    return out


def hours(seconds):
    minutes = round(seconds / 60)
    return f"{minutes // 60} h {minutes % 60:02d} min" if minutes >= 60 else f"{minutes} min"


def ratio(total, weight):
    return total / weight if weight > 0 else None


def watts(value):
    return "-" if value is None else f"{value:.2f} W"


def runtime(e_full, w):
    return "-" if not e_full or not w else f"{e_full / w:.1f} h"


def share(counter, total, limit=3):
    items = [(k, v) for k, v in counter.most_common(limit)]
    return ", ".join(f"{k} {100 * v / total:.0f} %" for k, v in items) if total > 0 else "-"


def render(acc, e_full):
    avg_e = ratio(acc["e_wh"] * 3600, acc["e_s"])  # Wh -> W
    avg_g = ratio(acc["w_sum"], acc["w_s"])
    pkg = ratio(acc["pkg_sum"], acc["pkg_s"])
    best = avg_e if avg_e else avg_g
    out = ["| | |", "|---|---|"]
    out.append(f"| Wall / awake / suspended | {hours(acc['wall_s'])} / {hours(acc['awake_s'])} / {hours(acc['slept_s'])} |")
    out.append(f"| Average discharge, energy integral (awake) | {watts(avg_e)} |")
    out.append(f"| Average discharge, gauge power_now (awake) | {watts(avg_g)} |")
    out.append(f"| Peak discharge, gauge (10 s readings) | {watts(acc['peak'] or None)} |")
    out.append(f"| CPU package (RAPL) / rest of the platform | {watts(pkg)} / {watts(best - pkg if best and pkg is not None else None)} |")
    out.append(f"| Estimated runtime from a full charge ({e_full or 0:.1f} Wh) | {runtime(e_full, best)} |")
    out.append(f"| Brightness while the screen is on / wluma running | "
               f"{num(ratio(acc['bright_sum'], acc['bright_s']), 0)} % / "
               f"{num(100 * ratio(acc['wluma_s'], acc['screen_on_s']) if acc['screen_on_s'] else None, 0)} % of that time |")
    out.append(f"| EPP | {share(acc['epp'], acc['awake_s'])} |")
    out.append(f"| TLP profile | {share(acc['profile'], acc['awake_s'])} |")
    out.append(f"| Unblocked radios | {share(acc['radios'], acc['awake_s'])} |")
    out += ["", "| State | share of awake time | gauge W | package W | runtime if always so |", "|---|---|---|---|---|"]
    for s in STATES:
        st = acc["states"][s]
        if st["s"] <= 0:
            continue
        w = ratio(st["w"], st["w_s"])
        out.append(f"| {s} ({STATE_NOTE[s]}) | {100 * st['s'] / acc['awake_s']:.0f} % | {watts(w)} | "
                   f"{watts(ratio(st['pkg'], st['pkg_s']))} | {runtime(e_full, w)} |")
    drains = acc["top"].most_common(8)
    if drains and acc["awake_s"] > 0:
        out += ["", "Top CPU consumers (average share of ONE core over the awake time; only the three biggest of every minute are logged):", "",
                "| process | avg core share |", "|---|---|"]
        out += [f"| {name} | {100 * secs / acc['awake_s']:.1f} % |" for name, secs in drains]
    if acc["standby"]:
        out += ["", "Suspended stretches of 10 min or more (the interval also holds up to a minute awake):", ""]
        out += [f"- {hours(wall)}: {wh:.2f} Wh gone, {watts(wh * 3600 / wall if wall else None)} on average" for wall, wh in acc["standby"]]
    return out


def cmd_summary(args):
    rows = load(args.file)
    sessions = collections.OrderedDict()
    for row in sorted(rows, key=lambda r: int(r["epoch"])):
        sessions.setdefault(row["session"], []).append(row)
    print(f"# battery-log summary ({args.file})\n")
    if not sessions:
        print("No battery session is logged yet: the file is missing or empty, or the laptop has not run on battery since the logger was declared.")
        return 0
    pooled, pooled_n, short, e_full = new_acc(), 0, [], None
    for sid, srows in sessions.items():
        acc = analyse(srows)
        first, last = srows[0], srows[-1]
        if acc["awake_s"] < args.min_minutes * 60:
            short.append(f"{first['ts'][:16].replace('T', ' ')} ({hours(acc['awake_s'])})")
            continue
        clean = last["ev"] == "end"
        print(f"## Session {first['ts'][:16].replace('T', ' ')} to {last['ts'][11:16]}: "
              f"{first['cap']} % to {last['cap']} % ({first['e_wh']} to {last['e_wh']} Wh), "
              f"{'ended by AC / shutdown' if clean else 'NO end row: battery empty, crash or power loss'}\n")
        print("\n".join(render(acc, acc["e_full"])) + "\n")
        merge(pooled, acc)
        pooled_n += 1
        e_full = acc["e_full"]
    if pooled_n > 1:
        print(f"## All {pooled_n} sessions pooled\n")
        print("\n".join(render(pooled, e_full)) + "\n")
    if short:
        print(f"Sessions shorter than {args.min_minutes} min awake, not analysed: " + "; ".join(short) + "\n")
    return 0


def main():
    ap = argparse.ArgumentParser(prog="battery-log", description=__doc__.split("\n", 1)[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run", help="the daemon (started by the udev rule / the unit)")
    r.add_argument("--period", type=float, default=PERIOD_S, help="seconds per row")
    r.add_argument("--sub", type=float, default=SUB_S, help="seconds between gauge readings")
    r.set_defaults(fn=cmd_run)
    s = sub.add_parser("sample", help="print what one row holds now; writes nothing")
    s.add_argument("--seconds", type=float, default=6.0, help="measurement window for the CPU, RAPL and top figures")
    s.set_defaults(fn=cmd_sample)
    m = sub.add_parser("summary", help="Markdown report of the logged sessions")
    m.add_argument("--file", default=log_path())
    m.add_argument("--min-minutes", type=float, default=5.0, help="sessions with less awake time are only listed")
    m.set_defaults(fn=cmd_summary)
    args = ap.parse_args()
    return args.fn(args)


if __name__ == "__main__":
    sys.exit(main())
