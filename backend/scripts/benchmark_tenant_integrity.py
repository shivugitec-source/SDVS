#!/usr/bin/env python3
"""CI-only microbenchmark for PostgreSQL tenant-integrity trigger paths.

This deliberately has no latency pass/fail threshold: shared CI runners are
not a production performance environment. It measures actual writes as the
restricted sdvs_app role and uses sdvs_migrator only for disposable fixture
setup/cleanup. All worker write transactions are rolled back.
"""
from __future__ import annotations

import json
import math
import os
import sys
import time
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from pathlib import Path
from statistics import median
from threading import Barrier
from uuid import uuid4

from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.orm import sessionmaker

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.db import engine as runtime_engine
from app.models import (
    Allocation,
    AuditEvent,
    Candidate,
    Evaluation,
    EvaluationScript,
    Examination,
    IdentityMapping,
    Institution,
    Question,
    QuestionMark,
    Role,
    Status,
    Subject,
    User,
)

EXPECTED_TRIGGERS = (
    "trg_sdvs_immutable_marks",
    "trg_sdvs_tenant_script",
    "trg_sdvs_tenant_allocation",
    "trg_sdvs_tenant_evaluation",
    "trg_sdvs_tenant_identity_mapping",
    "trg_sdvs_tenant_question_mark",
    "trg_sdvs_tenant_audit_event",
    "trg_sdvs_immutable_examination_tenant",
    "trg_sdvs_immutable_subject_tenant",
    "trg_sdvs_immutable_candidate_tenant",
    "trg_sdvs_immutable_question_tenant",
)

MEASURED_OPERATIONS = (
    "candidate_insert",
    "script_insert",
    "allocation_insert",
    "evaluation_insert",
    "identity_mapping_insert",
    "question_mark_insert",
    "question_mark_update",
    "audit_event_insert",
)


def _new_id() -> str:
    return str(uuid4())


def _flush(session, row) -> None:
    session.add(row)
    session.flush()


def _measure(samples: dict[str, list[float]], name: str, operation) -> None:
    started = time.perf_counter_ns()
    operation()
    samples[name].append((time.perf_counter_ns() - started) / 1_000_000)


def _stats(values: list[float]) -> dict[str, float | int]:
    ordered = sorted(values)
    if not ordered:
        return {"samples": 0, "p50_ms": 0.0, "p95_ms": 0.0, "max_ms": 0.0}
    p95_index = min(len(ordered) - 1, max(0, math.ceil(len(ordered) * 0.95) - 1))
    return {
        "samples": len(ordered),
        "p50_ms": round(median(ordered), 3),
        "p95_ms": round(ordered[p95_index], 3),
        "max_ms": round(ordered[-1], 3),
    }


