"""Verify PostgreSQL migration head, valuation immutability, and allocation uniqueness."""
import sys
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError, IntegrityError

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
from app.schema import _verify_postgres_active_allocation_index, _verify_postgres_triggers


def _expect_immutable_rejection(session, statement: str, params: dict[str, str]) -> None:
    try:
        with session.begin_nested():
            session.execute(text(statement), params)
    except DBAPIError as exc:
        if "Submitted valuation is immutable" not in str(exc.orig):
            raise
    else:
        raise AssertionError(f"Immutability trigger did not reject: {statement}")


def _expect_tenant_insert_rejection(session, obj, label: str) -> None:
    try:
        with session.begin_nested():
            session.add(obj)
            session.flush()
    except IntegrityError as exc:
        if getattr(exc.orig, "sqlstate", None) != "23514":
            raise
    else:
        raise AssertionError(f"Tenant-integrity trigger did not reject {label}.")


def _expect_tenant_statement_rejection(
    session, statement: str, params: dict[str, str], label: str
) -> None:
    try:
        with session.begin_nested():
            session.execute(text(statement), params)
    except DBAPIError as exc:
        if getattr(exc.orig, "sqlstate", None) != "23514":
            raise
    else:
        raise AssertionError(f"Tenant-integrity trigger did not reject {label}.")


def _verify_disabled_trigger_fails_closed() -> None:
    """Prove the startup guard rejects a present-but-disabled trigger."""
    with engine.begin() as connection:
        connection.execute(
            text("ALTER TABLE question_marks DISABLE TRIGGER trg_sdvs_immutable_marks")
        )
        try:
            try:
                _verify_postgres_triggers(connection)
            except RuntimeError as exc:
                if "trg_sdvs_immutable_marks is disabled" not in str(exc):
                    raise
            else:
                raise AssertionError("Startup trigger guard accepted a disabled immutability trigger.")
        finally:
            connection.execute(
                text("ALTER TABLE question_marks ENABLE TRIGGER trg_sdvs_immutable_marks")
            )



def _verify_disabled_tenant_trigger_fails_closed() -> None:
    """Prove startup rejects a disabled tenant-integrity trigger."""
    with engine.begin() as connection:
        connection.execute(
            text("ALTER TABLE evaluation_scripts DISABLE TRIGGER trg_sdvs_tenant_script")
        )
        try:
            try:
                _verify_postgres_triggers(connection)
            except RuntimeError as exc:
                if "trg_sdvs_tenant_script is disabled" not in str(exc):
                    raise
            else:
                raise AssertionError("Startup trigger guard accepted a disabled tenant trigger.")
        finally:
            connection.execute(
                text("ALTER TABLE evaluation_scripts ENABLE TRIGGER trg_sdvs_tenant_script")
            )


def _verify_missing_active_allocation_index_fails_closed() -> None:
    """Prove startup rejects a database where the required unique index is absent."""
    with engine.begin() as connection:
        connection.execute(text("DROP INDEX uq_allocations_active_script_evaluator"))
        try:
            try:
                _verify_postgres_active_allocation_index(connection)
            except RuntimeError as exc:
                if "uq_allocations_active_script_evaluator is missing" not in str(exc):
                    raise
            else:
                raise AssertionError("Startup index guard accepted a missing active-allocation index.")
        finally:
            connection.execute(
                text(
                    "CREATE UNIQUE INDEX uq_allocations_active_script_evaluator "
                    "ON allocations (script_id, evaluator_id) WHERE active IS TRUE"
                )
            )


def _expect_unique_allocation_rejection(session, allocation: Allocation) -> None:
    try:
        with session.begin_nested():
            session.add(allocation)
            session.flush()
    except IntegrityError:
        return
    raise AssertionError("The active-allocation unique index accepted a duplicate active row.")


