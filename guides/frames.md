# Inspect a frame hitch

Use a renderer’s **display changes** to investigate what reached the screen. Use its **present calls** to investigate when the app submitted work. A renderer can submit frames that never appear, and the display stream can include repeated or generated frames. Don’t compare one mode against the other.

## Set up frame capture

After [installing perfglass](../README.md#install), run this once from PowerShell:

```powershell
perfglass install-presentmon
```

This downloads the standalone x64 executable from [Intel PresentMon 2.6.1](https://github.com/GameTechDev/PresentMon/releases/tag/v2.6.1) to `%LOCALAPPDATA%\perfglass` if absent. perfglass verifies the pinned SHA-256 before installation and launch. If verification fails, move the suspect file aside without running it and retry the installer. The MCP tools never install software.

Each frame recording starts its own PresentMon process and Windows event trace (ETW) and cleans up its temporary files. You don’t need a running PresentMon service. If Windows denies ETW access, check **Performance Log Users** membership. Sign out and back in after a membership change. Don’t elevate the MCP client.

## Capture the renderer

Find the **renderer PID**, not a launcher or a parent that dispatches work. `perfglass processes --sort-by gpu` can help. Replace `1234` below. Recordings include [local process and device information](../README.md#local-data-and-updates).

For MCP, call `start_recording` with:

```json
{
  "pid": 1234,
  "seconds": 30,
  "frames": "display",
  "target_fps": 60,
  "scenario": "warm pan",
  "variant": "main"
}
```

Reproduce the hitch after you receive `id`. Use that ID for `get_recording` with `{"run_id":"ID","wait_seconds":30,"compact":true}` on the same connection. Repeat if still recording.

Or run this in PowerShell while you exercise the app:

```powershell
$run = perfglass record --pid 1234 --seconds 30 --frames display --target-fps 60 --scenario "warm pan" --variant main --compact | ConvertFrom-Json
$run.frames.chains | Format-Table swapchain, status, coverage_pct, p99_ms, max_ms, worst_index
```

Check `frames.status`, `issues`, `etw_loss` and each chain’s `coverage_pct` and `limitations`. A swapchain is a sequence of buffers the renderer presents. perfglass retains interval evidence for up to eight of the busiest chains.

- `no_trace_rows` means the trace supplied no rows, not that the app rendered zero frames. Check the PID and keep the app rendering during the capture.
- If display timing is missing, try `frames: "present"` (`--frames present`). Even on one machine, Windows can provide display timing for one renderer but not another.
- Missing timestamps aren’t dropped-frame counts. Excluded rows can include setup and drain. You can inspect a partial trace, but perfglass won’t use it for frame deltas.

## Zoom in on one gap

For 60 Hz, a 33 ms gap can matter even though it falls below the built-in **50 ms** hitch threshold. To see intervals of at least 25 ms overlapping seconds 4–5, call `frame_intervals` after the recording ends:

```json
{
  "run_id": "ID",
  "start_ms": 4000,
  "end_ms": 5000,
  "min_ms": 25,
  "context": true
}
```

```powershell
perfglass frames $run.id --start-ms 4000 --end-ms 5000 --min-ms 25 --context
```

When multiple chains are present, specify `swapchain` (`--swapchain`) using the address from the summary. Unlike [phase statistics](recordings.md#find-the-busy-window), this query includes gaps crossing either boundary. Check the selected chain’s `status` and `chain_limitations` as well as the overall `trace_status`.

- **Longest gap:** omit `start_ms`, `end_ms` **and** `min_ms`. Set `offset` to the chain’s `worst_index`, `limit` to 1 and `context` to true. The longest gap can be shorter than 25 ms.
- **Neighbors:** keep those filters off, start a few indices earlier and increase `limit`. `index` is zero-based within a chain. To page through a filtered query instead, reuse `next_offset` unchanged with the same filters.
- **Resource activity:** `context` includes up to five distinct overlapping samples. If `context_omitted` is positive, use `get_recording` with `offset` and `limit` to read from `first_sample_offset` through `sample_offset`. A null end offset means the frame ended after the last sample.

A CPU spike in the same half-second window is a lead, not a cause. Display `stages` describe only the row ending the interval. Intervening submissions may lack display timing. Some zeros can mean unavailable, and stage times overlap. Don’t add them.

## Which process was busy during the freeze?

In the [preview investigation](../README.md), two sessions of the same model (GPT-6.3 Astra, medium reasoning) watched the same test app. Both were asked to keep frame and resource data for a follow-up. The app logged its own submission times and the PID it waited for, independently of both sessions.

The agent with perfglass recorded 12 seconds in `present` mode at a 500 ms resource interval. Its longest gap ran from **6.398 to 8.356 seconds**. Here are the five overlapping samples from the saved timeline, rounded for display:

| Sample end | Renderer CPU | Worker CPU |
| ---: | ---: | ---: |
| 6.532 s | 0% | — |
| 7.032 s | 0% | 0.20% |
| 7.557 s | 0% | 11.54% |
| 8.046 s | 0% | 15.78% |
| 8.531 s | 0% | — |

In all three samples wholly inside the gap, the leading worker was **`ffmpeg.exe` (PID 38188)**. The percentages are shares of whole-machine CPU capacity over each sample, not averages over the entire freeze. A dash means no worker registered positive CPU use in that sample, not that no worker ran.

For your own recording, [capture the renderer](#capture-the-renderer), then use the [longest-gap query](#zoom-in-on-one-gap) with `context: true`. Compare `values.target_cpu_pct`, `workers.cpu` and `background.cpu` in each `context` entry. Check [process identities](recordings.md#identify-the-owner) across samples. The overlap pointed to a worker; only the app’s log proved the renderer waited for it.

## Read the budget

`target_fps` (1–1,000) sets a budget in either mode. `over_budget` counts intervals longer than `1000 / target_fps` ms plus `budget_tolerance_ms` (default 0.001 ms). It can count ordinary jitter, not just missed refreshes. For 59.94 Hz with 0.1 ms of slack, use `--target-fps 59.94 --budget-tolerance-ms 0.1`. Keep both fixed when [comparing runs](comparisons.md).

`over_budget_time_pct` and `hitch_time_pct` divide the full duration of qualifying intervals by total observed interval time. The 1% low is 1,000 divided by the mean duration in milliseconds of the slowest 1% of intervals, rounding the count up. It’s unavailable below 100 intervals.

## How to read the example

The same Direct3D 11 scene averaged about 50 frame submissions per second with and without deliberate pauses. The longest gap was 151 ms with pauses and 52 ms without.

![Two ten-second recordings. With pauses: 49.33 submissions per second, four gaps of at least 50 ms, longest 150.71 ms. Without injected pauses: 50.05 per second, one such gap, longest 52.01 ms.](frame-gaps.svg)

Each spike shows the time between submissions, not time on screen. The figure plots `duration_ms` at `end_ms` for two 10-second `present` captures on the same scales. Dots mark intervals of at least 50 ms.

In the first run, `frame_intervals` with `min_ms: 50` and `context: true` returned four gaps. They began at 1.18, 3.41, 5.84 and 8.04 seconds. The starts were 2.20–2.43 seconds apart, a clue to check for periodic work. The longest gap was at index 172:

```json
{
  "index": 172,
  "start_ms": 3413.1936,
  "end_ms": 3563.9058,
  "duration_ms": 150.7122,
  "first_sample_offset": 6,
  "sample_offset": 7
}
```

Sample 6 ended at 3,516 ms, partway through the gap. Whole-machine CPU usage averaged 3.95% in that sample and 8.03% in sample 7. Looking up only the sample at the end of the gap would miss the first 103 ms of it. Neither average tells you what a single thread did during those milliseconds.

The traces cover 99.73% and 99.50% of their windows. Neither lost ETW events, but the renderer wasn’t always in the foreground. These are examples of what averages conceal, not a benchmark of a particular build. The chart was drawn from the returned JSON; perfglass itself returns measurements.
