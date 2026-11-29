"""Enforce institution and subject integrity at the PostgreSQL boundary.

The preflight is read-only and fails closed. It never rewrites legacy records.
"""
from alembic import op
import sqlalchemy as sa

revision = "0005_tenant_integrity"
down_revision = "0004_active_alloc_unique"
branch_labels = None
depends_on = None


def _preflight_legacy_rows() -> None:
    bind = op.get_bind()
    counts = {}
    checks = {
        "scripts": """
            SELECT count(*)
            FROM evaluation_scripts s
            JOIN subjects sub ON sub.id = s.subject_id
            JOIN examinations e ON e.id = sub.examination_id
            WHERE s.institution_id IS DISTINCT FROM e.institution_id
        """,
        "allocations": """
            SELECT count(*)
            FROM allocations a
            JOIN evaluation_scripts s ON s.id = a.script_id
            JOIN subjects sub ON sub.id = s.subject_id
            JOIN examinations e ON e.id = sub.examination_id
            JOIN users u ON u.id = a.evaluator_id
            WHERE s.institution_id IS DISTINCT FROM e.institution_id
               OR s.institution_id IS DISTINCT FROM u.institution_id
        """,
        "evaluations": """
            SELECT count(*)
            FROM evaluations v
            JOIN evaluation_scripts s ON s.id = v.script_id
            JOIN subjects sub ON sub.id = s.subject_id
            JOIN examinations e ON e.id = sub.examination_id
            JOIN users u ON u.id = v.evaluator_id
            WHERE s.institution_id IS DISTINCT FROM e.institution_id
               OR s.institution_id IS DISTINCT FROM u.institution_id
        """,
        "identity_mappings": """
            SELECT count(*)
            FROM identity_mappings m
            JOIN candidates c ON c.id = m.candidate_id
            JOIN evaluation_scripts s ON s.id = m.script_id
            JOIN subjects sub ON sub.id = s.subject_id
            JOIN examinations e ON e.id = sub.examination_id
            WHERE c.institution_id IS DISTINCT FROM s.institution_id
               OR s.institution_id IS DISTINCT FROM e.institution_id
        """,
        "question_marks": """
            SELECT count(*)
            FROM question_marks qm
            JOIN evaluations v ON v.id = qm.evaluation_id
            JOIN evaluation_scripts s ON s.id = v.script_id
            JOIN subjects sub ON sub.id = s.subject_id
            JOIN examinations e ON e.id = sub.examination_id
            JOIN users u ON u.id = v.evaluator_id
            JOIN questions q ON q.id = qm.question_id
            WHERE q.subject_id IS DISTINCT FROM s.subject_id
               OR s.institution_id IS DISTINCT FROM e.institution_id
               OR s.institution_id IS DISTINCT FROM u.institution_id
        """,
        "audit_events": """
            SELECT count(*)
            FROM audit_events a
            LEFT JOIN users u ON u.id = a.actor_id
            WHERE u.id IS NULL
               OR a.institution_id IS DISTINCT FROM u.institution_id
        """,
    }
    for name, statement in checks.items():
        counts[name] = int(bind.execute(sa.text(statement)).scalar_one())

    if any(counts.values()):
        details = ", ".join(f"{name}={count}" for name, count in counts.items())
        raise RuntimeError(
            "Tenant integrity migration refused; legacy rows violate institution "
            f"boundaries ({details}). No rows were changed. Run "
            "'python scripts/report_tenant_integrity.py' under a read-only "
            "maintenance connection, review every affected record with the "
            "institutional data owner, apply an approved audited remediation, "
            "and retry the migration."
        )