def main() -> int:
    if engine.dialect.name != "postgresql":
        raise RuntimeError("Migration trigger verification requires PostgreSQL.")
    with engine.connect() as connection:
        revision = connection.execute(text("SELECT version_num FROM alembic_version")).scalar_one()
        _verify_postgres_triggers(connection)
        _verify_postgres_active_allocation_index(connection)
    _verify_missing_active_allocation_index_fails_closed()
    alembic_config = Config(str(Path(__file__).resolve().parents[1] / "alembic.ini"))
    expected_revision = ScriptDirectory.from_config(alembic_config).get_current_head()
    if revision != expected_revision:
        raise AssertionError(
            f"Unexpected migration revision: {revision!r}; expected {expected_revision!r}"
        )

    _verify_disabled_trigger_fails_closed()
    _verify_disabled_tenant_trigger_fails_closed()

    session = SessionLocal()
    try:
        session.begin()
        suffix = uuid.uuid4().hex
        institution = Institution(name="Migration verification A", code=f"MIGA-{suffix[:18]}")
        institution_b = Institution(name="Migration verification B", code=f"MIGB-{suffix[:18]}")
        session.add_all([institution, institution_b])
        session.flush()
        evaluator = User(
            institution_id=institution.id,
            username=f"migration-a-{suffix}@example.test",
            password_hash="not-a-real-password",
            role=Role.EVALUATOR,
        )
        evaluator_b = User(
            institution_id=institution_b.id,
            username=f"migration-b-{suffix}@example.test",
            password_hash="not-a-real-password",
            role=Role.EVALUATOR,
        )
        examination = Examination(
            institution_id=institution.id,
            name="Migration verification A",
            academic_year="2026-27",
        )
        examination_b = Examination(
            institution_id=institution_b.id,
            name="Migration verification B",
            academic_year="2026-27",
        )
        session.add_all([evaluator, evaluator_b, examination, examination_b])
        session.flush()
        subject = Subject(
            examination_id=examination.id,
            code=f"MIGA-{suffix[:8]}",
            name="Migration verification A",
            max_marks=10,
        )
        subject_b = Subject(
            examination_id=examination_b.id,
            code=f"MIGB-{suffix[:8]}",
            name="Migration verification B",
            max_marks=10,
        )
        session.add_all([subject, subject_b])
        session.flush()
        question = Question(subject_id=subject.id, question_number="1", max_marks=10)
        question_extra = Question(subject_id=subject.id, question_number="2", max_marks=10)
        question_b = Question(subject_id=subject_b.id, question_number="1", max_marks=10)
        candidate = Candidate(
            institution_id=institution.id,
            register_number=f"MIGA-{suffix[:10]}",
            full_name="Migration verification candidate A",
        )
        candidate_b = Candidate(
            institution_id=institution_b.id,
            register_number=f"MIGB-{suffix[:10]}",
            full_name="Migration verification candidate B",
        )
        script = EvaluationScript(
            institution_id=institution.id,
            subject_id=subject.id,
            anonymous_code=f"SDVS-MIGA-{suffix[:12]}",
            object_key="migration-verification-a.pdf",
            pdf_sha256="0" * 64,
            page_count=1,
        )
        script_b = EvaluationScript(
            institution_id=institution_b.id,
            subject_id=subject_b.id,
            anonymous_code=f"SDVS-MIGB-{suffix[:12]}",
            object_key="migration-verification-b.pdf",
            pdf_sha256="1" * 64,
            page_count=1,
        )
        session.add_all([question, question_extra, question_b, candidate, candidate_b, script, script_b])
        session.flush()
        allocation = Allocation(
            script_id=script.id,
            evaluator_id=evaluator.id,
            active=True,
        )
        session.add(allocation)
        session.flush()
        evaluation = Evaluation(
            script_id=script.id,
            evaluator_id=evaluator.id,
            status=Status.DRAFT,
            total_marks=5,
        )
        session.add(evaluation)
        session.flush()
        mark = QuestionMark(evaluation_id=evaluation.id, question_id=question.id, marks=5)
        identity_mapping = IdentityMapping(candidate_id=candidate.id, script_id=script.id)
        audit_event = AuditEvent(
            institution_id=institution.id,
            actor_id=evaluator.id,
            action="MIGRATION_VERIFICATION",
            entity_type="tenant_integrity",
            entity_id=script.id,
            detail="{}",
        )
        session.add_all([mark, identity_mapping, audit_event])
        session.flush()
        # Insert the mark while the valuation is a draft, then submit it. The
        # database must reject any later INSERT, UPDATE, or DELETE of its marks.
        evaluation.status = Status.SUBMITTED
        session.flush()

        _expect_unique_allocation_rejection(
            session,
            Allocation(script_id=script.id, evaluator_id=evaluator.id, active=True),
        )
        inactive_allocations = [
            Allocation(script_id=script.id, evaluator_id=evaluator.id, active=False),
            Allocation(script_id=script.id, evaluator_id=evaluator.id, active=False),
        ]
        session.add_all(inactive_allocations)
        session.flush()
        try:
            with session.begin_nested():
                session.execute(
                    text("UPDATE allocations SET active = TRUE WHERE id = :id"),
                    {"id": inactive_allocations[0].id},
                )
        except IntegrityError:
            pass
        else:
            raise AssertionError("The active-allocation unique index allowed reactivation of a duplicate.")
        session.execute(
            text("UPDATE allocations SET active = FALSE WHERE id = :id"),
            {"id": allocation.id},
        )
        session.execute(
            text("UPDATE allocations SET active = TRUE WHERE id = :id"),
            {"id": inactive_allocations[0].id},
        )
        active_count = session.execute(
            text(
                "SELECT count(*) FROM allocations "
                "WHERE script_id = :script_id AND evaluator_id = :evaluator_id AND active IS TRUE"
            ),
            {"script_id": script.id, "evaluator_id": evaluator.id},
        ).scalar_one()
        if active_count != 1:
            raise AssertionError("Active-allocation index did not preserve exactly one active row.")

        _expect_immutable_rejection(session, "UPDATE question_marks SET marks = 6 WHERE id = :id", {"id": mark.id})
        _expect_immutable_rejection(session, "DELETE FROM question_marks WHERE id = :id", {"id": mark.id})
        _expect_immutable_rejection(
            session,
            "INSERT INTO question_marks (id, evaluation_id, question_id, marks, remark, private_note) "
            "VALUES (:id, :evaluation_id, :question_id, 1, NULL, NULL)",
            {
                "id": str(uuid.uuid4()),
                "evaluation_id": evaluation.id,
                "question_id": question_extra.id,
            },
        )
        _expect_immutable_rejection(session, "UPDATE evaluations SET total_marks = 6 WHERE id = :id", {"id": evaluation.id})
        _expect_immutable_rejection(session, "DELETE FROM evaluations WHERE id = :id", {"id": evaluation.id})

        draft_evaluation = Evaluation(
            script_id=script.id,
            evaluator_id=evaluator.id,
            status=Status.DRAFT,
            total_marks=5,
        )
        session.add(draft_evaluation)
        session.flush()
        _expect_tenant_insert_rejection(
            session,
            QuestionMark(evaluation_id=draft_evaluation.id, question_id=question_b.id, marks=1),
            "question mark referencing another institution's subject",
        )
        draft_mark = QuestionMark(evaluation_id=draft_evaluation.id, question_id=question.id, marks=5)
        session.add(draft_mark)
        session.flush()
        # Database triggers reject cross-institution relationships even when
        # rows are inserted directly by a privileged migration/maintenance role.
        _expect_tenant_insert_rejection(
            session,
            EvaluationScript(
                institution_id=institution.id,
                subject_id=subject_b.id,
                anonymous_code=f"SDVS-BAD-SCRIPT-{suffix[:8]}",
                object_key="invalid-cross-tenant-script.pdf",
                pdf_sha256="2" * 64,
                page_count=1,
            ),
            "script whose institution differs from its subject examination",
        )
        _expect_tenant_insert_rejection(
            session,
            Allocation(script_id=script.id, evaluator_id=evaluator_b.id, active=True),
            "cross-institution allocation",
        )
        _expect_tenant_insert_rejection(
            session,
            Evaluation(script_id=script.id, evaluator_id=evaluator_b.id, status=Status.DRAFT),
            "cross-institution evaluation",
        )
        _expect_tenant_insert_rejection(
            session,
            IdentityMapping(candidate_id=candidate_b.id, script_id=script.id),
            "cross-institution candidate identity mapping",
        )
        _expect_tenant_insert_rejection(
            session,
            AuditEvent(
                institution_id=institution.id,
                actor_id=evaluator_b.id,
                action="INVALID_TENANT_AUDIT",
                entity_type="tenant_integrity",
                entity_id=script.id,
                detail="{}",
            ),
            "audit event with a foreign actor",
        )

        # Tenant-defining parent references cannot be reassigned after creation.
        _expect_tenant_statement_rejection(
            session,
            "UPDATE examinations SET institution_id = :foreign WHERE id = :id",
            {"foreign": institution_b.id, "id": examination.id},
            "examination institution reassignment",
        )
        _expect_tenant_statement_rejection(
            session,
            "UPDATE subjects SET examination_id = :foreign WHERE id = :id",
            {"foreign": examination_b.id, "id": subject.id},
            "subject examination reassignment",
        )
        _expect_tenant_statement_rejection(
            session,
            "UPDATE candidates SET institution_id = :foreign WHERE id = :id",
            {"foreign": institution.id, "id": candidate_b.id},
            "candidate institution reassignment",
        )
        _expect_tenant_statement_rejection(
            session,
            "UPDATE questions SET subject_id = :foreign WHERE id = :id",
            {"foreign": subject_b.id, "id": question.id},
            "question subject reassignment",
        )
        _expect_tenant_statement_rejection(
            session,
            "UPDATE evaluation_scripts SET subject_id = :foreign WHERE id = :id",
            {"foreign": subject_b.id, "id": script.id},
            "script subject reassignment",
        )
        _expect_tenant_statement_rejection(
            session,
            "UPDATE allocations SET evaluator_id = :foreign WHERE id = :id",
            {"foreign": evaluator_b.id, "id": allocation.id},
            "allocation evaluator reassignment",
        )
        _expect_tenant_statement_rejection(
            session,
            "UPDATE evaluations SET evaluator_id = :foreign WHERE id = :id",
            {"foreign": evaluator_b.id, "id": draft_evaluation.id},
            "evaluation evaluator reassignment",
        )
        _expect_tenant_statement_rejection(
            session,
            "UPDATE identity_mappings SET candidate_id = :foreign WHERE id = :id",
            {"foreign": candidate_b.id, "id": identity_mapping.id},
            "identity mapping candidate reassignment",
        )
        _expect_tenant_statement_rejection(
            session,
            "UPDATE question_marks SET question_id = :foreign WHERE id = :id",
            {"foreign": question_b.id, "id": draft_mark.id},
            "question mark question reassignment",
        )
        _expect_tenant_statement_rejection(
            session,
            "UPDATE audit_events SET institution_id = :foreign WHERE id = :id",
            {"foreign": institution_b.id, "id": audit_event.id},
            "audit event institution reassignment",
        )

        session.execute(text("DELETE FROM question_marks WHERE id = :id"), {"id": draft_mark.id})
        session.execute(text("DELETE FROM evaluations WHERE id = :id"), {"id": draft_evaluation.id})
        session.rollback()
    finally:
        session.close()

    print(
        "Alembic head, PostgreSQL tenant-integrity triggers, disabled-trigger startup "
        "rejection, cross-institution insert/update rejection, immutable submitted marks, "
        "active-allocation uniqueness, and draft mutation behavior verified."
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
