"""Log per-interval NFS client latency so slow episodes can be placed in time.

The kernel exposes only cumulative per-operation counters in
/proc/self/mountstats. This keeps the previous snapshot in the runtime
directory and writes one journal line per run with the delta: calls, major
timeouts, and the slowest operations by mean execution time. Lines above the
latency threshold are written at warning priority so `journalctl -p warning`
finds degraded minutes directly.

Mounts that share a superblock report identical statistics, so each distinct
per-operation block is counted once.
"""

import hashlib
import json
import os
import re
import sys
import time

STATE = os.path.join(os.environ.get("RUNTIME_DIRECTORY", "/run/nfs-latency"), "previous.json")
SLOW_MS = float(os.environ.get("SLOW_MS", "250"))
MIN_OPS = int(os.environ.get("MIN_OPS", "5"))
# A mean this high is a user-visible stall even for a single operation.
STALL_MS = float(os.environ.get("STALL_MS", "1000"))
# Operations of the shared nfs_client: the kernel copies the same cumulative
# values into every mount's block, so they are counted from one block only.
CLIENT_OPS = {
    "SEQUENCE", "EXCHANGE_ID", "CREATE_SESSION", "DESTROY_SESSION", "GET_LEASE_TIME",
    "RECLAIM_COMPLETE", "BIND_CONN_TO_SESSION", "RENEW", "SETCLIENTID",
    "SETCLIENTID_CONFIRM", "DESTROY_CLIENTID", "NULL",
}
OP_LINE = re.compile(r"\s+([A-Z_0-9]+): (\d+) (\d+) (\d+) \d+ \d+ (\d+) (\d+) (\d+)")


def snapshot():
    """Return {mount: {"mounts": [...], "ops": {op: [ops, timeouts, queue, rtt, exec]}}}.

    Identical blocks are grouped by content, then keyed by their first mount
    path so the key stays stable while the counters move.
    """
    blocks, mount, lines = {}, None, []

    def close():
        if mount is None or not lines:
            return
        digest = hashlib.sha1("".join(lines).encode()).hexdigest()
        entry = blocks.setdefault(digest, {"mounts": [], "ops": {}})
        entry["mounts"].append(mount)
        if len(entry["mounts"]) > 1:
            return
        for line in lines:
            m = OP_LINE.match(line)
            if m and int(m.group(2)):
                entry["ops"][m.group(1)] = [int(m.group(i)) for i in (2, 4, 5, 6, 7)]

    with open("/proc/self/mountstats") as stats:
        for line in stats:
            if line.startswith("device "):
                close()
                m = re.match(r"device \S+ mounted on (\S+) with fstype nfs4? ", line)
                mount, lines = (m.group(1) if m else None), []
            elif mount is not None and OP_LINE.match(line):
                lines.append(line)
    close()
    return {min(entry["mounts"]): entry for entry in blocks.values()}


def main():
    now = snapshot()
    taken = time.time()
    try:
        with open(STATE) as f:
            prev = json.load(f)
    except (OSError, ValueError):
        prev = None
    with open(STATE + ".tmp", "w") as f:
        json.dump({"time": taken, "blocks": now}, f)
    os.replace(STATE + ".tmp", STATE)
    if prev is None:
        print("nfs-latency: baseline recorded")
        return

    per_op, timeouts, slow, seen_client_ops = {}, 0, [], set()
    for key, entry in now.items():
        before = prev["blocks"].get(key, {}).get("ops", {})
        for op, cur in entry["ops"].items():
            if op in CLIENT_OPS:
                if op in seen_client_ops:
                    continue
                seen_client_ops.add(op)
            old = before.get(op, [0, 0, 0, 0, 0])
            delta = [c - o for c, o in zip(cur, old)]
            if delta[0] <= 0:
                continue
            total = per_op.setdefault(op, [0, 0, 0, 0, 0])
            for i, value in enumerate(delta):
                total[i] += value
            timeouts += delta[1]
            mean_exec = delta[4] / delta[0]
            if (delta[0] >= MIN_OPS and mean_exec >= SLOW_MS) or mean_exec >= STALL_MS:
                where = "client" if op in CLIENT_OPS else key
                slow.append(f"{where}:{op}={mean_exec:.0f}ms/{delta[0]}")

    calls = sum(v[0] for v in per_op.values())
    ranked = sorted(
        ((v[4] / v[0], op, v) for op, v in per_op.items() if v[0] >= MIN_OPS), reverse=True
    )[:4]
    top = " ".join(f"{op}={mean:.0f}ms(rtt {v[3] / v[0]:.0f})x{v[0]}" for mean, op, v in ranked)
    interval = taken - prev["time"]
    degraded = bool(slow) or timeouts > 0
    prefix = "<4>" if degraded else "<6>"
    message = f"{prefix}nfs-latency: {interval:.0f}s calls={calls} timeouts={timeouts} slowest: {top or '-'}"
    if slow:
        message += " | slow: " + " ".join(sorted(slow)[:6])
    print(message)


if __name__ == "__main__":
    sys.exit(main())
