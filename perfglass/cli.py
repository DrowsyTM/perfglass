"""Command-line JSON interface. Only `serve` speaks MCP on stdout."""

import argparse
import json
import sqlite3
import sys
from typing import get_args

import psutil

from . import __version__
from .analysis import SORT_FIELDS, Statistic, overview
from .history import History


def _bounded(low: int, high: int):
    def parse(text: str) -> int:
        value = int(text)
        if not low <= value <= high:
            raise argparse.ArgumentTypeError(f'expected {low}..{high}')
        return value
    return parse


def _options() -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog='perfglass', description='Measure Windows resources and frame times. Results are JSON.')
    parser.add_argument('--version', action='version', version=f'%(prog)s {__version__}')
    commands = parser.add_subparsers(dest='command', required=True)
    commands.add_parser('serve', help='start the local MCP stdio server')
    commands.add_parser('install-presentmon', help='install the verified frame capture binary in Local AppData')
    snapshot = commands.add_parser('snapshot', help='measure system headroom and device sensors')
    snapshot.add_argument('--details', action='store_true', help='include device, adapter and logical CPU details')
    processes = commands.add_parser('processes', help='rank processes by activity or memory')
    processes.add_argument('--sort-by', choices=sorted(SORT_FIELDS), default='cpu')
    processes.add_argument('--window-ms', type=_bounded(500, 10000), default=500,
                           help='sample rates over one shared window (500–10000 ms)')
    processes.add_argument('--name', help='case-insensitive name substring')
    processes.add_argument('--pids', nargs='+', type=_bounded(1, 2**32 - 1),
                           help='compare 2–10 distinct processes together, without --pid, --name, --tree or --threads')
    processes.add_argument('--tree', action='store_true', help='include live descendants of --pid')
    processes.add_argument('--threads', action='store_true', help='show hottest threads in --pid')
    record = commands.add_parser('record', help='record a workload, save locally and print its summary')
    record.add_argument('--repeat-from', metavar='ID', help='inherit a baseline; supply only a fresh PID and variant')
    record.add_argument('--seconds', type=_bounded(2, 3600),
                        help='whole intervals (default 10 s); above 300s use 5000/10000 ms without frames')
    record.add_argument('--interval-ms', type=int, choices=(500, 1000, 5000, 10000), help='default 1000 ms')
    record.add_argument('--devices', action='store_true', default=None, help='add disk and interface leaders per sample')
    record.add_argument('--target-fps', type=float, help='frame rate budget for --frames, e.g. 59.94')
    record.add_argument('--budget-tolerance-ms', type=float, help='allowed slack, default 0.001 ms')
    record.add_argument('--variant', default='', help='build or configuration within a scenario (max 64 characters)')
    record.add_argument('--frames', choices=('display', 'present'), help='measure display changes or application presents for --pid')
    record.add_argument('--scenario', help='workload label, same for comparable runs (max 120 characters)')
    for cmd in (record, processes):
        cmd.add_argument('--pid', type=_bounded(1, 2**32 - 1))
    recent = commands.add_parser('list', help='list saved recordings')
    show = commands.add_parser('show', help='read a saved summary or page through its timeline')
    show.add_argument('run_id')
    show.add_argument('--at-ms', type=float, help='jump to the sample covering this elapsed time')
    window = commands.add_parser('window', help='inspect or compare phases of a saved run in elapsed ms')
    window.add_argument('run_id')
    window.add_argument('start_ms', type=float)
    window.add_argument('end_ms', type=float)
    window.add_argument('--baseline', nargs=2, type=float, metavar=('START_MS', 'END_MS'))
    window.add_argument('--metric', action='append', help='restrict to a summary key; can be repeated')
    window.add_argument('--swapchain', help='required if multiple chains were observed')
    frames = commands.add_parser('frames', help='inspect ordered frame intervals from a completed run')
    frames.add_argument('run_id')
    frames.add_argument('--swapchain', help='required if multiple chains were observed')
    frames.add_argument('--min-ms', type=float, default=0, help='only durations at least this long')
    frames.add_argument('--start-ms', type=float, default=0, help='include intervals ending after this time')
    frames.add_argument('--end-ms', type=float, help='include intervals starting before this time')
    frames.add_argument('--limit', type=_bounded(1, 50), default=20)
    frames.add_argument('--context', action='store_true', help='include up to five overlapping resource samples')
    show.add_argument('--limit', type=_bounded(0, 50), default=0, help='1–50 returns timeline rows; 0 selects summary')
    for cmd in (recent, processes):
        cmd.add_argument('--limit', type=_bounded(1, 50), default=10)
    for cmd in (processes, show, frames):
        cmd.add_argument('--offset', type=_bounded(0, 1_000_000), default=0)
    for cmd in (record, show):
        cmd.add_argument('--compact', action='store_true', help='summarize key extrema, peaks, growth and frame tails')
    diff = commands.add_parser('compare', help='check conditions and compute candidate minus baseline')
    diff.add_argument('--metric', action='append', help='restrict sampled counter deltas by summary key; repeatable')
    diff.add_argument('--statistic', choices=get_args(Statistic), default='mean',
                      help='per-run counter statistic (default mean); frame deltas are unchanged')
    for group in ('baseline', 'candidate'):
        diff.add_argument(group, help='one ID or up to 10 comma-separated IDs')
    return parser.parse_args()


def _execute(args: argparse.Namespace) -> dict:
    if args.command == 'install-presentmon':
        from .frames import install_presentmon
        return {'installed': str(install_presentmon())}
    if args.command == 'snapshot':
        from .sampling import snapshot
        return snapshot(args.details)
    if args.command == 'processes':
        from .sampling import processes
        return processes(args.sort_by, args.name, args.pid, args.tree, args.offset, args.limit, args.threads,
                         args.window_ms, pids=args.pids)
    store = History()
    if args.command == 'record':
        from .recording import Recording
        report = Recording(store, args.seconds, args.interval_ms, args.pid, args.frames, args.scenario,
                           variant=args.variant, target_fps=args.target_fps, budget_tolerance_ms=args.budget_tolerance_ms,
                           devices=args.devices,
                           reference=store.get(args.repeat_from) if args.repeat_from is not None else None).run()
        return overview(report) if args.compact else report
    if args.command == 'list':
        return store.recent(args.limit)
    if args.command == 'show':
        if args.compact and (args.offset or args.limit or args.at_ms is not None):
            raise ValueError('--compact applies to summaries, not timeline pages')
        report = store.get(args.run_id, args.offset, args.limit, args.at_ms)
        return overview(report) if args.compact else report
    if args.command == 'window':
        before, until = args.baseline or (None, None)
        return store.window(args.run_id, args.start_ms, args.end_ms, before, until, args.metric, args.swapchain)
    if args.command == 'frames':
        return store.frame_page(args.run_id, args.swapchain, args.min_ms, args.offset, args.limit,
                                args.start_ms, args.end_ms, args.context)
    return store.compare(args.baseline.split(','), args.candidate.split(','), args.metric, args.statistic)


def main() -> None:
    args = _options()
    if sys.platform != 'win32' or sys.maxsize <= 2**32:
        raise SystemExit('perfglass requires 64-bit Windows and 64-bit Python.')
    import pywintypes
    try:
        if args.command == 'serve':
            from .server import create_server
            create_server().run()
            return
        result = _execute(args)
    except (OSError, ValueError, RuntimeError, sqlite3.Error, psutil.Error, pywintypes.error) as exc:
        print(json.dumps({'error': str(exc)}), file=sys.stderr)
        raise SystemExit(1) from exc
    print(json.dumps(result, allow_nan=False))
