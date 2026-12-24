# perfglass

[![Windows x64](https://img.shields.io/badge/Windows-x64-326b85?style=flat-square)](#install) [![Python 3.12+](https://img.shields.io/badge/Python-3.12%2B-326b85?style=flat-square)](pyproject.toml) [![MCP over stdio](https://img.shields.io/badge/MCP-stdio-287869?style=flat-square)](#connect-an-mcp-client) [![MIT license](https://img.shields.io/badge/License-MIT-287869?style=flat-square)](LICENSE)

**perfglass gives AI agents live Windows performance data through MCP.** You describe the slowdown. Your agent chooses what to measure, from hardware load to individual threads and frame times. You can also get the same measurements as JSON from the local CLI.

[Install](#install) · [Connect via MCP](#connect-an-mcp-client) · [Try PowerShell](#try-it-in-powershell) · [Guides](#investigate-a-slowdown)

## “Why does the preview keep freezing?”

We gave two agents the same model, prompts and tools: PowerShell, Python and PresentMon. One also had perfglass.

Both caught the same **1.958-second gap between frame submissions** in a Direct3D test app. Then we closed the app and asked: **Which process was using the CPU during that freeze?**

| Without perfglass | With perfglass |
| --- | --- |
| Correctly determined that the application was idle.<br><br>Couldn't identify the responsible worker because its measurements hadn't retained child-process activity.<br><br>**Investigation incomplete.** | Identified **`ffmpeg.exe`, PID 38188**, consuming up to **15.78% of machine CPU** while the renderer was idle.<br><br>Recommended investigating synchronous waits on the worker.<br><br>**Confirmed against the application's independent instrumentation.** |

Neither agent saw the app’s log. It confirmed the renderer waited for that exact worker. A custom script could also have captured [the worker activity alongside the frame timings](guides/frames.md#which-process-was-busy-during-the-freeze).

## Investigate a slowdown

| You ask | How your agent can investigate |
| --- | --- |
| “Why is my PC lagging?” | It checks [CPU, GPU, memory and disk activity](notes/counters.md), then looks for the apps competing for those resources. |
| “Why does this app slow down over time?” | It [records the app and its workers](guides/recordings.md) to see if one process keeps growing or the app keeps starting new workers. |
| “Why does my game keep stuttering?” | It [captures frame timings](guides/frames.md). In a [test scene](guides/frames.md#how-to-read-the-example) it found four pauses about 2.3 seconds apart, a clue to look for recurring work. |
| “Did my change help?” | It [compares repeated runs](guides/comparisons.md) to see whether the improvement stands out from normal variation. |

## Install

The MCP server and CLI both return JSON. perfglass [stores recordings locally](#local-data-and-updates) and never uploads them.

On **Windows x64**, install [uv](https://docs.astral.sh/uv/getting-started/installation/) and clone or download this repository. Open PowerShell in the folder containing `pyproject.toml`:

```powershell
uv tool install --python 3.12 .
perfglass --version
```

This installs both the CLI and the MCP server. If PowerShell can’t find `perfglass`, run `uv tool update-shell` and open a new terminal.

CPU usage, memory, disk and process measurements need no administrator access or separate monitoring app. For frame timing, run `perfglass install-presentmon` once and check [trace permissions](guides/frames.md#set-up-frame-capture). Optional [CPU temperature, power and clock readings](notes/counters.md#cpu-sensors) come from HWiNFO or MSI Afterburner.

## Connect an MCP client

The local server starts idle, communicates over stdio and opens no network port. It can observe apps but can’t stop them or change system settings. Use a trusted client: it can send process names, device identifiers and other results to a model provider.

After [installation](#install), add `perfglass` to your client’s MCP configuration:

```json
{
  "mcpServers": {
    "perfglass": { "command": "perfglass", "args": ["serve"] }
  }
}
```

If the client can’t find `perfglass`, use the full path from `(Get-Command perfglass).Source` with forward slashes in JSON. Restart the client and ask about a symptom, for example:

> Why does my whole PC slow down whenever I build this project?

Your agent might first check available memory with `hardware_snapshot`. If the machine looks fine between builds, it can record the next build and [look for a spike](guides/recordings.md#find-the-busy-window) that a snapshot missed. To verify the connection, look for a successful perfglass call in your client’s tool log.

## Try it in PowerShell

**Which app used the most CPU when the machine was busiest?** Run this and reproduce the slowdown during the ten-second recording:

```powershell
$run = perfglass record --seconds 10 --interval-ms 500 --compact | ConvertFrom-Json
$peak = $run.metrics.cpu_pct.max_at_ms
$sample = perfglass show $run.id --at-ms $peak | ConvertFrom-Json
$sample.timeline[0].top_cpu | Format-Table name, pid, cpu_pct
```

`$run.metrics.cpu_pct.max` is the system peak. The table shows the leading process **in that sample**, not its own peak across the run. [Inspect nearby samples](guides/recordings.md#find-the-busy-window) to see whether it stayed busy.

## Local data and updates

The CLI and MCP server share the last 50 completed or stopped recordings in `%LOCALAPPDATA%\perfglass\history.sqlite3`. Recordings include labels, process and device identities, samples and any requested frame intervals. Keep secrets out of labels. perfglass doesn’t save command lines, screenshots or raw trace logs. To clear history, close clients and remove the database.

**Update:** disconnect clients, update your checkout and run `uv tool install --python 3.12 --reinstall-package perfglass .` from its root. Check `perfglass --version` before reconnecting.

**Development:** run the Windows tests from the repository root:

```powershell
uv run --locked --python 3.12 python -m unittest discover -s tests
```
