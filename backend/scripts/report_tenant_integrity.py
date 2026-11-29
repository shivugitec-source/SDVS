"""Read-only report of legacy tenant-integrity violations before migration 0005."""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from sqlalchemy import text

from app.db import engine


CHECKS = {
    "scripts": """
        SELECT s.id AS script_id, s.institution_id AS script_institution_id,
               s.subject_id, e.id AS examination_id,
               e.institution_id AS examination_institution_id
        FROM evaluation_scripts s
        JOIN subjects sub ON sub.id = s.subject_id
        JOIN examinations e ON e.id = sub.examination_id
        WHERE s.institution_id IS DISTINCT FROM e.institution_id
        ORDER BY s.id
    """,
    "allocations": """
        SELECT a.id AS allocation_id, a.script_id, a.evaluator_id,
               s.institution_id AS script_institution_id,
               u.institution_id AS evaluator_institution_id,
               e.institution_id AS examination_institution_id
        FROM allocations a
        JOIN evaluation_scripts s ON s.id = a.script_id
        JOIN subjects sub ON sub.id = s.subject_id
        JOIN examinations e ON e.id = sub.examination_id
        JOIN users u ON u.id = a.evaluator_id
        WHERE s.institution_id IS DISTINCT FROM e.institution_id
           OR s.institution_id IS DISTINCT FROM u.institution_id
        ORDER BY a.id
    """,
    "evaluations": """
        SELECT v.id AS evaluation_id, v.script_id, v.evaluator_id,
               s.institution_id AS script_institution_id,
               u.institution_id AS evaluator_institution_id,
               e.institution_id AS examination_institution_id
        FROM evaluations v
        JOIN evaluation_scripts s ON s.id = v.script_id
        JOIN subjects sub ON sub.id = s.subject_id
        JOIN examinations e ON e.id = sub.examination_id
        JOIN users u ON u.id = v.evaluator_id
        WHERE s.institution_id IS DISTINCT FROM e.institution_id
           OR s.institution_id IS DISTINCT FROM u.institution_id
        ORDER BY v.id
    """,
    "identity_mappings": """
        SELECT m.id AS mapping_id, m.candidate_id, m.script_id,
               c.institution_id AS candidate_institution_id,
               s.institution_id AS script_institution_id,
               e.institution_id AS examination_institution_id
        FROM identity_mappings m
        JOIN candidates c ON c.id = m.candidate_id
        JOIN evaluation_scripts s ON s.id = m.script_id
        JOIN subjects sub ON sub.id = s.subject_id
        JOIN examinations e ON e.id = sub.examination_id
        WHERE c.institution_id IS DISTINCT FROM s.institution_id
           OR s.institution_id IS DISTINCT FROM e.institution_id
        ORDER BY m.id
    """,
    "question_marks": """
        SELECT qm.id AS question_mark_id, qm.evaluation_id, qm.question_id,
               q.subject_id AS question_subject_id,
               s.subject_id AS script_subject_id,
               s.institution_id AS script_institution_id,
               e.institution_id AS examination_institution_id,
               u.institution_id AS evaluator_institution_id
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
        ORDER BY qm.id
    """,
    "audit_events": """
        SELECT a.id AS audit_event_id, a.actor_id,
               a.institution_id AS event_institution_id,
               u.institution_id AS actor_institution_id
        FROM audit_events a
        LEFT JOIN users u ON u.id = a.actor_id
        WHERE u.id IS NULL
           OR a.institution_id IS DISTINCT FROM u.institution_id
        ORDER BY a.id
    """,
}


def main() -> int:
    if engine.dialect.name != "postgresql":
        raise RuntimeError("Tenant-integrity reporting requires PostgreSQL.")

    report = {}
    with engine.connect() as connection:
        with connection.begin():
            connection.exec_driver_sql("SET TRANSACTION READ ONLY")
            for name, statement in CHECKS.items():
                rows = connection.execute(text(statement)).mappings().all()
                report[name] = [dict(row) for row in rows]

    print(json.dumps(report, indent=2, default=str))
    violations = sum(len(rows) for rows in report.values())
    print(f"Tenant-integrity violations: {violations}")
    return 1 if violations else 0


if __name__ == "__main__":
    sys.exit(main())
