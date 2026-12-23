# cprm

<!-- ccid:security:begin (rendered by ccid render; do not edit by hand) -->
**Security and dependencies:** watched by Renovate (with OSV vulnerability alerts); an update is merged only when its tests pass. See the [security policy](SECURITY.md).
<!-- ccid:security:end -->

Writes every file the Prometheus-compatible engine (vmagent, vmalert on VictoriaMetrics) reads on the observability
box: scrape and probe targets, alert rules, recording rules, the metric allow-list and the exporter settings.
Contract: `todo/active/observability/contracts/CONTRACTS.md` (section 4 is this tool's output).

`cprm obs-gen` is the former standalone `obs-gen` tool, now a subcommand (`src/obsgen.rs`): from a dump of the rules of an existing
rule engine (`kubectl get vmrule -A -o json`) and the list of its metric names it derives the minimal critical alert rules, the
recording rules they read and the metric allow-list a second engine needs to fire the same alerts. The separate binary is gone; its
inputs and outputs are unchanged and were checked byte for byte against the files the standalone tool had produced.

The repository holds a second, independent tool, [edge-silence](#edge-silence), as a member of the cargo workspace: `cargo build`
at the root builds cprm, `cargo build -p edge-silence` the other one, `cargo test --workspace` tests both.

## Use

```
cprm --registry registry.json --dashboards <cgrf out dir> --out <dir> [--target-suffix nb.corbet.ch] [--rules-file rules.json]...
cprm obs-gen --rules vmrules.json --names names.txt [--exclude-alert NAME]... --out-rules rules.json --out-allowlist allowlist-critical.json
```

Output goes to `<dir>/prometheus/`: `targets/<job>.json`, `rules/alerts.yml`, `rules/recording.yml`, `allowlist.json`,
`exporters.json`, `manifest.json` (written last). Output is deterministic; `generation` is the SHA-256 of the registry
bytes, and cprm refuses dashboards carrying another generation. Each run writes a fresh directory `prometheus.<n>` next to the target and switches the symlink `<dir>/prometheus` to it
with one atomic rename, then removes the previous directory: no stale files, nothing to clean by hand.

Check: `scripts/check.sh registry.json <dashboards dir>` runs `promtool check rules` and `vmalert -dryRun`; `cargo test --workspace`
runs promtool too when it is on `PATH` (`nix shell nixpkgs#prometheus.cli`; promtool lives in the `cli` output).

## edge-silence

`edge-silence` creates a time-bounded Alertmanager silence and leaves everything else alone. It posts to the Alertmanager of the
observability host through `ssh` (the only program it ever spawns, with a fixed argument vector; all input travels in the JSON body on
stdin). A refused connection is retried up to three times, a failed request never is, so a retry cannot create a second silence.

```
edge-silence <hostname> <minutes> [--reason TEXT] [--creator NAME] [--dry-run]
edge-silence fra-node <minutes> [--reason TEXT] [--creator NAME] [--dry-run]
edge-silence expire <silence id>
```

| Form | What it silences |
|---|---|
| `<hostname> <minutes>` | the three edge alerts (`EdgeAppDown`, `PublicProbeDown`, `CertificateExpiresSoon`) of one public hostname below `corbet.ch`, for 1 to 60 minutes |
| `fra-node <minutes>` | the fixed list of alerts a planned node window of the Frankfurt cluster trips (the list is `NODE_ALERTS` in `edge-silence/src/main.rs`), for 1 to 60 minutes; the DRBD resync and verify alerts stay live |
| `expire <id>` | ends a silence early, only when it was created by `edge-silence` (its comment says so) and is still active |

Prints `silence <id> <hostname|fra-node> until <time>` on success. `--dry-run` prints the request body and contacts nothing. The
hostname is validated (lowercase labels, the zone suffix is a constant), the reason is printable ASCII up to 200 characters, the
creator `[A-Za-z0-9_.-]` up to 64.

| Variable | Meaning |
|---|---|
| `EDGE_SILENCE_SSH` | `user@address` of the observability host. Unset, the placeholder `root@observability-host` is used and the call fails closed |
| `EDGE_SILENCE_SSH_HOSTKEY_ALIAS` | passed to ssh as `-o HostKeyAlias=<alias>` when the host key is pinned under another name |
| `EDGE_SILENCE_SSH_JUMP` | optional `-J <jump>` host; unset means a direct connection |
| `USER` | default creator |

The zone suffix, the edge alert names and the node alert list are constants at the top of `edge-silence/src/main.rs`. The alerts
themselves are defined in the deployment's own rule files, not by cprm: a change of an alert name there is a change of the constant here.

## Attention rules (foveal collection, charter D64)

`rules/attention.yml` holds, for every collected device that reads a node exporter, one `DeviceAttention` rule per watched
reading (cpu busy, memory used, disk space, disk I/O pressure, network errors; `subsystem` = cpu | memory | disk-io | disk-space | network).
A rule fires BEFORE the matching alert: level within 80 percent of the alert's threshold (a lower bound such as free space:
threshold / 0.8), or a fast change (`predict_linear` over a subquery reaches the threshold within a horizon while the reading is
already above half of it). Labels: `kind="attention"`, `device`, `host_name`, `site`, `subsystem`, `reason`; no `severity`, so
Alertmanager's default route drops them. They are evaluated every 15 s. Their firing state (`ALERTS{kind="attention"}`) is what
the observability box tells the relay, and the relay serves the focus lists the devices' Collectors scrape at 1 s. The file is
separate on purpose: `alerts.yml`, `recording.yml`, the allow-list, the exporter settings and the targets are byte for byte what
they were; only `manifest.json` gains the new path.

## Alerts

Alerts read `registry.json` alone (B9). One group `device.<name>` per device; labels `host_name`, `site` (site code),
`severity`, `screen` (= device name); every rule is filtered by the device's own `readings` matchers (`{M}` below).
A device with `collected: false` gets no alert; a device gets only what its readings can feed.

| Alert | Expression (M = the matchers) | for | Origin |
|---|---|---|---|
| `DeviceDown` (probe) | `(probe_success{M} == 0) or absent_over_time(probe_success{M}[5m])` | 3m | adapted: blackbox probe; regex matchers keep no labels in `absent`, the rule's static labels name the device |
| `DeviceDown` (node) | `(up{M} == 0) or absent(up{M})` | 5m | mixin-style target-down; a dead node leaves only a missing series |
| `DeviceCpuSaturated` | busy share (1 - idle / number of CPUs) `> cpu_busy_pct` | 15m | node-mixin `NodeCPUHighUsage` (90 percent, 15m) |
| `DeviceMemoryLow` | `100 - MemAvailable/MemTotal*100 > memory_used_pct` | 15m | node-mixin `NodeMemoryHighUtilization` (90 percent, 15m) |
| `DeviceDiskFull` | `(avail/size*100 < disk_free_pct) unless (node_filesystem_readonly == 1)` | 30m | node-mixin `NodeFilesystemAlmostOutOfSpace` critical (5 percent, 30m); virtual filesystems excluded; `unless` keeps every filesystem of a device that does not send `node_filesystem_readonly` |
| `DeviceIoSaturated` | `rate(node_pressure_io_waiting_seconds_total[5m]) * 100 > io_pressure_pct` | 15m | not in the mixin (it has none on PSI); our threshold |
| `DeviceNetErrors` | receive or transmit errors per packet `> net_error_ratio`, each direction on its own | 1h | node-mixin `NodeNetworkReceiveErrs` / `NodeNetworkTransmitErrs` (2m rate, 1 percent, 1h) |
| `DeviceKernelErrors` | EDAC errors in 1h, failed MD disks, OOM kills in 15m, over `readings.kernel` | 0 | not in the mixin; only for devices with `readings.kernel` |
| `DeviceHeartbeatLate` | one rule per heartbeat: `(time() - max(last_over_time(M{rest}[<d>s])) > d) or absent_over_time(M{rest}[<d>s])`, d = `deadline_s`; static labels = the heartbeat's equality matchers (`check`) | 5m | `readings.heartbeat` (one object or a list); `matchers` must carry `__name__="M"`, the metric is a last-success timestamp. The whole deadline window is read, so a transport gap shorter than the deadline is not a late heartbeat; `max` over the label sets, so the orphaned old series of a relabelled sender does not page. o11y-box's Alertmanager rule in infra (landing with the registry change) inhibits it while `DeviceDown` fires with the same `host_name`; cprm writes no inhibition |

Thresholds: the registry's `thresholds` object, every key required, no other key accepted: `cpu_busy_pct`, `memory_used_pct`,
`disk_free_pct`, `io_pressure_pct` (each in (0, 100)), `net_error_ratio`, `attention_share` (each in (0, 1)); at most four decimals (so
every derived level is exact at the eight decimals the rules print and cgrf's steps round to); `disk_free_pct / attention_share` below 100 (0.8 today: the 90/90/5/40/0.01 of the table
and the 80 percent of the attention rules). cgrf refuses the same values. cgrf reads the same table for the tile colours (red at the alert, yellow at the attention level), so a screen and its
alert never disagree.

Severity: `critical` pages for the classes `host`, `k8s-node`, `cld`, `cloud-vm`, `obs` on `DeviceDown`, `DeviceDiskFull`
and `DeviceHeartbeatLate`; everything else is `warning` (displayed). Class picks: `cld` has only the probe `DeviceDown`;
`DeviceKernelErrors` exists only where `readings.kernel` does.

## Recording rules

One rule per INTERNAL dashboard panel with `corbet.record` (public panels read the recorded series, contract 3b), identical ones merged:
`record: corbet:tile:value`, `expr` = `targets[0].expr`, `labels` = `record.labels`. Panels without an expression
(greyed tiles) and panels that already read `corbet:tile:value` are skipped.

## Allow-list and exporters

`allowlist.json` lists every raw metric name the alert, attention and recording expressions read, found by parsing PromQL with the
`promql-parser` crate. `le_keep` keeps obs-gen's rule: a `_bucket` metric keeps only the `le` values every reading
selector names. `job_keep` is the same on the `job` label for every metric: `metric -> "a|b|(?:re)"` when EVERY selector
reading the metric names its job (`=` or `=~`), no entry otherwise (a job-scoped rule set must not keep a name from jobs no
rule reads: `apiserver_request_total{job="apiserver"}` on srv, not Frankfurt's apiserver job). Series the engine itself
writes (`ALERTS`, names with a colon) are not listed.

`--rules-file F` (repeatable): a Prometheus rule file (`{"groups":[{"rules":[{"expr": ...}]}]}`), JSON as Nix's toJSONFile writes it
or YAML as vmalert reads it (`yaml-rust2`; one document; `{}`, `--- {}` and an empty stream are empty files) that the box evaluates besides cprm's own rules (the generic groups, domain rules, the rules
ported from Vultr). Every `expr` in it, alert and record alike, joins `allowlist.json` (metrics, `le_keep`, `job_keep`,
`selectors`) and every class of `exporters.json`, like a non-device screen; names its `record` rules write are not raw series
and stay out. cprm writes no rule from these files. Without `--rules-file` the output is what it was (golden test). `exporters.json` maps
the metric names of each class (its devices' alerts, plus the recordings of its screens; site, overview and topology
recordings count for every class) to node_exporter collectors (`disable_defaults` plus `collectors`; names no table
entry maps are listed as `unmapped_metrics`) and kube-state-metrics `--metric-allowlist` regexes.

## Targets

`targets/<job>.json` (file_sd): one group per probed `cld` device (job from its `probe` matchers, target
`readings.probe_target`, else `<name>.<--target-suffix>`, default `nb.corbet.ch`) and the `obs` device's own node exporter (`127.0.0.1:9100`); every group has `host_name` and `site`.
Other nodes push their series, so they have no target.

## CONTRACT QUESTIONS

1. (settled) heartbeat matchers must name their metric: a nameless selector also matches the ALERTS series of its own rule
   (it never fired). cprm refuses such a registry; `allowlist.json` `selectors[]` stays for other nameless selectors.
2. (settled) probe targets: `readings.probe_target`, else `<device name>.<--target-suffix>`.
3. `manifest.json` `files[]` paths are relative to the `prometheus/` directory.
4. (settled by contract 3b) public panels are not sources; recordings come from internal dashboards only.
5. (settled by contract 3b) no public/internal clash any more.
6. Greyed tiles carry `corbet.record` but no expression; cprm records nothing for them.
7. `DeviceDown` also exists for node-reading devices (`up{M} == 0`), beyond the contract's probe-only `cld` case, since
   the `alive` tile lists it for every device. Whether `up` carries the `node=` label of today's selectors is unverified.
8. Severity classes and the PSI/EDAC thresholds above are my choice; the contract names none.

## Releases

Each release is two static Linux binaries, `cprm-v<version>-x86_64-unknown-linux-musl` and
`edge-silence-v<version>-x86_64-unknown-linux-musl`, and the two [laptop scripts](#laptop-measuring-scripts),
`battery-log-v<version>.py` and `nfs-latency-report-v<version>.py`, with a `SHA256SUMS` file, on the forge's release
page. The binaries need no libraries at run time: download them, compare the checksums, and run them (`cprm --version` and `edge-silence --version`
name the release). A release is built from the tagged commit by `.ci/release-build.sh`, only when one is dispatched.

## Laptop measuring scripts

`contrib/laptop/` holds two Python scripts, released as files beside the binaries:

| File | What it does |
|---|---|
| `battery-log.py` | Logs discharge sessions while on battery (`run`, `sample`, `summary`); tests in `battery-log.test.py`. |
| `nfs-latency-report.py` | One journal line per run with the NFS client latency since the last run, from `/proc/self/mountstats`. |

## Licence

`LGPL-3.0-only WITH LGPL-3.0-linking-exception`, as `cdate`.
