#!/usr/bin/env python3
"""CI-only independent PostgreSQL and private-object recovery rehearsal.

The source is disposable CI PostgreSQL. A synthetic relational graph is
dumped with pg_dump's custom format and restored into a second PostgreSQL
container with a distinct system identifier. A synthetic private PDF is
transferred between two isolated rclone S3 service containers and verified
against the restored database SHA-256. No production data or cloud storage is
used. The restore container, temporary buckets, and source fixtures are
removed in finally.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys
import time

import boto3
from botocore.config import Config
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

PDF_FIXTURE = b"%PDF-1.4\n% SDVS independent backup/restore fixture\n%%EOF\n"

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
        "object_key": f"backup-restore/{token}.pdf",
        "pdf_sha256": hashlib.sha256(PDF_FIXTURE).hexdigest(),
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
            object_key=ids["object_key"],
            pdf_sha256=ids["pdf_sha256"],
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

            stored_object = connection.execute(
                text(
                    "SELECT object_key, pdf_sha256 FROM evaluation_scripts WHERE id = :id"
                ),
                {"id": ids["script_id"]},
            ).one()
            if stored_object != (ids["object_key"], ids["pdf_sha256"]):
                raise AssertionError(
                    f"Restored answer-script object reference changed: {stored_object!r}"
                )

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



def _start_independent_postgres(postgres_password: str) -> tuple[str, int]:
    """Start a second disposable PostgreSQL cluster and expose an ephemeral host port."""
    name = f"sdvs-restore-{uuid4().hex[:10]}"
    result = subprocess.run(
        [
            "docker", "run", "--detach", "--name", name,
            "--publish", "127.0.0.1::5432",
            "--env", "POSTGRES_USER=postgres",
            "--env", f"POSTGRES_PASSWORD={postgres_password}",
            "--env", "POSTGRES_DB=postgres",
            "postgres:16",
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        check=False,
    )
    if result.returncode:
        raise RuntimeError(
            "Could not start the independent PostgreSQL restore cluster: "
            + result.stderr.strip()
        )
    container_id = result.stdout.strip()
    try:
        port_result = subprocess.run(
            ["docker", "port", container_id, "5432/tcp"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            check=False,
        )
        if port_result.returncode:
            raise RuntimeError(
                "Could not resolve the independent PostgreSQL host port: "
                + port_result.stderr.strip()
            )
        match = re.search(r":(\d+)\s*$", port_result.stdout.strip())
        if not match:
            raise RuntimeError(
                f"Unexpected independent PostgreSQL port mapping: {port_result.stdout!r}"
            )
        port = int(match.group(1))

        for _ in range(60):
            try:
                # Probe TCP, not the temporary socket-only server used during
                # postgres image initialization; that server shuts down before
                # the final listener starts accepting connections.
                _docker_exec(
                    container_id, postgres_password,
                    "pg_isready", "-h", "127.0.0.1", "-p", "5432",
                    "-U", "postgres", "-d", "postgres",
                )
                break
            except RuntimeError:
                time.sleep(1)
        else:
            logs = subprocess.run(
                ["docker", "logs", container_id],
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                check=False,
            )
            raise RuntimeError(
                "Independent PostgreSQL restore cluster did not become ready:\n"
                + logs.stdout[-8000:]
            )
        return container_id, port
    except Exception:
        subprocess.run(
            ["docker", "rm", "--force", container_id],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=False,
        )
        raise


def _provision_restore_cluster(
    container_id: str,
    postgres_password: str,
    database_name: str,
    migrator_password: str,
    app_password: str,
) -> None:
    roles_sql = b"""