def _seed_fixture(fixture_sessions):
    token = uuid4().hex[:12]
    ids = {
        "institution_id": _new_id(),
        "user_id": _new_id(),
        "examination_id": _new_id(),
        "subject_id": _new_id(),
        "question_id": _new_id(),
        "candidate_id": _new_id(),
        "script_id": _new_id(),
        "allocation_id": _new_id(),
        "evaluation_id": _new_id(),
        "mapping_id": _new_id(),
        "mark_id": _new_id(),
    }
    session = fixture_sessions()
    try:
        _flush(session, Institution(
            id=ids["institution_id"],
            name=f"SDVS trigger benchmark {token}",
            code=f"BM-{token}",
        ))
        _flush(session, User(
            id=ids["user_id"],
            institution_id=ids["institution_id"],
            username=f"bench-{token}",
            password_hash="benchmark-only-not-a-login-credential",
            role=Role.EVALUATOR,
            active=True,
        ))
        _flush(session, Examination(
            id=ids["examination_id"],
            institution_id=ids["institution_id"],
            name="Synthetic trigger benchmark",
            academic_year="2026-27",
            status="DRAFT",
        ))
        _flush(session, Subject(
            id=ids["subject_id"],
            examination_id=ids["examination_id"],
            code="BENCH",
            name="Synthetic benchmark subject",
            max_marks=Decimal("100.00"),
        ))
        _flush(session, Question(
            id=ids["question_id"],
            subject_id=ids["subject_id"],
            question_number="1",
            max_marks=Decimal("10.00"),
            rubric="Synthetic benchmark rubric",
        ))
        _flush(session, Candidate(
            id=ids["candidate_id"],
            institution_id=ids["institution_id"],
            register_number=f"BENCH-{token}",
            full_name="Synthetic Benchmark Candidate",
        ))
        _flush(session, EvaluationScript(
            id=ids["script_id"],
            institution_id=ids["institution_id"],
            subject_id=ids["subject_id"],
            anonymous_code=f"SDVS-B-{token}",
            object_key=f"benchmark/{token}.pdf",
            pdf_sha256="0" * 64,
            page_count=1,
            status="UPLOADED",
        ))
        _flush(session, Allocation(
            id=ids["allocation_id"],
            script_id=ids["script_id"],
            evaluator_id=ids["user_id"],
            active=True,
        ))
        _flush(session, Evaluation(
            id=ids["evaluation_id"],
            script_id=ids["script_id"],
            evaluator_id=ids["user_id"],
            status=Status.DRAFT,
            version=1,
        ))
        _flush(session, IdentityMapping(
            id=ids["mapping_id"],
            candidate_id=ids["candidate_id"],
            script_id=ids["script_id"],
        ))
        _flush(session, QuestionMark(
            id=ids["mark_id"],
            evaluation_id=ids["evaluation_id"],
            question_id=ids["question_id"],
            marks=Decimal("1.00"),
        ))
        session.commit()
        return ids
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


def _cleanup_fixture(fixture_engine, ids: dict[str, str]) -> None:
    statements = (
        ("DELETE FROM question_marks WHERE id = :id", "mark_id"),
        ("DELETE FROM evaluations WHERE id = :id", "evaluation_id"),
        ("DELETE FROM allocations WHERE id = :id", "allocation_id"),
        ("DELETE FROM identity_mappings WHERE id = :id", "mapping_id"),
        ("DELETE FROM evaluation_scripts WHERE id = :id", "script_id"),
        ("DELETE FROM candidates WHERE id = :id", "candidate_id"),
        ("DELETE FROM questions WHERE id = :id", "question_id"),
        ("DELETE FROM subjects WHERE id = :id", "subject_id"),
        ("DELETE FROM examinations WHERE id = :id", "examination_id"),
        ("DELETE FROM users WHERE id = :id", "user_id"),
        ("DELETE FROM institutions WHERE id = :id", "institution_id"),
    )
    with fixture_engine.begin() as connection:
        for statement, key in statements:
            connection.execute(text(statement), {"id": ids[key]})


