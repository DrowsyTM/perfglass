# Compare builds

First decide what counts as the same work. For example, open the same project and pan through the same scene with both builds. Check that they finish the same work: a renderer submitting fewer frames may use less CPU without getting faster.

[Install perfglass](../README.md#install), warm up the app and choose a root PID that stays alive. Keep the display, power plan and background workload stable. Don’t overlap recordings. The CLI and MCP client share [local history](../README.md#local-data-and-updates).

## Measure a baseline and repeat it

Replace `1234` and `5678` with the respective process IDs. Run the first command in PowerShell, exercise the baseline build while it records, then repeat with the candidate. Both commands block until the recording ends.

```powershell
$a = perfglass record --pid 1234 --seconds 30 --scenario "warm pan" --variant main | ConvertFrom-Json
$b = perfglass record --repeat-from $a.id --pid 5678 --variant patch | ConvertFrom-Json
perfglass compare $a.id $b.id --metric tree_private_mib --statistic max
```

For frame pacing, [set up PresentMon](frames.md#set-up-frame-capture) and add `--frames display --target-fps 60` to the **first** recording only. Use the renderer PID.

With MCP, use these calls in order. Replace `A` and `B` with the returned IDs. After each start, exercise the app and wait for `state: complete` using `get_recording` on the same connection. If it returns progress, call it again.

| Tool | Arguments |
| --- | --- |
| `start_recording` | `{"pid":1234,"seconds":30,"scenario":"warm pan","variant":"main"}` |
| `get_recording` | `{"run_id":"A","wait_seconds":30,"compact":true}` |
| `start_recording` | `{"repeat_from":"A","pid":5678,"variant":"patch"}` |
| `get_recording` | `{"run_id":"B","wait_seconds":30,"compact":true}` |
| `compare_recordings` | `{"baseline":"A","candidate":"B","metrics":["tree_private_mib"],"statistic":"max"}` |

`repeat_from` inherits settings from a completed recording, not an early stop. Pass only the new `variant` and current PID for the same executable name. Omit the PID for a system recording. If recorded environment metadata changed, restore the conditions or start a new baseline. perfglass doesn’t replay input or verify a build’s identity.

## Read the result

Check `status`, `warnings` and `omitted` first. `mismatch` means conditions differed; `caution` flags limitations even when the settings match. Deltas are **candidate minus baseline**. A positive `max_deltas.tree_private_mib.delta` means the candidate had a higher measured peak. In a two-run comparison, `before_at_ms` and `after_at_ms` locate the respective extrema for `max` or `min`. [Inspect those samples](recordings.md#find-the-busy-window) to check which worker peaked.

`metrics` (repeatable `--metric`) filters sampled counters, not frame deltas or safety checks. `statistic` selects `mean` (default), `min`, `max`, `p95` or `change` for those counters. Use keys from the full recording summary.

- `p95` is the nearest-rank percentile of observed samples, not a percentage of wall time. It requires 20 readings per run. Missed samples make repeated extrema and p95 inconclusive.
- `change` is last minus first, not a rate. Check `sample_span_ms`, which excludes the initial wait. Unknown spans or a spread over 1% make repeated net changes inconclusive. For unequal periods, compare [growth rates](recordings.md#check-growth-over-time).
- Frame deltas require one reliable swapchain per run with matching modes, budgets and presentation settings. When observed frame time differs by more than 1%, compare `hitches_per_s` instead of raw counts. An empty `frame_deltas` isn’t evidence of equal performance.

## Check variation

Alternate A and B, preferably at least three times each. Use 1–10 distinct IDs per group, with the same `variant` within each group. Replace the example IDs below with actual IDs from `perfglass list` or `list_recordings`.

```powershell
perfglass compare "A1,A2,A3" "B1,B2,B3"
```

For `compare_recordings`, pass arrays: `{"baseline":["A1","A2","A3"],"candidate":["B1","B2","B3"]}`.

perfglass compares medians of per-run statistics, never pooled samples. Check the ranges and median absolute deviations. Sparse repeats, mismatched conditions or overlapping ranges can yield `inconclusive`. `separated_ranges` means these observed ranges didn’t touch. It doesn’t establish statistical significance or causation.

## Example: How much CPU did hardware encoding save?

We ran FFmpeg 7.1.1 on a Core i5-12600KF and an RTX 3090, alternating the x264 software encoder with NVIDIA’s NVENC hardware encoder three times each. FFmpeg reported 420 frames in every run. We measured CPU use, not video quality or maximum encoding speed.

| H.264 encoder | FFmpeg mean CPU share in each run | Median |
| --- | --- | ---: |
| `libx264` | 9.595%, 10.038%, 9.559% | 9.595% |
| `h264_nvenc` | 0.379%, 0.273%, 0.536% | 0.379% |

`compare_recordings` reported **9.216 percentage points less CPU** for FFmpeg with NVENC. Each percentage is a share of the whole machine’s CPU capacity. All six recordings had 20 readings, matching capture settings and no warnings. Other apps’ CPU use isn’t part of `target_cpu_pct`.

To try the same workload, use an FFmpeg build with both encoders and a GPU that supports NVENC. This command generates a 1080p test pattern at 30 frames per second and discards the encoded video:

```powershell
ffmpeg -re -f lavfi -i testsrc2=size=1920x1080:rate=30 -frames:v 420 -c:v libx264 -b:v 6M -f null -
```

1. Start the encoder and target the actual `ffmpeg.exe` PID, not a launcher. After two seconds of warmup, call `start_recording` with `seconds: 10`, `interval_ms: 500`, `scenario: "1080p30 test pattern"` and `variant: "libx264"`. The workload lasts about 14 seconds, so automate the start or have your agent launch the command and capture its PID.
2. Wait for the recording and encoder to finish. Switch `-c:v` to `h264_nvenc`, then use `repeat_from` with the new PID and variant. Alternate until you have three runs per encoder.
3. Pass the two groups to `compare_recordings` with `metrics: ["target_cpu_pct"]`. Check `warnings` and `mean_deltas.target_cpu_pct`.
4. To inspect GPU activity alongside CPU use, call `get_recording` with the first NVENC run’s ID, `offset: 1` and `limit: 1`. In our run, FFmpeg used 50.9% of its busiest GPU engine in the sample ending at 1.02 seconds. That isn’t whole-GPU utilization.
