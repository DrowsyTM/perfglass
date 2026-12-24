# What the counters measure

A missing value is not zero. Look at the source’s `status` and diagnostic before interpreting a gap. Use `perfglass snapshot --details` or `hardware_snapshot` with `{"details":true}` for individual devices, adapters, logical CPUs and supported sensor channels.

## CPU

`cpu_pct` is a share of whole-machine capacity, not Task Manager’s frequency-adjusted utility. One fully busy thread on a machine with 16 logical CPUs accounts for about 6.25% of that capacity. In a [thread ranking](../guides/recordings.md#identify-the-owner) the same thread can read 100%.

`busiest_logical_pct` can reveal load hidden by the average. A logical CPU with no advancing ticks has no individual estimate. `cpu_performance_pct_nominal` is performance while executing relative to nominal performance, not a clock in MHz. DPC and interrupt time are part of CPU work; don’t add them to utilization.

## Memory and I/O

`ram_available_mib` describes physical memory available for use. `commit_free_mib` describes how much more memory Windows can commit before hitting the commit limit. Either can run low independently. `private_mib` is private committed memory; `rss_mib` is resident memory and can include shared pages. For unexplained system growth, check `kernel_paged_mib` and `kernel_nonpaged_mib` alongside [process growth](../guides/recordings.md#check-growth-over-time).

Process I/O includes non-disk transfers. `pages_in_s` includes file-backed reads, not just pagefile activity. Disk latency is unavailable without completed transfers. Network totals use active hardware interfaces because virtual interfaces can report the same traffic twice.

## GPU

Windows GPU utilization here means the **busiest individual engine**, not the sum of engines. During counter churn or resets, `gpu_engine_observed_pct` shows positive work on stable counters only. It can identify a busy process but cannot establish spare capacity. It never replaces complete engine readings in summaries.

Per-process dedicated and shared memory span adapters and can include shared allocations. Don’t add up processes to infer adapter usage. DXGI capacities belong to logical adapters, not individual physical nodes.

Where the NVIDIA driver exposes NVML, those measurements cover a whole device. `idle` isn’t thermal throttling. Device averaging periods can be longer than the sampling interval.

In a targeted recording, `target_gpu_engine` names the busiest engine when `values.target_gpu_engine_pct` is positive. With incomplete counters, `target_gpu_engine_observed` names only the busiest engine we could measure. Its reading is `gpu_engine_observed_pct.target`. A different engine may lead in the next sample.

## CPU sensors

Temperature, power and clock channels depend on a running HWiNFO Sensors instance with Shared Memory Support or an already configured MSI Afterburner monitor. perfglass doesn’t launch either. Their absence doesn’t disable Windows counters. The default snapshot keeps package and die readings and the maximum for each other metric and unit. Check publisher timestamps: polling faster doesn’t create new sensor readings.

## Timing and coverage

[Recording and phase](../guides/recordings.md#find-the-busy-window) means weight valid readings by the time between process sample endpoints, starting at capture time. Gauges are sampled, not continuously measured. A delayed reading can’t tell you what happened inside the gap. `count` includes valid observations; `change` is last minus first observed value. Sample p95 requires 20 readings.

CPU, sensor and process reads aren’t simultaneous. Inspect `cpu_elapsed_ms`, `window_ms`, `process_window_ms` and `collection_ms` on timeline samples. In the full summary, `source_issues` gives the first affected time, count and latest diagnostic for each affected source. `collector_cpu_ms` covers the perfglass process during sampling. It excludes setup, postprocessing and the separate PresentMon child, so it isn’t the full cost of tracing.
