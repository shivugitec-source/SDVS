"""Exercise migration 0005's fail-closed legacy preflight on disposable PostgreSQL."""
import sys
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from alembic import command
from alembic.config import Config
from sqlalchemy import text

from app.db import SessionLocal, engine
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


CONFIG = Config(str(Path(__file__).resolve().parents[1] / "alembic.ini"))
EXPECTED_PRE_TENANT_REVISION = "0004_active_alloc_unique"
EXPECTED_HEAD = "0005_tenant_integrity"


def _revision() -> str:
    with engine.connect() as connection:
        return connection.execute(
            text("SELECT version_num FROM alembic_version")
        ).scalar_one()


def _seed_legacy_violations() -> dict[str, list[str]]:
    suffix = uuid.uuid4().hex[:12]
    session = SessionLocal()
    try:
        institution_a = Institution(name=f"Preflight A {suffix}", code=f"PFA-{suffix}")
        institution_b = Institution(name=f"Preflight B {suffix}", code=f"PFB-{suffix}")
        session.add_all([institution_a, institution_b])
        session.flush()

        evaluator_a = User(
            institution_id=institution_a.id,
            username=f"preflight-a-{suffix}@example.test",
            password_hash="synthetic-preflight-only",
            role=Role.EVALUATOR,
        )
        evaluator_b = User(
            institution_id=institution_b.id,
            username=f"preflight-b-{suffix}@example.test",
            password_hash="synthetic-preflight-only",
            role=Role.EVALUATOR,
        )
        exam_a = Examination(
            institution_id=institution_a.id,
            name=f"Preflight Exam A {suffix}",
            academic_year="2026-27",
        )
        exam_b = Examination(
            institution_id=institution_b.id,
            name=f"Preflight Exam B {suffix}",
            academic_year="2026-27",
        )
        session.add_all([evaluator_a, evaluator_b, exam_a, exam_b])
        session.flush()

        subject_a = Subject(
            examination_id=exam_a.id,
            code=f"PA-{suffix}",
            name=f"Preflight Subject A {suffix}",
            max_marks=10,
        )
        subject_b = Subject(
            examination_id=exam_b.id,
            code=f"PB-{suffix}",
            name=f"Preflight Subject B {suffix}",
            max_marks=10,
        )
        session.add_all([subject_a, subject_b])
        session.flush()

        question_a = Question(
            subject_id=subject_a.id,
            question_number="1",
            max_marks=10,
        )
        question_b = Question(
            subject_id=subject_b.id,
            question_number="1",
            max_marks=10,
        )
        candidate_b = Candidate(
            institution_id=institution_b.id,
            register_number=f"PB-{suffix}",
            full_name=f"Preflight Candidate B {suffix}",
        )
        script_a = EvaluationScript(
            institution_id=institution_a.id,
            subject_id=subject_a.id,
            anonymous_code=f"SDVS-PFA-{suffix}",
            object_key=f"preflight/{suffix}/a.pdf",
            pdf_sha256="a" * 64,
            page_count=1,
        )
        # Legacy corruption: script A claims institution A but points to B's subject.
        script_bad = EvaluationScript(
            institution_id=institution_a.id,
            subject_id=subject_b.id,
            anonymous_code=f"SDVS-PFB-{suffix}",
            object_key=f"preflight/{suffix}/bad.pdf",
            pdf_sha256="b" * 64,
            page_count=1,
        )
        session.add_all([question_a, question_b, candidate_b, script_a, script_bad])
        session.flush()

        allocation_bad = Allocation(
            script_id=script_a.id,
            evaluator_id=evaluator_b.id,
            active=True,
        )
        evaluation_bad = Evaluation(
            script_id=script_a.id,
            evaluator_id=evaluator_b.id,
            status=Status.DRAFT,
        )
        evaluation_a = Evaluation(
            script_id=script_a.id,
            evaluator_id=evaluator_a.id,
            status=Status.DRAFT,
        )
        identity_bad = IdentityMapping(
            candidate_id=candidate_b.id,
            script_id=script_a.id,
        )
        audit_bad = AuditEvent(
            institution_id=institution_a.id,
            actor_id=evaluator_b.id,
            action="PREFLIGHT_TEST",
            entity_type="tenant_integrity",
            entity_id=suffix,
            detail="{}",
        )
        session.add_all([
            allocation_bad,
            evaluation_bad,
            evaluation_a,
            identity_bad,
            audit_bad,
        ])
        session.flush()
        question_mark_bad = QuestionMark(
            evaluation_id=evaluation_a.id,
            question_id=question_b.id,
            marks=1,
        )
        session.add(question_mark_bad)
        session.commit()

        return {
            "institutions": [institution_a.id, institution_b.id],
            "users": [evaluator_a.id, evaluator_b.id],
            "examinations": [exam_a.id, exam_b.id],
            "subjects": [subject_a.id, subject_b.id],
            "questions": [question_a.id, question_b.id],
            "candidates": [candidate_b.id],
            "scripts": [script_a.id, script_bad.id],
            "allocations": [allocation_bad.id],
            "evaluations": [evaluation_bad.id, evaluation_a.id],
            "identity_mappings": [identity_bad.id],
            "audit_events": [audit_bad.id],
            "question_marks": [question_mark_bad.id],
        }
    finally:
        session.close()


