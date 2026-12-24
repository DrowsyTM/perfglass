# Record a workload

Use a snapshot to find a suspect. Start a recording **before** reproducing the slowdown if you need to know what happened during it. [Install perfglass](../README.md#install) first. The CLI and MCP server share the same [local recording history](../README.md#local-data-and-updates). Keep secrets out of labels.

## Check memory headroom

To see how close the machine comes to running out of memory during a build, omit `--pid`. Take a snapshot before the build, then start the build in another terminal while the recording runs. Adjust the duration to cover the build.

```powershell
$pc = perfglass snapshot | ConvertFrom-Json
$pc.memory | Select-Object ram_available_mib, commit_free_mib
$run = perfglass record --seconds 60 --compact | ConvertFrom-Json
$run.metrics.ram_available_mib
$run.metrics.commit_free_mib
```

`ram_available_mib` is available physical memory. `commit_free_mib` is how much more memory Windows can commit. Compare each pre-build reading with its `min` during the recording. The two lows can occur at different times (`min_at_ms`). They include other apps’ activity, so the difference isn’t the build’s private memory usage.

## Pick the right process

Suppose the preview in an editor freezes, but the editor itself looks idle. Find its PID and check its workers. Replace `1234` with a current PID throughout these examples.

| Question | MCP tool and arguments | PowerShell |
| --- | --- | --- |
| Which processes are using the GPU? | `process_usage` `{"sort_by":"gpu","limit":5}` | `perfglass processes --sort-by gpu --limit 5` |
| Which workers hold memory? | `process_usage` `{"pid":1234,"tree":true,"sort_by":"private"}` | `perfglass processes --pid 1234 --tree --sort-by private` |
| Is one thread busy? | `process_usage` `{"pid":1234,"threads":true}` | `perfglass processes --pid 1234 --threads` |
| Which disks and network interfaces are active? | `hardware_snapshot` `{"details":true}` | `perfglass snapshot --details` |

`process_usage` also accepts a case-insensitive `name` substring. Sort by `cpu`, `private`, `rss`, `read`, `write`, `gpu`, `vram`, `handles` or `pid`. Each call takes a fresh sample, so ranks can shift between pages (`offset`, `limit`).

To compare two running encoders, measure both **in the same call**. Substitute their PIDs in `process_usage` with `{"pids":[1234,5678],"window_ms":5000}` or `perfglass processes --pids 1234 5678 --window-ms 5000`. Compare `cpu_pct` alongside `gpu_engine` and `gpu_engine_pct` in `rows`.

Positive `VideoEncode` activity shows that process used a hardware encoder. It doesn’t prove equal output quality or throughput. You don’t need a second trace to establish GPU use. If you need NVIDIA session details, note that `nvidia-smi encodersessions` streams until stopped.

Use `pids` for 2–10 distinct processes, without other filters or paging. If a selected process exits or changes identity during sampling, the comparison fails rather than returning an incomplete group. For workers and threads, inspect one root with `pid` instead.

The default window is 500 ms; choose up to 10,000 ms to smooth short bursts. `window_ms` in the result is the measured process interval. CPU and I/O are rates over that interval; memory is a reading at the end. Use a recording instead if you need to see when a burst happened.

Choose a root process that stays alive. A snapshot follows only live parent links. A recording can keep tracking a worker after an intermediate parent exits if it already saw the link and the worker’s identity stays continuous. It can miss processes that start and finish between samples. If the root exits or its PID is reused, the run ends with `target_exited_or_reused`. The last sample covers the system only.

## Capture the freeze

With MCP, keep one server connection open. Call `start_recording` with:

```json
{
  "pid": 1234,
  "seconds": 30,
  "interval_ms": 500,
  "scenario": "open preview",
  "variant": "main",
  "devices": true
}
```

Wait for `id` before exercising the app. Substitute it for `ID` below. Only the connection that started the recording can mark, inspect or stop it while it’s live. It can run one recording at a time.

1. Leave the app idle for a few seconds. Call `mark_recording` with `{"run_id":"ID","label":"open preview"}` immediately before opening the preview.
2. Once the preview appears, call `mark_recording` again with `{"run_id":"ID","label":"preview ready"}`. Each `marker.elapsed_ms` timestamps receipt by the server, not an event inside the app. A run can hold 64 markers of up to 80 characters each.
3. Call `get_recording` with `{"run_id":"ID","wait_seconds":30,"compact":true}`. It waits up to 30 seconds. If you get progress instead of `state: complete`, call again. `stop_recording` with `{"run_id":"ID"}` saves an early stop, as does a normal disconnect.

If your client starts a fresh server on every call, record in a separate PowerShell window instead. The CLI blocks until the recording finishes and doesn’t support live markers.

```powershell
$run = perfglass record --pid 1234 --seconds 30 --interval-ms 500 --scenario "open preview" --variant main --devices --compact | ConvertFrom-Json
$run.id
$run.metrics
```

Omit the PID to monitor the whole machine. The default is 10 seconds at 1,000 ms. For 2–300 seconds use 500 or 1,000 ms for detail. Intervals of 5,000 or 10,000 ms also support longer runs, up to one hour. Above 300 seconds, omit frame capture. Duration must span a whole number of intervals.

## Find the busy window

Start with the compact summary (`perfglass show ID --compact`). It includes peaks, growth, frame tails, markers and quality flags. `extra_metrics` counts additional measurements. Omit `compact` to see all metrics, sustained leaders, device identities and source diagnostics.

- **Jump to a peak.** Use a metric’s `max_at_ms` or `min_at_ms`. For example, `get_recording` with `{"run_id":"ID","at_ms":4200}` or `perfglass show ID --at-ms 4200` selects the first process sample ending at or after 4.2 seconds.
- **Read adjacent samples.** Use `get_recording` with `{"run_id":"ID","offset":6,"limit":4}` or `perfglass show ID --offset 6 --limit 4`. Offsets start at zero. A positive limit (1–50) selects a page instead of the summary. `samples` is the total count so far; `timeline` holds the rows. Each row has `elapsed_ms`, `values` and process leaders. Continue at `next_offset`. During capture, a null `next_offset` means you’ve caught up, not that the run has ended.
- **Recover the ID.** `list_recordings` (`perfglass list`) shows recent saved runs, newest first. MCP also identifies the connection’s live run. Once saved, an ID works in other connections and in the CLI.

For a phase comparison, use the marker times as `start_ms` and `end_ms`. Pick a non-overlapping idle baseline from the same run. Here the preview took seconds 10–20 and the baseline was seconds 0–10. Call `inspect_window` after capture:

```json
{
  "run_id": "ID",
  "start_ms": 10000,
  "end_ms": 20000,
  "baseline_start_ms": 0,
  "baseline_end_ms": 10000,
  "metrics": ["cpu_pct", "tree_cpu_pct"]
}
```

```powershell
perfglass window ID 10000 20000 --baseline 0 10000 --metric cpu_pct --metric tree_cpu_pct
```

`mean_deltas` is preview minus idle. These are two phases, not independent repeats. `first_offset` and `last_offset` locate the samples. Statistics include only complete sample periods and whole frame intervals. `crossing_intervals` and `worst_crossing` describe excluded frames separately. The same freeze can appear on both sides of a boundary; don’t add the counts.

If a delta is missing, check `sample_coverage_pct` and `omitted`. Both phases need at least 80% time coverage and all selected samples must have the reading. A 1.5-second window at 500 ms can contain only two whole samples. For an exploratory split, use an actual sample’s `elapsed_ms` for the boundary. For a fixed action, keep the markers and measure longer phases. For a subsecond freeze, [inspect individual frames](frames.md).

## Identify the owner

- **A worker:** `attribution.worker_peaks` and `worker_sustained` exclude the root. The timeline’s `workers` shows individual samples. Match `pid` and `created`, not just the executable name. A short-lived worker can lead a peak without being a sustained leader.
- **Another process:** `attribution.peaks` and `sustained` rank processes outside the target tree. `background` shows each sample’s leading CPU, GPU, combined I/O and private-memory owners. These rankings exclude the recorder and its PresentMon child. A missing leader isn’t proof of idleness; check `source_issues`.
- **A thread:** `thread_usage.rows` covers the root only. Here 100% means one logical CPU. `target_hottest_thread_pct_one_logical` picks a winner each sample. Check `tid` and `created` before concluding the same thread stayed busy. State and wait reason describe one endpoint, not time spent waiting. Thread churn can leave usable rows but incomplete totals.
- **A device:** `devices:true` retains the physical disk with the most I/O operations per second and the interface with the highest throughput per sample. An idle sample has no leader. Use a detailed snapshot for queues, speeds, drops and errors on other devices.

## Check growth over time

For a ten-minute observation, use `start_recording` with `{"seconds":600,"interval_ms":5000}` or `perfglass record --seconds 600 --interval-ms 5000`. Add a PID to distinguish the app’s workers from the rest of the machine.

`attribution.private_growth` ranks consistent increases inside and outside the tree separately. Each entry includes the process’s first and last private memory readings (`start_mib`, `end_mib`) and their times. It needs eight readings and 80% coverage. The rate is the median pairwise slope in MiB/min across up to 25 observations. Changes of identity or tree membership split the series.

A growing cache, new workers and a leak can look alike. Check `tree_private_mib`, `tree_processes`, `tree_handles`, [remaining commit and kernel pools](../notes/counters.md#memory-and-io). Repeat over a longer window before moving to a heap profiler.
