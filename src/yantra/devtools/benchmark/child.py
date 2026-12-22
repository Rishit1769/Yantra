"""Subprocess entry points used by the benchmark harness.

Imports are intentionally lazy per command so a ``client`` invocation measures
only the real client path and ``dag``/``active`` children do not pay for modules
they never use.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import time
from collections.abc import Sequence
from pathlib import Path


def _write_ready(path: Path, payload: dict[str, object]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    temporary.write_text(json.dumps(payload, sort_keys=True), encoding="utf-8")
    temporary.replace(path)


async def _service_process(
    *,
    db_path: Path,
    state_dir: Path,
    ready_file: Path,
) -> int:
    from yantra.config.registry import ConfigRegistry
    from yantra.devtools.benchmark.fixture import benchmark_principal, create_fixture_engine
    from yantra.runtime.service.discovery import ensure_state_dir
    from yantra.runtime.service.lock import InstanceLock
    from yantra.runtime.service.server import RuntimeService
    from yantra.sdk.runtime import RuntimeConfig, YantraRuntime
    from yantra.storage.sqlite import SQLiteStorage

    started = time.perf_counter()
    config_started = time.perf_counter()
    ConfigRegistry(environment={})
    config_ms = (time.perf_counter() - config_started) * 1000.0

    principal = benchmark_principal()
    await asyncio.to_thread(lambda: ensure_state_dir(state_dir))
    sqlite_started = time.perf_counter()
    storage = await SQLiteStorage.open(db_path, principal=principal)
    sqlite_open_ms = (time.perf_counter() - sqlite_started) * 1000.0

    engine, _provider = create_fixture_engine(principal)
    runtime = YantraRuntime(
        RuntimeConfig(
            storage=storage,
            principal=principal,
            engine=engine,
            owns_storage=True,
        )
    )
    lock = InstanceLock(state_dir / "runtime.lock")
    service: RuntimeService | None = None
    try:
        await runtime.__aenter__()
        lock.acquire()
        service = RuntimeService(runtime, principal, lock, state_dir=state_dir)
        service_started = time.perf_counter()
        await service.start()
        service_start_ms = (time.perf_counter() - service_started) * 1000.0
        total_ms = (time.perf_counter() - started) * 1000.0
        _write_ready(
            ready_file,
            {
                "pid": os.getpid(),
                "ready": True,
                "config_ms": config_ms,
                "sqlite_open_ms": sqlite_open_ms,
                "service_start_ms": service_start_ms,
                "internal_total_ms": total_ms,
            },
        )
        await asyncio.Event().wait()
        return 0
    finally:
        if service is not None:
            await service.aclose()
        await runtime.aclose()
        if lock.held:
            lock.release()


async def _client_process(state_dir: Path) -> int:
    from yantra.runtime.service.client import RuntimeServiceClient

    client = await RuntimeServiceClient.connect(state_dir, client_kind="cli", timeout=10.0)
    try:
        health = await client.health()
    finally:
        await client.aclose()
    status = health.get("status")
    if status != "ok":
        print(json.dumps({"status": status, "ok": False}, sort_keys=True))
        return 1
    print(json.dumps({"status": status, "ok": True}, sort_keys=True))
    return 0


def _cold(args: argparse.Namespace) -> int:
    return asyncio.run(
        _service_process(
            db_path=Path(args.db),
            state_dir=Path(args.state_dir),
            ready_file=Path(args.ready_file),
        )
    )


def _serve(args: argparse.Namespace) -> int:
    return asyncio.run(
        _service_process(
            db_path=Path(args.db),
            state_dir=Path(args.state_dir),
            ready_file=Path(args.ready_file),
        )
    )


def _client(args: argparse.Namespace) -> int:
    return asyncio.run(_client_process(Path(args.state_dir)))


def _active(args: argparse.Namespace) -> int:
    from yantra.devtools.benchmark.fixture import run_active_workload

    _write_ready(Path(args.ready_file), {"pid": os.getpid(), "ready": True})
    result = asyncio.run(run_active_workload(float(args.seconds)))
    print(json.dumps(result, sort_keys=True))
    return 0 if result.get("ok") is True else 1


def _dag(args: argparse.Namespace) -> int:
    from yantra.devtools.benchmark.dag import run_dag

    result = asyncio.run(
        run_dag(
            max_parallel=int(args.max_parallel),
            fanout=int(args.fanout),
            task_seconds=float(args.task_seconds),
        )
    )
    print(json.dumps(result, sort_keys=True))
    return 0 if result.get("status") == "succeeded" else 1


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="YANTRA benchmark child process")
    commands = parser.add_subparsers(dest="command", required=True)

    for name in ("cold", "serve"):
        command = commands.add_parser(name)
        command.add_argument("--db", required=True)
        command.add_argument("--state-dir", required=True)
        command.add_argument("--ready-file", required=True)

    client = commands.add_parser("client")
    client.add_argument("--state-dir", required=True)

    active = commands.add_parser("active")
    active.add_argument("--seconds", type=float, required=True)
    active.add_argument("--ready-file", required=True)

    dag = commands.add_parser("dag")
    dag.add_argument("--max-parallel", type=int, required=True)
    dag.add_argument("--fanout", type=int, required=True)
    dag.add_argument("--task-seconds", type=float, required=True)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    if args.command == "cold":
        return _cold(args)
    if args.command == "serve":
        return _serve(args)
    if args.command == "client":
        return _client(args)
    if args.command == "active":
        return _active(args)
    if args.command == "dag":
        return _dag(args)
    return 2


if __name__ == "__main__":
    sys.exit(main())