def _worker(runtime_sessions, base: dict[str, str], worker_no: int, rows: int):
    session = runtime_sessions()
    samples: dict[str, list[float]] = defaultdict(list)
    try:
        for row_no in range(rows):
            token = uuid4().hex[:12]
            candidate_id = _new_id()
            script_id = _new_id()
            allocation_id = _new_id()
            evaluation_id = _new_id()
            mapping_id = _new_id()
            mark_id = _new_id()

            candidate = Candidate(
                id=candidate_id,
                institution_id=base["institution_id"],
                register_number=f"BENCH-{worker_no}-{row_no}-{token}",
                full_name="Synthetic Benchmark Candidate",
            )
            _measure(samples, "candidate_insert", lambda: _flush(session, candidate))

            script = EvaluationScript(
                id=script_id,
                institution_id=base["institution_id"],
                subject_id=base["subject_id"],
                anonymous_code=f"SDVS-B-{token}",
                object_key=f"benchmark/{worker_no}/{token}.pdf",
                pdf_sha256="0" * 64,
                page_count=1,
                status="UPLOADED",
            )
            _measure(samples, "script_insert", lambda: _flush(session, script))

            allocation = Allocation(
                id=allocation_id,
                script_id=script_id,
                evaluator_id=base["user_id"],
                active=True,
            )
            _measure(samples, "allocation_insert", lambda: _flush(session, allocation))

            evaluation = Evaluation(
                id=evaluation_id,
                script_id=script_id,
                evaluator_id=base["user_id"],
                status=Status.DRAFT,
                version=1,
            )
            _measure(samples, "evaluation_insert", lambda: _flush(session, evaluation))

            mapping = IdentityMapping(
                id=mapping_id,
                candidate_id=candidate_id,
                script_id=script_id,
            )
            _measure(samples, "identity_mapping_insert", lambda: _flush(session, mapping))

            mark = QuestionMark(
                id=mark_id,
                evaluation_id=evaluation_id,
                question_id=base["question_id"],
                marks=Decimal("1.00"),
            )
            _measure(samples, "question_mark_insert", lambda: _flush(session, mark))

            audit = AuditEvent(
                id=_new_id(),
                institution_id=base["institution_id"],
                actor_id=base["user_id"],
                action="BENCHMARK",
                entity_type="EvaluationScript",
                entity_id=script_id,
                detail="{}",
            )
            _measure(samples, "audit_event_insert", lambda: _flush(session, audit))

            def update_mark() -> None:
                result = session.execute(
                    text("UPDATE question_marks SET marks = :marks WHERE id = :mark_id"),
                    {"marks": Decimal("1.25"), "mark_id": mark_id},
                )
                if result.rowcount != 1:
                    raise RuntimeError("Benchmark question-mark update affected an unexpected row count.")

            _measure(samples, "question_mark_update", update_mark)

        # The worker writes are deliberately rolled back; no benchmark records
        # remain in the shared CI database.
        session.rollback()
        return samples
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


def _contention_update(runtime_sessions, barrier: Barrier, mark_id: str, marks: Decimal) -> float:
    session = runtime_sessions()
    started = time.perf_counter_ns()
    try:
        barrier.wait(timeout=15)
        result = session.execute(
            text("UPDATE question_marks SET marks = :marks WHERE id = :mark_id"),
            {"marks": marks, "mark_id": mark_id},
        )
        if result.rowcount != 1:
            raise RuntimeError("Concurrent benchmark update affected an unexpected row count.")
        session.commit()
        return (time.perf_counter_ns() - started) / 1_000_000
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


