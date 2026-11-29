#!/usr/bin/env python3
"""CI-only PostgreSQL backup/restore rehearsal for the SDVS schema.

The source database is disposable CI PostgreSQL. A synthetic relational graph
is committed, dumped with pg_dump's custom format, restored into a fresh
database in the same disposable cluster, and verified using both the
sdvs_migrator and sdvs_app roles. No production data or external storage is
used. The target database and source fixtures are removed in finally.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from uuid import uuid4

from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.orm import sessionmaker

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.models import (
    Allocation,
    AuditEvent,
    Candidate,
    Evaluation,
    EvaluationScript,
    Examination,
    IdentityMapping,
    Institution,
    OTPChallenge,
    Question,
    QuestionMark,
    Role,
    Status,
    Subject,
    User,
    UserProfile,
)

EXPECTED_REVISION = "0005_tenant_integrity"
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


def _docker_exec(
    container_id: str,
    postgres_password: str,
    *arguments: str,
    input_bytes: bytes | None = None,
) -> bytes:
    command = ["docker", "exec"]
    if input_bytes is not None:
        command.append("-i")
    command.extend(
        ["-e", f"PGPASSWORD={postgres_password}", container_id, *arguments]
    )
    result = subprocess.run(
        command,
        input=input_bytes,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=False,
    )
    if result.returncode:
        detail = result.stderr.decode("utf-8", errors="replace").strip()
        raise RuntimeError(f"{arguments[0]} failed in the disposable PostgreSQL service: {detail}")
    return result.stdout


def _seed_fixture(fixture_engine):
    token = uuid4().hex[:12]
    ids = {
        "institution_id": str(uuid4()),
        "user_id": str(uuid4()),
        "profile_id": str(uuid4()),
        "otp_id": str(uuid4()),
        "examination_id": str(uuid4()),
        "subject_id": str(uuid4()),
        "question_id": str(uuid4()),
        "candidate_id": str(uuid4()),
        "script_id": str(uuid4()),
        "allocation_id": str(uuid4()),
        "evaluation_id": str(uuid4()),
        "mapping_id": str(uuid4()),
        "mark_id": str(uuid4()),
        "audit_id": str(uuid4()),
    }
    sessions = sessionmaker(bind=fixture_engine, autoflush=False, expire_on_commit=False)
    session = sessions()
    try:
        institution = Institution(
            id=ids["institution_id"],
            name=f"SDVS backup restore {token}",
            code=f"BR-{token}",
        )
        session.add(institution)
        session.flush()

        user = User(
            id=ids["user_id"],
            institution_id=ids["institution_id"],
            username=f"backup-{token}@example.invalid",
            password_hash="synthetic-backup-fixture-not-a-credential",
            role=Role.EVALUATOR,
            active=True,
        )
        session.add(user)
        session.flush()

        session.add(UserProfile(
            id=ids["profile_id"],
            user_id=ids["user_id"],
            full_name="Synthetic Backup Evaluator",
            email=f"backup-{token}@example.invalid",
            phone=f"+91{uuid4().int % 10**10:010d}",
            email_verified=False,
            phone_verified=False,
        ))
        session.add(OTPChallenge(
            id=ids["otp_id"],
            user_id=ids["user_id"],
            batch_id=str(uuid4()),
            channel="email",
            code_hash="a" * 64,
            expires_at=datetime.now(timezone.utc) + timedelta(minutes=5),
            attempts=0,
            consumed=False,
        ))

        examination = Examination(
            id=ids["examination_id"],
            institution_id=ids["institution_id"],
            name="Synthetic backup examination",
            academic_year="2026-27",
            status="DRAFT",
        )
        session.add(examination)
        session.flush()

        subject = Subject(
            id=ids["subject_id"],
            examination_id=ids["examination_id"],
            code="BACKUP",
            name="Synthetic backup subject",
            max_marks=Decimal("100.00"),
        )
        session.add(subject)
        session.flush()

        session.add(Question(
            id=ids["question_id"],
            subject_id=ids["subject_id"],
            question_number="1",
            max_marks=Decimal("10.00"),
            rubric="Synthetic backup rubric",
        ))
        session.add(Candidate(
            id=ids["candidate_id"],
            institution_id=ids["institution_id"],
            register_number=f"BACKUP-{token}",
            full_name="Synthetic Backup Candidate",
        ))
        session.add(EvaluationScript(
            id=ids["script_id"],
            institution_id=ids["institution_id"],
            subject_id=ids["subject_id"],
            anonymous_code=f"SDVS-BR-{token}",
            object_key=f"backup-restore/{token}.pdf",
            pdf_sha256="0" * 64,
            page_count=1,
            status="UPLOADED",
        ))
        session.flush()

        session.add(Allocation(
            id=ids["allocation_id"],
            script_id=ids["script_id"],
            evaluator_id=ids["user_id"],
            active=True,
        ))
        session.add(Evaluation(
            id=ids["evaluation_id"],
            script_id=ids["script_id"],
            evaluator_id=ids["user_id"],
            status=Status.DRAFT,
            version=1,
        ))
        session.add(IdentityMapping(
            id=ids["mapping_id"],
            candidate_id=ids["candidate_id"],
            script_id=ids["script_id"],
        ))
        session.add(AuditEvent(
            id=ids["audit_id"],
            institution_id=ids["institution_id"],
            actor_id=ids["user_id"],
            action="BACKUP_RESTORE_TEST",
            entity_type="backup_restore",
            entity_id=ids["script_id"],
            detail=json.dumps({"fixture": True}),
        ))
        session.flush()
        session.add(QuestionMark(
            id=ids["mark_id"],
            evaluation_id=ids["evaluation_id"],
            question_id=ids["question_id"],
            marks=Decimal("1.25"),
            remark="Synthetic backup mark",
            private_note="Synthetic private note",
        ))
        session.commit()
        return ids
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


def _cleanup_fixture(fixture_engine, ids: dict[str, str]) -> None:
    deletes = (
        ("DELETE FROM audit_events WHERE id = :id", "audit_id"),
        ("DELETE FROM question_marks WHERE id = :id", "mark_id"),
        ("DELETE FROM evaluations WHERE id = :id", "evaluation_id"),
        ("DELETE FROM allocations WHERE id = :id", "allocation_id"),
        ("DELETE FROM identity_mappings WHERE id = :id", "mapping_id"),
        ("DELETE FROM evaluation_scripts WHERE id = :id", "script_id"),
        ("DELETE FROM candidates WHERE id = :id", "candidate_id"),
        ("DELETE FROM questions WHERE id = :id", "question_id"),
        ("DELETE FROM subjects WHERE id = :id", "subject_id"),
        ("DELETE FROM examinations WHERE id = :id", "examination_id"),
        ("DELETE FROM otp_challenges WHERE id = :id", "otp_id"),
        ("DELETE FROM user_profiles WHERE id = :id", "profile_id"),
        ("DELETE FROM users WHERE id = :id", "user_id"),
        ("DELETE FROM institutions WHERE id = :id", "institution_id"),
    )
    with fixture_engine.begin() as connection:
        for statement, key in deletes:
            connection.execute(text(statement), {"id": ids[key]})


def _verify_restored_database(database_url: str, ids: dict[str, str]) -> dict[str, object]:
    engine = create_engine(database_url, pool_pre_ping=True)
    try:
        with engine.connect() as connection:
            revision = connection.execute(
                text("SELECT version_num FROM alembic_version")
            ).scalar_one()
            if revision != EXPECTED_REVISION:
                raise AssertionError(
                    f"Restored Alembic revision {revision!r}; expected {EXPECTED_REVISION!r}."
                )

            table_keys = (
                ("institutions", "institution_id"),
                ("users", "user_id"),
                ("user_profiles", "profile_id"),
                ("otp_challenges", "otp_id"),
                ("examinations", "examination_id"),
                ("subjects", "subject_id"),
                ("questions", "question_id"),
                ("candidates", "candidate_id"),
                ("evaluation_scripts", "script_id"),
                ("allocations", "allocation_id"),
                ("evaluations", "evaluation_id"),
                ("identity_mappings", "mapping_id"),
                ("question_marks", "mark_id"),
                ("audit_events", "audit_id"),
            )
            restored_rows = {}
            for table, key in table_keys:
                count = connection.execute(
                    text(f"SELECT count(*) FROM {table} WHERE id = :id"),
                    {"id": ids[key]},
                ).scalar_one()
                if count != 1:
                    raise AssertionError(
                        f"Backup restore did not preserve {table} fixture {ids[key]} (count={count})."
                    )
                restored_rows[table] = count

            trigger_rows = connection.execute(
                text(
                    "SELECT tgname::text, tgenabled FROM pg_trigger "
                    "WHERE NOT tgisinternal AND tgname = ANY(:names)"
                ),
                {"names": list(EXPECTED_TRIGGERS)},
            ).all()
            enabled = {name for name, state in trigger_rows if state == "O"}
            missing = sorted(set(EXPECTED_TRIGGERS) - enabled)
            if missing:
                raise AssertionError(f"Restored tenant/immutability triggers are missing or disabled: {missing}")

            indexdef = connection.execute(
                text(
                    "SELECT indexdef FROM pg_indexes "
                    "WHERE schemaname = 'public' "
                    "AND indexname = 'uq_allocations_active_script_evaluator'"
                )
            ).scalar_one_or_none()
            normalized_index = re.sub(r"[\s()]", "", (indexdef or "").lower())
            if "whereactiveistrue" not in normalized_index:
                raise AssertionError("Restored active-allocation partial unique index predicate is incorrect.")

            owners = dict(connection.execute(
                text(
                    "SELECT tablename, tableowner FROM pg_tables "
                    "WHERE schemaname = 'public' "
                    "AND tablename = ANY(:names)"
                ),
                {"names": ["question_marks", "otp_challenges", "audit_events"]},
            ).all())
            if owners != {
                "question_marks": "sdvs_migrator",
                "otp_challenges": "sdvs_migrator",
                "audit_events": "sdvs_migrator",
            }:
                raise AssertionError(f"Restored table ownership is incorrect: {owners!r}")

            mark = connection.execute(
                text(
                    "SELECT marks, remark, private_note FROM question_marks WHERE id = :id"
                ),
                {"id": ids["mark_id"]},
            ).one()
            if Decimal(mark[0]) != Decimal("1.25") or mark[1:] != (
                "Synthetic backup mark",
                "Synthetic private note",
            ):
                raise AssertionError(f"Restored valuation mark content changed: {mark!r}")

            challenge = connection.execute(
                text(
                    "SELECT channel, code_hash, attempts, consumed "
                    "FROM otp_challenges WHERE id = :id"
                ),
                {"id": ids["otp_id"]},
            ).one()
            if challenge != ("email", "a" * 64, 0, False):
                raise AssertionError(f"Restored OTP challenge state changed: {challenge!r}")

            profile = connection.execute(
                text(
                    "SELECT full_name, email, phone FROM user_profiles WHERE id = :id"
                ),
                {"id": ids["profile_id"]},
            ).one()
            if profile[0] != "Synthetic Backup Evaluator" or not profile[1].endswith("@example.invalid") or not profile[2].startswith("+91"):
                raise AssertionError(f"Restored evaluator profile content changed: {profile!r}")

        return {
            "revision": revision,
            "fixture_rows": restored_rows,
            "enabled_integrity_triggers": len(enabled),
            "table_owners": owners,
            "active_allocation_index": "preserved",
        }
    finally:
        engine.dispose()


def _run_verifier(script_name: str, database_url: str, backend_dir: Path) -> str:
    environment = os.environ.copy()
    environment["DATABASE_URL"] = database_url
    environment.pop("FIXTURE_DATABASE_URL", None)
    result = subprocess.run(
        [sys.executable, f"scripts/{script_name}"],
        cwd=backend_dir,
        env=environment,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        check=False,
    )
    if result.returncode:
        raise RuntimeError(f"{script_name} failed against the restored database:\n{result.stdout[-12000:]}")
    return result.stdout.strip()


def main() -> int:
    runtime_raw = os.environ.get("DATABASE_URL", "")
    fixture_raw = os.environ.get("FIXTURE_DATABASE_URL", "")
    container_id = os.environ.get("POSTGRES_CONTAINER_ID", "").strip()
    postgres_password = os.environ.get("POSTGRES_PASSWORD", "")
    if not all((runtime_raw, fixture_raw, container_id, postgres_password)):
        raise RuntimeError(
            "DATABASE_URL, FIXTURE_DATABASE_URL, POSTGRES_CONTAINER_ID, and POSTGRES_PASSWORD are required."
        )

    runtime_url = make_url(runtime_raw)
    fixture_url = make_url(fixture_raw)
    if runtime_url.get_backend_name() != "postgresql" or fixture_url.get_backend_name() != "postgresql":
        raise RuntimeError("Backup/restore verification requires PostgreSQL.")
    if runtime_url.username != "sdvs_app" or fixture_url.username != "sdvs_migrator":
        raise RuntimeError("Backup/restore must verify distinct sdvs_app and sdvs_migrator roles.")
    if (runtime_url.host, runtime_url.port, runtime_url.database) != (
        fixture_url.host, fixture_url.port, fixture_url.database
    ):
        raise RuntimeError("Runtime and fixture URLs must target the same disposable PostgreSQL database.")

    source_database = fixture_url.database
    restore_database = f"sdvs_restore_{uuid4().hex[:10]}"
    if source_database == restore_database:
        raise RuntimeError("Restore target must be a separate database.")

    backend_dir = Path(__file__).resolve().parents[1]
    fixture_engine = create_engine(fixture_raw, pool_pre_ping=True)
    ids = None
    target_created = False
    try:
        ids = _seed_fixture(fixture_engine)

        dump = _docker_exec(
            container_id,
            postgres_password,
            "pg_dump",
            "--no-password",
            "--format=custom",
            "-U",
            "postgres",
            "--dbname",
            source_database,
        )
        if len(dump) < 1024:
            raise RuntimeError(f"PostgreSQL custom-format dump is unexpectedly small ({len(dump)} bytes).")

        _docker_exec(
            container_id,
            postgres_password,
            "createdb",
            "--no-password",
            "-U",
            "postgres",
            restore_database,
        )
        target_created = True
        _docker_exec(
            container_id,
            postgres_password,
            "pg_restore",
            "--no-password",
            "--exit-on-error",
            "--single-transaction",
            "-U",
            "postgres",
            "--dbname",
            restore_database,
            input_bytes=dump,
        )

        restored_fixture_url = fixture_url.set(database=restore_database).render_as_string(hide_password=False)
        restored_runtime_url = runtime_url.set(database=restore_database).render_as_string(hide_password=False)
        restored = _verify_restored_database(restored_fixture_url, ids)

        migration_output = _run_verifier("verify_migrations.py", restored_fixture_url, backend_dir)
        runtime_output = _run_verifier("verify_runtime_privileges.py", restored_runtime_url, backend_dir)

        report = {
            "classification": "CI-only disposable PostgreSQL backup/restore rehearsal; not a production recovery certification.",
            "source_database": source_database,
            "restored_database": restore_database,
            "dump_format": "PostgreSQL custom archive",
            "dump_bytes": len(dump),
            "dump_sha256": hashlib.sha256(dump).hexdigest(),
            "restored": restored,
            "migrator_verification": "passed",
            "runtime_role_verification": "passed",
            "migration_verifier_tail": migration_output[-1200:],
            "runtime_verifier_tail": runtime_output[-1200:],
            "synthetic_fixture_rows": len(ids),
            "production_data_used": False,
        }
        print(json.dumps(report, indent=2))
        return 0
    finally:
        try:
            if target_created:
                _docker_exec(
                    container_id,
                    postgres_password,
                    "dropdb",
                    "--if-exists",
                    "--force",
                    "--no-password",
                    "-U",
                    "postgres",
                    restore_database,
                )
        finally:
            try:
                if ids is not None:
                    _cleanup_fixture(fixture_engine, ids)
            finally:
                fixture_engine.dispose()


if __name__ == "__main__":
    raise SystemExit(main())