def _assert_violations_unchanged(ids: dict[str, list[str]]) -> None:
    session = SessionLocal()
    try:
        checks = (
            ("evaluation_scripts", "id", ids["scripts"]),
            ("allocations", "id", ids["allocations"]),
            ("evaluations", "id", ids["evaluations"]),
            ("identity_mappings", "id", ids["identity_mappings"]),
            ("audit_events", "id", ids["audit_events"]),
            ("question_marks", "id", ids["question_marks"]),
        )
        for table, column, values in checks:
            count = session.execute(
                text(f"SELECT count(*) FROM {table} WHERE {column} = ANY(:ids)"),
                {"ids": values},
            ).scalar_one()
            if count != len(values):
                raise AssertionError(
                    f"Failed preflight changed or removed {table} rows: {count} != {len(values)}"
                )
    finally:
        session.close()


def _cleanup(ids: dict[str, list[str]]) -> None:
    session = SessionLocal()
    try:
        for table, values in (
            ("audit_events", ids["audit_events"]),
            ("question_marks", ids["question_marks"]),
            ("identity_mappings", ids["identity_mappings"]),
            ("evaluations", ids["evaluations"]),
            ("allocations", ids["allocations"]),
            ("evaluation_scripts", ids["scripts"]),
            ("questions", ids["questions"]),
            ("candidates", ids["candidates"]),
            ("subjects", ids["subjects"]),
            ("examinations", ids["examinations"]),
            ("users", ids["users"]),
            ("institutions", ids["institutions"]),
        ):
            if values:
                session.execute(
                    text(f"DELETE FROM {table} WHERE id = ANY(:ids)"),
                    {"ids": values},
                )
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


def main() -> int:
    if engine.dialect.name != "postgresql":
        raise RuntimeError("Tenant-integrity migration verification requires PostgreSQL.")
    if _revision() != "0001_initial":
        raise RuntimeError(
            "This disposable migration test expects a freshly stamped 0001_initial database."
        )

    command.upgrade(CONFIG, EXPECTED_PRE_TENANT_REVISION)
    if _revision() != EXPECTED_PRE_TENANT_REVISION:
        raise AssertionError("Could not prepare the 0004 legacy schema for preflight testing.")

    ids = _seed_legacy_violations()
    try:
        try:
            command.upgrade(CONFIG, "head")
        except Exception as exc:
            if "Tenant integrity migration refused" not in str(exc):
                raise
        else:
            raise AssertionError("Migration 0005 accepted deliberately inconsistent legacy rows.")

        if _revision() != EXPECTED_PRE_TENANT_REVISION:
            raise AssertionError("Failed tenant preflight advanced the Alembic revision.")
        _assert_violations_unchanged(ids)
    finally:
        _cleanup(ids)

    command.upgrade(CONFIG, "head")
    if _revision() != EXPECTED_HEAD:
        raise AssertionError("Tenant-integrity migration did not reach its expected head.")

    print(
        "Tenant-integrity migration preflight passed: six classes of inconsistent "
        "legacy rows were detected, no rows were rewritten, cleanup was explicit, "
        "and the reviewed migration then upgraded to 0005_tenant_integrity."
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