def main() -> int:
    runtime_raw = os.environ.get("DATABASE_URL", "")
    fixture_raw = os.environ.get("FIXTURE_DATABASE_URL", "")
    if not runtime_raw or not fixture_raw:
        raise RuntimeError("DATABASE_URL and FIXTURE_DATABASE_URL are required.")

    runtime_url = make_url(runtime_raw)
    fixture_url = make_url(fixture_raw)
    if runtime_url.get_backend_name() != "postgresql" or fixture_url.get_backend_name() != "postgresql":
        raise RuntimeError("Tenant trigger benchmarking requires PostgreSQL.")
    if runtime_url.username != "sdvs_app":
        raise RuntimeError("Benchmark writes must use the restricted sdvs_app role.")
    if fixture_url.username != "sdvs_migrator":
        raise RuntimeError("Fixture setup/cleanup must use the sdvs_migrator role.")
    if (runtime_url.host, runtime_url.port, runtime_url.database) != (
        fixture_url.host, fixture_url.port, fixture_url.database
    ):
        raise RuntimeError("Runtime and fixture connections must target the same disposable database.")

    workers = int(os.environ.get("SDVS_BENCHMARK_WORKERS", "4"))
    rows_per_worker = int(os.environ.get("SDVS_BENCHMARK_ROWS_PER_WORKER", "20"))
    contention_rounds = int(os.environ.get("SDVS_BENCHMARK_CONTENTION_ROUNDS", "10"))
    if not 2 <= workers <= 8 or not 5 <= rows_per_worker <= 100 or not 5 <= contention_rounds <= 50:
        raise RuntimeError("Benchmark settings are outside safe CI bounds.")

    runtime_sessions = sessionmaker(bind=runtime_engine, autoflush=False, expire_on_commit=False)
    fixture_engine = create_engine(fixture_raw, pool_pre_ping=True)
    fixture_sessions = sessionmaker(bind=fixture_engine, autoflush=False, expire_on_commit=False)
    base = None

    try:
        with runtime_engine.connect() as connection:
            runtime_role, server_version = connection.execute(
                text("SELECT current_user, current_setting('server_version')")
            ).one()
            trigger_rows = connection.execute(
                text(
                    "SELECT tgname::text, tgenabled FROM pg_trigger "
                    "WHERE NOT tgisinternal AND tgname = ANY(:names)"
                ),
                {"names": list(EXPECTED_TRIGGERS)},
            ).all()
        if runtime_role != "sdvs_app":
            raise RuntimeError(f"Expected sdvs_app runtime connection, found {runtime_role!r}.")
        enabled = {name for name, state in trigger_rows if state == "O"}
        missing = sorted(set(EXPECTED_TRIGGERS) - enabled)
        if missing:
            raise RuntimeError(f"Required tenant/immutability triggers are missing or disabled: {missing}")

        base = _seed_fixture(fixture_sessions)
        started = time.perf_counter()
        with ThreadPoolExecutor(max_workers=workers) as executor:
            worker_results = list(
                executor.map(
                    lambda worker_no: _worker(runtime_sessions, base, worker_no, rows_per_worker),
                    range(workers),
                )
            )
        parallel_elapsed = time.perf_counter() - started

        combined: dict[str, list[float]] = defaultdict(list)
        for worker_result in worker_results:
            for operation, values in worker_result.items():
                combined[operation].extend(values)

        contention_samples = []
        with ThreadPoolExecutor(max_workers=2) as executor:
            for round_no in range(contention_rounds):
                barrier = Barrier(2)
                futures = (
                    executor.submit(_contention_update, runtime_sessions, barrier, base["mark_id"], Decimal("1.25")),
                    executor.submit(_contention_update, runtime_sessions, barrier, base["mark_id"], Decimal("1.50")),
                )
                contention_samples.extend(future.result(timeout=20) for future in futures)

        with fixture_engine.connect() as connection:
            final_mark = connection.execute(
                text("SELECT marks FROM question_marks WHERE id = :mark_id"),
                {"mark_id": base["mark_id"]},
            ).scalar_one()
        if Decimal(final_mark) not in {Decimal("1.25"), Decimal("1.50")}:
            raise RuntimeError(f"Unexpected final concurrent mark value: {final_mark!r}")

        total_rows = workers * rows_per_worker
        report = {
            "classification": "CI-only microbenchmark; not a production capacity or SLO result.",
            "database": {
                "server_version": server_version,
                "runtime_role": runtime_role,
                "fixture_role": "sdvs_migrator",
                "enabled_integrity_triggers": len(enabled),
            },
            "parallel_insert_workload": {
                "workers": workers,
                "rows_per_worker": rows_per_worker,
                "rows": total_rows,
                "elapsed_ms": round(parallel_elapsed * 1000, 3),
                "rows_per_second": round(total_rows / parallel_elapsed, 2) if parallel_elapsed else 0.0,
                "operation_latency": {
                    name: _stats(combined[name]) for name in MEASURED_OPERATIONS
                },
            },
            "same_evaluation_concurrent_updates": {
                "rounds": contention_rounds,
                "updates": len(contention_samples),
                "latency": _stats(contention_samples),
                "final_mark_valid": True,
            },
            "committed_fixture_graph_rows": 11,
            "worker_transactions_rolled_back": True,
            "cleanup": "All 11 committed fixture rows are removed in finally; worker transactions are rolled back.",
        }
        print(json.dumps(report, indent=2))
        return 0
    finally:
        if base is not None:
            _cleanup_fixture(fixture_engine, base)
        fixture_engine.dispose()


if __name__ == "__main__":
    raise SystemExit(main())