def upgrade() -> None:
    if op.get_bind().dialect.name != "postgresql":
        return

    _preflight_legacy_rows()

    # Serialize every mark mutation with the parent evaluation row. This also
    # closes the INSERT-after-submit gap left by the original 0002 trigger.
    op.execute("""
        CREATE OR REPLACE FUNCTION sdvs_reject_submitted_mark_mutation()
        RETURNS trigger AS $sdvs$
        DECLARE
            target_eval text;
            target_status text;
        BEGIN
            IF TG_OP = 'DELETE' THEN
                target_eval := OLD.evaluation_id;
            ELSE
                target_eval := NEW.evaluation_id;
            END IF;

            SELECT status::text
              INTO target_status
              FROM evaluations
             WHERE id = target_eval
             FOR UPDATE;

            IF target_status IN ('SUBMITTED', 'APPROVED') THEN
                RAISE EXCEPTION 'Submitted valuation is immutable'
                    USING ERRCODE = '23514';
            END IF;

            IF TG_OP = 'DELETE' THEN
                RETURN OLD;
            END IF;
            RETURN NEW;
        END;
        $sdvs$ LANGUAGE plpgsql;
    """)
    op.execute("DROP TRIGGER IF EXISTS trg_sdvs_immutable_marks ON question_marks")
    op.execute("""
        CREATE TRIGGER trg_sdvs_immutable_marks
        BEFORE INSERT OR UPDATE OR DELETE ON question_marks
        FOR EACH ROW EXECUTE FUNCTION sdvs_reject_submitted_mark_mutation();
    """)

    op.execute("""
        CREATE OR REPLACE FUNCTION sdvs_validate_script_tenant()
        RETURNS trigger AS $sdvs$
        DECLARE
            parent_institution text;
        BEGIN
            IF TG_OP = 'UPDATE'
               AND (NEW.id IS DISTINCT FROM OLD.id
                    OR NEW.institution_id IS DISTINCT FROM OLD.institution_id
                    OR NEW.subject_id IS DISTINCT FROM OLD.subject_id) THEN
                RAISE EXCEPTION 'Script tenant ownership and subject are immutable'
                    USING ERRCODE = '23514';
            END IF;

            SELECT e.institution_id
              INTO parent_institution
              FROM subjects sub
              JOIN examinations e ON e.id = sub.examination_id
             WHERE sub.id = NEW.subject_id;

            IF NOT FOUND OR parent_institution IS DISTINCT FROM NEW.institution_id THEN
                RAISE EXCEPTION 'Evaluation script institution must match its subject examination'
                    USING ERRCODE = '23514';
            END IF;
            RETURN NEW;
        END;
        $sdvs$ LANGUAGE plpgsql;
    """)
    op.execute("""
        CREATE OR REPLACE FUNCTION sdvs_validate_allocation_tenant()
        RETURNS trigger AS $sdvs$
        DECLARE
            script_institution text;
            exam_institution text;
            evaluator_institution text;
        BEGIN
            IF TG_OP = 'UPDATE'
               AND (NEW.id IS DISTINCT FROM OLD.id
                    OR NEW.script_id IS DISTINCT FROM OLD.script_id
                    OR NEW.evaluator_id IS DISTINCT FROM OLD.evaluator_id) THEN
                RAISE EXCEPTION 'Allocation tenant ownership is immutable'
                    USING ERRCODE = '23514';
            END IF;

            SELECT s.institution_id, e.institution_id, u.institution_id
              INTO script_institution, exam_institution, evaluator_institution
              FROM evaluation_scripts s
              JOIN subjects sub ON sub.id = s.subject_id
              JOIN examinations e ON e.id = sub.examination_id
              JOIN users u ON u.id = NEW.evaluator_id
             WHERE s.id = NEW.script_id;

            IF NOT FOUND
               OR script_institution IS DISTINCT FROM exam_institution
               OR script_institution IS DISTINCT FROM evaluator_institution THEN
                RAISE EXCEPTION 'Allocation script and evaluator must belong to the same institution'
                    USING ERRCODE = '23514';
            END IF;
            RETURN NEW;
        END;
        $sdvs$ LANGUAGE plpgsql;
    """)
    op.execute("""
        CREATE OR REPLACE FUNCTION sdvs_validate_evaluation_tenant()
        RETURNS trigger AS $sdvs$
        DECLARE
            script_institution text;
            exam_institution text;
            evaluator_institution text;
        BEGIN
            IF TG_OP = 'UPDATE'
               AND (NEW.id IS DISTINCT FROM OLD.id
                    OR NEW.script_id IS DISTINCT FROM OLD.script_id
                    OR NEW.evaluator_id IS DISTINCT FROM OLD.evaluator_id) THEN
                RAISE EXCEPTION 'Evaluation tenant ownership is immutable'
                    USING ERRCODE = '23514';
            END IF;

            SELECT s.institution_id, e.institution_id, u.institution_id
              INTO script_institution, exam_institution, evaluator_institution
              FROM evaluation_scripts s
              JOIN subjects sub ON sub.id = s.subject_id
              JOIN examinations e ON e.id = sub.examination_id
              JOIN users u ON u.id = NEW.evaluator_id
             WHERE s.id = NEW.script_id;

            IF NOT FOUND
               OR script_institution IS DISTINCT FROM exam_institution
               OR script_institution IS DISTINCT FROM evaluator_institution THEN
                RAISE EXCEPTION 'Evaluation script and evaluator must belong to the same institution'
                    USING ERRCODE = '23514';
            END IF;
            RETURN NEW;
        END;
        $sdvs$ LANGUAGE plpgsql;
    """)
    op.execute("""
        CREATE OR REPLACE FUNCTION sdvs_validate_identity_mapping_tenant()
        RETURNS trigger AS $sdvs$
        DECLARE
            candidate_institution text;
            script_institution text;
            exam_institution text;
        BEGIN
            IF TG_OP = 'UPDATE'
               AND (NEW.id IS DISTINCT FROM OLD.id
                    OR NEW.candidate_id IS DISTINCT FROM OLD.candidate_id
                    OR NEW.script_id IS DISTINCT FROM OLD.script_id) THEN
                RAISE EXCEPTION 'Identity mapping ownership is immutable'
                    USING ERRCODE = '23514';
            END IF;

            SELECT c.institution_id, s.institution_id, e.institution_id
              INTO candidate_institution, script_institution, exam_institution
              FROM candidates c
              JOIN evaluation_scripts s ON s.id = NEW.script_id
              JOIN subjects sub ON sub.id = s.subject_id
              JOIN examinations e ON e.id = sub.examination_id
             WHERE c.id = NEW.candidate_id;

            IF NOT FOUND
               OR candidate_institution IS DISTINCT FROM script_institution
               OR script_institution IS DISTINCT FROM exam_institution THEN
                RAISE EXCEPTION 'Candidate identity and answer script must belong to the same institution'
                    USING ERRCODE = '23514';
            END IF;
            RETURN NEW;
        END;
        $sdvs$ LANGUAGE plpgsql;
    """)
    op.execute("""
        CREATE OR REPLACE FUNCTION sdvs_validate_question_mark_tenant()
        RETURNS trigger AS $sdvs$
        DECLARE
            script_institution text;
            exam_institution text;
            evaluator_institution text;
            script_subject text;
            question_subject text;
        BEGIN
            IF TG_OP = 'UPDATE'
               AND (NEW.id IS DISTINCT FROM OLD.id
                    OR NEW.evaluation_id IS DISTINCT FROM OLD.evaluation_id
                    OR NEW.question_id IS DISTINCT FROM OLD.question_id) THEN
                RAISE EXCEPTION 'Question mark evaluation and question ownership are immutable'
                    USING ERRCODE = '23514';
            END IF;

            SELECT s.institution_id, e.institution_id, u.institution_id,
                   s.subject_id, q.subject_id
              INTO script_institution, exam_institution, evaluator_institution,
                   script_subject, question_subject
              FROM evaluations v
              JOIN evaluation_scripts s ON s.id = v.script_id
              JOIN subjects sub ON sub.id = s.subject_id
              JOIN examinations e ON e.id = sub.examination_id
              JOIN users u ON u.id = v.evaluator_id
              JOIN questions q ON q.id = NEW.question_id
             WHERE v.id = NEW.evaluation_id;

            IF NOT FOUND
               OR script_institution IS DISTINCT FROM exam_institution
               OR script_institution IS DISTINCT FROM evaluator_institution
               OR script_subject IS DISTINCT FROM question_subject THEN
                RAISE EXCEPTION 'Question mark must reference a question in the evaluation script subject and institution'
                    USING ERRCODE = '23514';
            END IF;
            RETURN NEW;
        END;
        $sdvs$ LANGUAGE plpgsql;
    """)
    op.execute("""
        CREATE OR REPLACE FUNCTION sdvs_validate_audit_event_tenant()
        RETURNS trigger AS $sdvs$
        DECLARE
            actor_institution text;
        BEGIN
            SELECT institution_id
              INTO actor_institution
              FROM users
             WHERE id = NEW.actor_id;

            IF NOT FOUND OR actor_institution IS DISTINCT FROM NEW.institution_id THEN
                RAISE EXCEPTION 'Audit event institution must match its actor'
                    USING ERRCODE = '23514';
            END IF;
            RETURN NEW;
        END;
        $sdvs$ LANGUAGE plpgsql;
    """)

    op.execute("""
        CREATE OR REPLACE FUNCTION sdvs_reject_examination_tenant_change()
        RETURNS trigger AS $sdvs$
        BEGIN
            IF NEW.id IS DISTINCT FROM OLD.id
               OR NEW.institution_id IS DISTINCT FROM OLD.institution_id THEN
                RAISE EXCEPTION 'Examination tenant ownership is immutable'
                    USING ERRCODE = '23514';
            END IF;
            RETURN NEW;
        END;
        $sdvs$ LANGUAGE plpgsql;
    """)
    op.execute("""
        CREATE OR REPLACE FUNCTION sdvs_reject_subject_tenant_change()
        RETURNS trigger AS $sdvs$
        BEGIN
            IF NEW.id IS DISTINCT FROM OLD.id
               OR NEW.examination_id IS DISTINCT FROM OLD.examination_id THEN
                RAISE EXCEPTION 'Subject examination ownership is immutable'
                    USING ERRCODE = '23514';
            END IF;
            RETURN NEW;
        END;
        $sdvs$ LANGUAGE plpgsql;
    """)
    op.execute("""
        CREATE OR REPLACE FUNCTION sdvs_reject_candidate_tenant_change()
        RETURNS trigger AS $sdvs$
        BEGIN
            IF NEW.id IS DISTINCT FROM OLD.id
               OR NEW.institution_id IS DISTINCT FROM OLD.institution_id THEN
                RAISE EXCEPTION 'Candidate institution ownership is immutable'
                    USING ERRCODE = '23514';
            END IF;
            RETURN NEW;
        END;
        $sdvs$ LANGUAGE plpgsql;
    """)
    op.execute("""
        CREATE OR REPLACE FUNCTION sdvs_reject_question_tenant_change()
        RETURNS trigger AS $sdvs$
        BEGIN
            IF NEW.id IS DISTINCT FROM OLD.id
               OR NEW.subject_id IS DISTINCT FROM OLD.subject_id THEN
                RAISE EXCEPTION 'Question subject ownership is immutable'
                    USING ERRCODE = '23514';
            END IF;
            RETURN NEW;
        END;
        $sdvs$ LANGUAGE plpgsql;
    """)

    trigger_specs = (
        ("trg_sdvs_tenant_script", "evaluation_scripts", "sdvs_validate_script_tenant", "INSERT OR UPDATE"),
        ("trg_sdvs_tenant_allocation", "allocations", "sdvs_validate_allocation_tenant", "INSERT OR UPDATE"),
        ("trg_sdvs_tenant_evaluation", "evaluations", "sdvs_validate_evaluation_tenant", "INSERT OR UPDATE"),
        ("trg_sdvs_tenant_identity_mapping", "identity_mappings", "sdvs_validate_identity_mapping_tenant", "INSERT OR UPDATE"),
        ("trg_sdvs_tenant_question_mark", "question_marks", "sdvs_validate_question_mark_tenant", "INSERT OR UPDATE"),
        ("trg_sdvs_tenant_audit_event", "audit_events", "sdvs_validate_audit_event_tenant", "INSERT OR UPDATE"),
        ("trg_sdvs_immutable_examination_tenant", "examinations", "sdvs_reject_examination_tenant_change", "UPDATE"),
        ("trg_sdvs_immutable_subject_tenant", "subjects", "sdvs_reject_subject_tenant_change", "UPDATE"),
        ("trg_sdvs_immutable_candidate_tenant", "candidates", "sdvs_reject_candidate_tenant_change", "UPDATE"),
        ("trg_sdvs_immutable_question_tenant", "questions", "sdvs_reject_question_tenant_change", "UPDATE"),
    )
    for name, table, function, events in trigger_specs:
        op.execute(sa.text(f"DROP TRIGGER IF EXISTS {name} ON {table}"))
        op.execute(sa.text(
            f"CREATE TRIGGER {name} BEFORE {events} ON {table} "
            f"FOR EACH ROW EXECUTE FUNCTION {function}()"
        ))