SELECT format(
    'CREATE ROLE sdvs_migrator WITH LOGIN PASSWORD %L NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT NOREPLICATION NOBYPASSRLS',
    :'migrator_password'
) \\gexec
SELECT format(
    'CREATE ROLE sdvs_app WITH LOGIN PASSWORD %L NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT NOREPLICATION NOBYPASSRLS',
    :'app_password'
) \\gexec
"""
    _docker_exec(
        container_id,
        postgres_password,
        "psql", "--no-password", "-v", "ON_ERROR_STOP=1",
        "-v", f"migrator_password={migrator_password}",
        "-v", f"app_password={app_password}",
        "-U", "postgres", "-d", "postgres",
        input_bytes=roles_sql,
    )
    _docker_exec(
        container_id, postgres_password,
        "createdb", "--no-password", "-U", "postgres", database_name,
    )


def _cluster_system_identifier(
    container_id: str, postgres_password: str, database_name: str
) -> str:
    result = _docker_exec(
        container_id,
        postgres_password,
        "psql", "--no-password", "-U", "postgres", "-d", database_name,
        "-tA", "-c", "SELECT system_identifier FROM pg_control_system()",
    )
    identifier = result.decode("utf-8", errors="replace").strip()
    if not identifier.isdigit():
        raise RuntimeError(f"Could not verify PostgreSQL cluster identity: {identifier!r}")
    return identifier


def _s3_client(endpoint_url: str, access_key: str, secret_key: str, region: str):
    return boto3.client(
        "s3",
        endpoint_url=endpoint_url,
        aws_access_key_id=access_key,
        aws_secret_access_key=secret_key,
        region_name=region,
        config=Config(
            signature_version="s3v4",
            s3={"addressing_style": "path"},
            request_checksum_calculation="when_required",
            response_checksum_validation="when_required",
            retries={"max_attempts": 3, "mode": "standard"},
        ),
    )


def _verify_s3_object_restore(ids: dict[str, str]) -> dict[str, object]:
    source_endpoint = os.environ.get("R2_ENDPOINT_URL", "").strip()
    restore_endpoint = os.environ.get("R2_RESTORE_ENDPOINT_URL", "").strip()
    access_key = os.environ.get("R2_ACCESS_KEY_ID", "")
    secret_key = os.environ.get("R2_SECRET_ACCESS_KEY", "")
    region = os.environ.get("R2_REGION", "us-east-1")
    if not all((source_endpoint, restore_endpoint, access_key, secret_key)):
        raise RuntimeError(
            "R2_ENDPOINT_URL, R2_RESTORE_ENDPOINT_URL, R2_ACCESS_KEY_ID, "
            "and R2_SECRET_ACCESS_KEY are required for independent object recovery."
        )
    if source_endpoint == restore_endpoint:
        raise RuntimeError("Source and restore object-storage endpoints must be independent.")

    source = _s3_client(source_endpoint, access_key, secret_key, region)
    restore = _s3_client(restore_endpoint, access_key, secret_key, region)
    token = uuid4().hex[:12]
    source_bucket = f"sdvs-backup-{token}"
    restore_bucket = f"sdvs-restore-{token}"
    source_created = False
    restore_created = False
    expected_digest = ids["pdf_sha256"]
    object_key = ids["object_key"]
    try:
        source.create_bucket(Bucket=source_bucket)
        source_created = True
        restore.create_bucket(Bucket=restore_bucket)
        restore_created = True

        source.put_object(
            Bucket=source_bucket,
            Key=object_key,
            Body=PDF_FIXTURE,
            ContentType="application/pdf",
            Metadata={"sha256": expected_digest},
        )
        source_response = source.get_object(Bucket=source_bucket, Key=object_key)
        try:
            backup_bytes = source_response["Body"].read()
        finally:
            source_response["Body"].close()
        backup_digest = hashlib.sha256(backup_bytes).hexdigest()
        if backup_digest != expected_digest:
            raise AssertionError(
                f"Source private PDF digest differs from database metadata: {backup_digest}."
            )

        restore.put_object(
            Bucket=restore_bucket,
            Key=object_key,
            Body=backup_bytes,
            ContentType="application/pdf",
            Metadata={"sha256": backup_digest},
        )
        restored_response = restore.get_object(Bucket=restore_bucket, Key=object_key)
        try:
            restored_bytes = restored_response["Body"].read()
            restored_content_type = restored_response.get("ContentType")
            restored_metadata = restored_response.get("Metadata", {})
        finally:
            restored_response["Body"].close()

        restored_digest = hashlib.sha256(restored_bytes).hexdigest()
        if restored_digest != expected_digest:
            raise AssertionError(
                f"Restored private PDF digest differs from database metadata: {restored_digest}."
            )
        if restored_content_type != "application/pdf":
            raise AssertionError(
                f"Restored private PDF content type changed: {restored_content_type!r}."
            )
        if restored_metadata.get("sha256") != expected_digest:
            raise AssertionError("Restored private PDF SHA-256 metadata changed.")

        return {
            "independent_s3_service": True,
            "source_endpoint": source_endpoint,
            "restore_endpoint": restore_endpoint,
            "source_bucket": source_bucket,
            "restore_bucket": restore_bucket,
            "object_key": object_key,
            "object_bytes": len(restored_bytes),
            "database_pdf_sha256": expected_digest,
            "restored_pdf_sha256": restored_digest,
            "content_type": restored_content_type,
        }
    finally:
        for client, bucket, created in (
            (source, source_bucket, source_created),
            (restore, restore_bucket, restore_created),
        ):
            if not created:
                continue
            try:
                client.delete_object(Bucket=bucket, Key=object_key)
            except Exception:
                pass
            try:
                client.delete_bucket(Bucket=bucket)
            except Exception:
                pass


def main() -> int:
    runtime_raw = os.environ.get("DATABASE_URL", "")
    fixture_raw = os.environ.get("FIXTURE_DATABASE_URL", "")
    source_container_id = os.environ.get("POSTGRES_CONTAINER_ID", "").strip()
    postgres_password = os.environ.get("POSTGRES_PASSWORD", "")
    if not all((runtime_raw, fixture_raw, source_container_id, postgres_password)):
        raise RuntimeError(
            "DATABASE_URL, FIXTURE_DATABASE_URL, POSTGRES_CONTAINER_ID, and POSTGRES_PASSWORD are required."
        )

    runtime_url = make_url(runtime_raw)
    fixture_url = make_url(fixture_raw)
    if runtime_url.get_backend_name() != "postgresql" or fixture_url.get_backend_name() != "postgresql":
        raise RuntimeError("Backup/restore verification requires PostgreSQL.")
    if runtime_url.username != "sdvs_app" or fixture_url.username != "sdvs_migrator":
        raise RuntimeError("Backup/restore must verify distinct sdvs_app and sdvs_migrator roles.")
    if not runtime_url.password or not fixture_url.password:
        raise RuntimeError("Both disposable PostgreSQL role URLs must include their CI-only passwords.")
    if (runtime_url.host, runtime_url.port, runtime_url.database) != (
        fixture_url.host, fixture_url.port, fixture_url.database
    ):
        raise RuntimeError("Runtime and fixture URLs must target the same disposable source PostgreSQL database.")

    source_database = fixture_url.database
    restore_database = f"sdvs_restore_{uuid4().hex[:10]}"
    backend_dir = Path(__file__).resolve().parents[1]
    fixture_engine = create_engine(fixture_raw, pool_pre_ping=True)
    restore_container_id = None
    ids = None
    try:
        ids = _seed_fixture(fixture_engine)

        source_cluster_id = _cluster_system_identifier(
            source_container_id, postgres_password, source_database
        )
        dump = _docker_exec(
            source_container_id,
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

        restore_container_id, restore_port = _start_independent_postgres(postgres_password)
        _provision_restore_cluster(
            restore_container_id,
            postgres_password,
            restore_database,
            fixture_url.password,
            runtime_url.password,
        )
        _docker_exec(
            restore_container_id,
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
        _docker_exec(
            restore_container_id,
            postgres_password,
            "psql",
            "--no-password",
            "-v",
            "ON_ERROR_STOP=1",
            "-U",
            "postgres",
            "-d",
            "postgres",
            "-c",
            f"REVOKE ALL ON DATABASE {restore_database} FROM PUBLIC; "
            f"GRANT CONNECT ON DATABASE {restore_database} TO sdvs_migrator, sdvs_app;",
        )

        restored_fixture_url = fixture_url.set(
            host="127.0.0.1", port=restore_port, database=restore_database
        ).render_as_string(hide_password=False)
        restored_runtime_url = runtime_url.set(
            host="127.0.0.1", port=restore_port, database=restore_database
        ).render_as_string(hide_password=False)

        restored_cluster_id = _cluster_system_identifier(
            restore_container_id, postgres_password, "postgres"
        )
        if restored_cluster_id == source_cluster_id:
            raise AssertionError("Restore target unexpectedly has the source PostgreSQL system identifier.")

        restored = _verify_restored_database(restored_fixture_url, ids)
        migration_output = _run_verifier("verify_migrations.py", restored_fixture_url, backend_dir)
        runtime_output = _run_verifier("verify_runtime_privileges.py", restored_runtime_url, backend_dir)
        object_restore = _verify_s3_object_restore(ids)

        report = {
            "classification": (
                "CI-only recovery rehearsal across independent disposable PostgreSQL and "
                "rclone S3 service containers; not a production recovery certification."
            ),
            "source_database": source_database,
            "restored_database": restore_database,
            "source_postgres_system_identifier": source_cluster_id,
            "restored_postgres_system_identifier": restored_cluster_id,
            "independent_postgresql_cluster": True,
            "dump_format": "PostgreSQL custom archive",
            "dump_bytes": len(dump),
            "dump_sha256": hashlib.sha256(dump).hexdigest(),
            "restored": restored,
            "migrator_verification": "passed",
            "runtime_role_verification": "passed",
            "migration_verifier_tail": migration_output[-1200:],
            "runtime_verifier_tail": runtime_output[-1200:],
            "object_storage_restore": object_restore,
            "synthetic_fixture_rows": len(restored["fixture_rows"]),
            "production_data_used": False,
        }
        print(json.dumps(report, indent=2))
        return 0
    finally:
        try:
            if restore_container_id is not None:
                subprocess.run(
                    ["docker", "rm", "--force", restore_container_id],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    check=False,
                )
        finally:
            try:
                if ids is not None:
                    _cleanup_fixture(fixture_engine, ids)
            finally:
                fixture_engine.dispose()


if __name__ == "__main__":
    raise SystemExit(main())
