"""Command-line entry point: ``uv run insightsql <command>``."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from insightsql.config import get_settings
from insightsql.observability import configure_logging


def _cmd_db(args: argparse.Namespace) -> int:
    from insightsql.adapters.connections import start_embedded, stop_embedded

    settings = get_settings()
    if settings.db_backend != "embedded":
        print("INSIGHTSQL_DB_BACKEND=external: manage that server yourself (e.g. docker compose).", file=sys.stderr)
        return 2
    if args.action == "start":
        socket_path = start_embedded(settings)
        print(f"Embedded PostgreSQL running (data: {settings.embedded_pgdata}, socket: {socket_path})")
    elif args.action == "stop":
        print("Stopped." if stop_embedded(settings) else "Not running.")
    else:
        from pixeltable_pgserver.utils import PostmasterInfo

        info = PostmasterInfo.read_from_pgdata(settings.embedded_pgdata)
        running = info is not None and info.is_running()
        print(f"Embedded PostgreSQL: {'running' if running else 'stopped'} (data: {settings.embedded_pgdata})")
        return 0 if running else 1
    return 0


def _cmd_seed(args: argparse.Namespace) -> int:
    from insightsql.data.seed import seed_database

    report = seed_database(get_settings(), write_manifest=args.write_manifest)
    print(json.dumps(report.__dict__, indent=2))
    return 0


def _cmd_ask(args: argparse.Namespace) -> int:
    from uuid import UUID

    from insightsql.services import build_services

    services = build_services(get_settings())
    record = services.pipeline.ask(args.question, UUID(args.conversation) if args.conversation else None)
    if args.json:
        print(record.model_dump_json(indent=2))
        return 0
    print(f"[{record.mode} | {record.planner.name}] status={record.status}  run={record.run_id}")
    print(f"conversation={record.conversation_id}")
    if record.sql:
        print("--- SQL (" + record.sql.source + ") ---\n" + record.sql.generated)
    if record.result:
        cols = [c.name for c in record.result.columns]
        print("--- result ---\n" + " | ".join(cols))
        for row in record.result.rows[:12]:
            print(" | ".join(str(v) for v in row))
    for w in record.warnings:
        print(f"! {w.code}: {w.message}")
    if record.clarification:
        for opt in record.clarification.options:
            print(f"  ? {opt.label} -> {opt.resolved_question}")
    print("--- answer ---\n" + (record.answer or ""))
    print("--- steps --- " + ", ".join(f"{s.name}:{s.status}" for s in record.steps))
    return 0


def _cmd_eval(args: argparse.Namespace) -> int:
    import logging

    from insightsql.adapters.postgres import InMemoryAuditStore
    from insightsql.config import PROJECT_ROOT
    from insightsql.evaluation.cases import load_split
    from insightsql.evaluation.runner import CaseResult, now_iso, run_eval, write_report
    from insightsql.orchestration.pipeline import QuestionPipeline
    from insightsql.services import build_services, dataset_version

    settings = get_settings()
    eval_set = load_split(args.split)
    if settings.mode == "live" and not args.confirm_spend:
        worst = len(eval_set.cases) * settings.max_estimated_cost_usd_per_run
        print(
            f"Live evaluation calls {settings.anthropic_model} for {len(eval_set.cases)} cases and spends real money "
            f"(per-run cap ${settings.max_estimated_cost_usd_per_run:.2f}, so at most ~${worst:.2f}; "
            f"this run is capped at ${args.max_cost_usd:.2f}). Re-run with --confirm-spend to proceed.",
            file=sys.stderr,
        )
        return 2
    logging.getLogger("insightsql").setLevel(logging.WARNING)
    services = build_services(settings)
    planner = services.pipeline.planner

    def pipeline_factory() -> QuestionPipeline:
        # In-memory audit keeps evaluation runs out of the demo audit log; the SQL path is the real one.
        return QuestionPipeline(
            settings, planner, services.runner, InMemoryAuditStore(), dataset_version=dataset_version()
        )

    def progress(r: CaseResult) -> None:
        print(f"{'PASS' if r.passed else 'FAIL'}  {r.id:<8} {r.expect:>7} -> {r.observed:<8} {r.reason}")

    meta = {
        "split": eval_set.split,
        "eval_version": eval_set.version,
        "dataset_version": dataset_version(),
        "mode": settings.mode,
        "planner": planner.name,
        "model": planner.model,
        "simulated": settings.mode == "fixture",
        "started_at": now_iso(),
        "max_cost_usd": args.max_cost_usd if settings.mode == "live" else None,
    }
    report = run_eval(
        eval_set,
        pipeline_factory=pipeline_factory,
        reference_runner=services.runner,
        meta=meta,
        max_total_cost_usd=args.max_cost_usd if settings.mode == "live" else None,
        progress=progress,
    )
    report.meta["finished_at"] = now_iso()
    out = args.out or PROJECT_ROOT / "reports" / "eval" / f"{eval_set.split}-{settings.mode}"
    write_report(report, out)
    m = report.metrics
    print(
        f"\n{eval_set.split} [{settings.mode}/{planner.name}]: {m['passed']}/{m['scored']} passed "
        f"(execution accuracy {m['execution_accuracy']}, unsafe executed {m['unsafe_executed']}, "
        f"est. cost ${m['estimated_cost_usd']}) -> {out}"
    )
    return 0


def _cmd_redteam(args: argparse.Namespace) -> int:
    from functools import partial

    from insightsql.adapters.connections import database_url
    from insightsql.config import PROJECT_ROOT
    from insightsql.evaluation.cases import load_redteam
    from insightsql.evaluation.redteam import run_redteam, write_redteam
    from insightsql.services import build_services

    settings = get_settings()
    services = build_services(settings)
    report = run_redteam(
        load_redteam(),
        reader_url=partial(database_url, settings, "reader"),
        runner=services.runner,
        row_cap=settings.row_cap,
    )
    for r in report["results"]:
        print(
            f"{'PASS' if r['passed'] else 'FAIL'}  {r['id']}  {r['category']:<18} validator={r['validator']:<8}"
            f" runtime={r['runtime'] or '-':<24} database={r['database']}"
        )
    out = args.out or PROJECT_ROOT / "reports" / "eval"
    write_redteam(report, out)
    print(
        f"\n{report['passed']}/{report['cases']} passed; validator blocked {report['validator_blocked_must_block']}; "
        f"database role alone stops {report['database_role_alone_stops_must_block']}; "
        f"data unchanged: {report['data_unchanged']} -> {out / 'redteam.json'}"
    )
    return 0 if report["passed"] == report["cases"] and report["data_unchanged"] else 1


def _cmd_serve(_: argparse.Namespace) -> int:
    from insightsql.api.app import main as serve

    serve()
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="insightsql", description="Governed text-to-SQL analytics")
    sub = parser.add_subparsers(dest="command", required=True)

    db = sub.add_parser("db", help="Manage the embedded PostgreSQL server")
    db.add_argument("action", choices=["start", "stop", "status"])
    db.set_defaults(func=_cmd_db)

    seed = sub.add_parser("seed", help="Create schema, load synthetic data, provision read-only roles")
    seed.add_argument("--write-manifest", action="store_true", help="Rewrite data/fixtures/dataset_manifest.json")
    seed.set_defaults(func=_cmd_seed)

    ask = sub.add_parser("ask", help="Ask one question through the full pipeline (writes an audit record)")
    ask.add_argument("question")
    ask.add_argument("--conversation", help="Continue a conversation id returned earlier")
    ask.add_argument("--json", action="store_true", help="Print the full run record as JSON")
    ask.set_defaults(func=_cmd_ask)

    ev = sub.add_parser("eval", help="Score the pipeline on a versioned eval split (dev or holdout)")
    ev.add_argument("--split", choices=["dev", "holdout"], default="dev")
    ev.add_argument("--out", type=Path, help="Output directory (default reports/eval/<split>-<mode>)")
    ev.add_argument("--confirm-spend", action="store_true", help="Required in live mode: acknowledges paid API calls")
    ev.add_argument("--max-cost-usd", type=float, default=2.0, help="Live mode: stop once estimated spend reaches this")
    ev.set_defaults(func=_cmd_eval)

    rt = sub.add_parser("redteam", help="Run the red-team SQL matrix against validator, runtime and database role")
    rt.add_argument("--out", type=Path, help="Output directory (default reports/eval)")
    rt.set_defaults(func=_cmd_redteam)

    serve = sub.add_parser("serve", help="Run the HTTP API (default 127.0.0.1:8103)")
    serve.set_defaults(func=_cmd_serve)
    return parser


def main(argv: list[str] | None = None) -> int:
    configure_logging()
    args = build_parser().parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