def downgrade() -> None:
    if op.get_bind().dialect.name != "postgresql":
        return

    trigger_specs = (
        ("trg_sdvs_tenant_script", "evaluation_scripts"),
        ("trg_sdvs_tenant_allocation", "allocations"),
        ("trg_sdvs_tenant_evaluation", "evaluations"),
        ("trg_sdvs_tenant_identity_mapping", "identity_mappings"),
        ("trg_sdvs_tenant_question_mark", "question_marks"),
        ("trg_sdvs_tenant_audit_event", "audit_events"),
        ("trg_sdvs_immutable_examination_tenant", "examinations"),
        ("trg_sdvs_immutable_subject_tenant", "subjects"),
        ("trg_sdvs_immutable_candidate_tenant", "candidates"),
        ("trg_sdvs_immutable_question_tenant", "questions"),
    )
    for name, table in trigger_specs:
        op.execute(sa.text(f"DROP TRIGGER IF EXISTS {name} ON {table}"))

    functions = (
        "sdvs_validate_script_tenant",
        "sdvs_validate_allocation_tenant",
        "sdvs_validate_evaluation_tenant",
        "sdvs_validate_identity_mapping_tenant",
        "sdvs_validate_question_mark_tenant",
        "sdvs_validate_audit_event_tenant",
        "sdvs_reject_examination_tenant_change",
        "sdvs_reject_subject_tenant_change",
        "sdvs_reject_candidate_tenant_change",
        "sdvs_reject_question_tenant_change",
    )
    for function in functions:
        op.execute(sa.text(f"DROP FUNCTION IF EXISTS {function}()"))

    # Restore the exact 0002 behaviour when rolling back this revision.
    op.execute("""
        CREATE OR REPLACE FUNCTION sdvs_reject_submitted_mark_mutation()
        RETURNS trigger AS $sdvs$
        DECLARE
            target_eval text;
        BEGIN
            target_eval := COALESCE(NEW.evaluation_id, OLD.evaluation_id);
            IF EXISTS (
                SELECT 1 FROM evaluations
                WHERE id = target_eval AND status IN ('SUBMITTED', 'APPROVED')
            ) THEN
                RAISE EXCEPTION 'Submitted valuation is immutable';
            END IF;
            IF TG_OP = 'DELETE' THEN
                RETURN OLD;
            END IF;
            RETURN NEW;
        END;
        $sdvs$ LANGUAGE plpgsql;
    """)
    op.execute("DROP TRIGGER IF EXISTS trg_sdvs_immutable_marks ON question_marks")
    op.execute("""
        CREATE TRIGGER trg_sdvs_immutable_marks
        BEFORE UPDATE OR DELETE ON question_marks
        FOR EACH ROW EXECUTE FUNCTION sdvs_reject_submitted_mark_mutation();
    """)
