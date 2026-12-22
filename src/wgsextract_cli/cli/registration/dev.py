from __future__ import annotations

import argparse
from functools import wraps

from wgsextract_cli.api._cli_args import add_arguments
from wgsextract_cli.api._specs.dev import DevBenchmarkParams, DevFakeDataParams
from wgsextract_cli.cli._lazy import command_handler
from wgsextract_cli.commands._messages.dev import CLI_HELP


def register(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
    base_parser: argparse.ArgumentParser,
) -> None:
    dev_parser = subparsers.add_parser("dev", help=CLI_HELP["cmd_dev"])
    dev_subs = dev_parser.add_subparsers(dest="dev_cmd", required=True)

    fake_data = dev_subs.add_parser(
        "fake-data",
        parents=[base_parser],
        help=CLI_HELP["cmd_dev-fake-data"],
    )
    add_arguments(fake_data, DevFakeDataParams)
    fake_data.set_defaults(
        func=command_handler("wgsextract_cli.commands.dev", "cmd_fake_data")
    )

    benchmark = dev_subs.add_parser(
        "benchmark",
        parents=[base_parser],
        help=CLI_HELP["cmd_dev-benchmark"],
        formatter_class=argparse.RawTextHelpFormatter,
    )
    add_arguments(benchmark, DevBenchmarkParams)
    benchmark_handler = command_handler(
        "wgsextract_cli.commands.dev.benchmark.runner",
        "run_benchmark",
        DevBenchmarkParams,
        debug="debug",
        quiet="quiet",
        keep_awake="keep_awake",
    )

    @wraps(benchmark_handler)
    def run_benchmark(args: argparse.Namespace) -> None:
        # Benchmarks use out/benchmark, not config output_directory.
        if "outdir" not in getattr(args, "_explicit_dests", set()):
            args.outdir = None
        benchmark_handler(args)

    benchmark.set_defaults(func=run_benchmark)
