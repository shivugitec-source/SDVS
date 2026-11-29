#!/usr/bin/env python3
"""PostgreSQL/FastAPI tenant-isolation regression using synthetic institutions only.

The API uses the restricted sdvs_app role. A separate fixture administrator seeds
valid and deliberately inconsistent cross-institution rows so every API boundary
must fail closed rather than relying on route-created data being well formed.
"""
from __future__ import annotations

import os
import sys
import uuid
from pathlib import Path

from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker


ROOT = Path(__file__).resolve().parents[1]


def main() -> None:
    database_url = os.environ.get("DATABASE_URL", "")
    fixture_database_url = os.environ.get("FIXTURE_DATABASE_URL", "")
    if not database_url.startswith("postgresql+psycopg://sdvs_app:"):
        raise RuntimeError("DATABASE_URL must use the restricted PostgreSQL sdvs_app role.")
    if not fixture_database_url.startswith("postgresql+psycopg://"):
        raise RuntimeError("FIXTURE_DATABASE_URL must use the disposable PostgreSQL fixture administrator.")
    if database_url == fixture_database_url:
        raise RuntimeError("API runtime and fixture database roles must be different.")

    os.environ.update({
        "JWT_SECRET": "sdvs-ci-tenant-jwt-secret-0123456789-abcdefghijkl",
        "OTP_SECRET": "sdvs-ci-tenant-otp-secret-0123456789-abcdefghijkl",
        "DEV_BOOTSTRAP": "false",
    })
    sys.path.insert(0, str(ROOT))

    from backend.app import main as api_module
    from backend.app.db import get_db
    from backend.app.models import (
        Allocation,
        AuditEvent,
        Evaluation,
        EvaluationScript,
        Examination,
        Institution,
        Question,
        Role,
        Status,
        Subject,
        User,
        UserProfile,
    )

    fixture_engine = create_engine(fixture_database_url, pool_pre_ping=True)
    FixtureSessionLocal = sessionmaker(
        bind=fixture_engine, autoflush=False, autocommit=False
    )
    RuntimeSessionLocal = sessionmaker(
        bind=api_module.engine, autoflush=False, autocommit=False
    )

    previous_override = api_module.app.dependency_overrides.get(get_db)

    def override_get_db():
        with RuntimeSessionLocal() as db:
            yield db

    api_module.app.dependency_overrides[get_db] = override_get_db
    client = TestClient(api_module.app)
    fixture_ids = {
        "institutions": [],
        "users": [],
        "exams": [],
        "subjects": [],
        "questions": [],
        "scripts": [],
        "allocations": [],
        "evaluations": [],
    }
    suffix = uuid.uuid4().hex[:12]

    try:
        with api_module.engine.connect() as connection:
            runtime_role = connection.exec_driver_sql("SELECT current_user").scalar_one()
        assert runtime_role == "sdvs_app", (
            f"Tenant isolation API must run as sdvs_app, not {runtime_role!r}."
        )

        with FixtureSessionLocal() as db:
            institution_a = Institution(
                name=f"Synthetic Tenant A {suffix}",
                code=f"TEN-A-{suffix}",
            )
            institution_b = Institution(
                name=f"Synthetic Tenant B {suffix}",
                code=f"TEN-B-{suffix}",
            )
            db.add_all([institution_a, institution_b])
            db.flush()

            admin_a = User(
                institution_id=institution_a.id,
                username=f"tenant-a-admin-{suffix}@example.test",
                password_hash="unused-test-only",
                role=Role.SUPER_ADMIN,
            )
            evaluator_a = User(
                institution_id=institution_a.id,
                username=f"tenant-a-evaluator-{suffix}@example.test",
                password_hash="unused-test-only",
                role=Role.EVALUATOR,
            )
            admin_b = User(
                institution_id=institution_b.id,
                username=f"tenant-b-admin-{suffix}@example.test",
                password_hash="unused-test-only",
                role=Role.SUPER_ADMIN,
            )
            evaluator_b = User(
                institution_id=institution_b.id,
                username=f"tenant-b-evaluator-{suffix}@example.test",
                password_hash="unused-test-only",
                role=Role.EVALUATOR,
            )
            db.add_all([admin_a, evaluator_a, admin_b, evaluator_b])
            db.flush()

            digits = str(int(suffix[:10], 16)).zfill(10)
            db.add_all([
                UserProfile(
                    user_id=admin_a.id,
                    full_name=f"Tenant A Admin {suffix}",
                    email=admin_a.username,
                    phone=f"+1555{digits}",
                ),
                UserProfile(
                    user_id=evaluator_a.id,
                    full_name=f"Tenant A Evaluator {suffix}",
                    email=evaluator_a.username,
                    phone=f"+1556{digits}",
                ),
                UserProfile(
                    user_id=admin_b.id,
                    full_name=f"Tenant B Admin {suffix}",
                    email=admin_b.username,
                    phone=f"+1557{digits}",
                ),
                UserProfile(
                    user_id=evaluator_b.id,
                    full_name=f"Tenant B Evaluator {suffix}",
                    email=evaluator_b.username,
                    phone=f"+1558{digits}",
                ),
            ])

            exam_a = Examination(
                institution_id=institution_a.id,
                name=f"Tenant A Examination {suffix}",
                academic_year="2026-27",
            )
            exam_b = Examination(
                institution_id=institution_b.id,
                name=f"Tenant B Examination {suffix}",
                academic_year="2026-27",
            )
            db.add_all([exam_a, exam_b])
            db.flush()

            subject_a = Subject(
                examination_id=exam_a.id,
                code=f"A-{suffix}",
                name=f"Tenant A Subject {suffix}",
                max_marks=10,
            )
            subject_b = Subject(
                examination_id=exam_b.id,
                code=f"B-{suffix}",
                name=f"Tenant B Subject {suffix}",
                max_marks=10,
            )
            db.add_all([subject_a, subject_b])
            db.flush()

            question_a = Question(
                subject_id=subject_a.id,
                question_number="1",
                max_marks=10,
                rubric=f"PRIVATE TENANT A RUBRIC {suffix}",
            )
            question_b = Question(
                subject_id=subject_b.id,
                question_number="1",
                max_marks=10,
                rubric=f"PRIVATE TENANT B RUBRIC {suffix}",
            )
            db.add_all([question_a, question_b])
            db.flush()

            script_a = EvaluationScript(
                institution_id=institution_a.id,
                subject_id=subject_a.id,
                anonymous_code=f"A-VALID-{suffix}",
                object_key=f"tenant-isolation/{suffix}/a-valid.pdf",
                pdf_sha256="a" * 64,
                page_count=1,
            )
            script_b = EvaluationScript(
                institution_id=institution_b.id,
                subject_id=subject_b.id,
                anonymous_code=f"B-VALID-{suffix}",
                object_key=f"tenant-isolation/{suffix}/b-valid.pdf",
                pdf_sha256="b" * 64,
                page_count=1,
            )
            # These deliberately inconsistent rows simulate legacy/imported data:
            # the script's institution disagrees with its subject's parent exam.
            corrupt_script_a = EvaluationScript(
                institution_id=institution_a.id,
                subject_id=subject_b.id,
                anonymous_code=f"A-CORRUPT-{suffix}",
                object_key=f"tenant-isolation/{suffix}/a-corrupt.pdf",
                pdf_sha256="c" * 64,
                page_count=1,
            )
            corrupt_script_b = EvaluationScript(
                institution_id=institution_b.id,
                subject_id=subject_a.id,
                anonymous_code=f"B-CORRUPT-{suffix}",
                object_key=f"tenant-isolation/{suffix}/b-corrupt.pdf",
                pdf_sha256="d" * 64,
                page_count=1,
            )
            db.add_all([script_a, script_b, corrupt_script_a, corrupt_script_b])
            db.flush()

            allocation_a = Allocation(
                script_id=script_a.id,
                evaluator_id=evaluator_a.id,
                active=True,
            )
            allocation_b = Allocation(
                script_id=script_b.id,
                evaluator_id=evaluator_b.id,
                active=True,
            )
            corrupt_allocation_a = Allocation(
                script_id=corrupt_script_a.id,
                evaluator_id=evaluator_a.id,
                active=True,
            )
            corrupt_allocation_b = Allocation(
                script_id=corrupt_script_b.id,
                evaluator_id=evaluator_b.id,
                active=True,
            )
            # These deliberately invalid allocations must never disclose the
            # foreign evaluator's profile through the owning institution's UI.
            foreign_allocation_a = Allocation(
                script_id=script_a.id,
                evaluator_id=evaluator_b.id,
                active=True,
            )
            foreign_allocation_b = Allocation(
                script_id=script_b.id,
                evaluator_id=evaluator_a.id,
                active=True,
            )
            evaluation_corrupt_a = Evaluation(
                script_id=corrupt_script_a.id,
                evaluator_id=evaluator_a.id,
                status=Status.DRAFT,
            )
            evaluation_corrupt_b = Evaluation(
                script_id=corrupt_script_b.id,
                evaluator_id=evaluator_b.id,
                status=Status.DRAFT,
            )
            evaluation_b = Evaluation(
                script_id=script_b.id,
                evaluator_id=evaluator_b.id,
                status=Status.DRAFT,
            )
            db.add_all([
                allocation_a,
                allocation_b,
                corrupt_allocation_a,
                corrupt_allocation_b,
                foreign_allocation_a,
                foreign_allocation_b,
                evaluation_corrupt_a,
                evaluation_corrupt_b,
                evaluation_b,
            ])
            db.commit()

            fixture_ids = {
                "institutions": [institution_a.id, institution_b.id],
                "users": [admin_a.id, evaluator_a.id, admin_b.id, evaluator_b.id],
                "exams": [exam_a.id, exam_b.id],
                "subjects": [subject_a.id, subject_b.id],
                "questions": [question_a.id, question_b.id],
                "scripts": [
                    script_a.id,
                    script_b.id,
                    corrupt_script_a.id,
                    corrupt_script_b.id,
                ],
                "allocations": [
                    allocation_a.id,
                    allocation_b.id,
                    corrupt_allocation_a.id,
                    corrupt_allocation_b.id,
                    foreign_allocation_a.id,
                    foreign_allocation_b.id,
                ],
                "evaluations": [
                    evaluation_corrupt_a.id,
                    evaluation_corrupt_b.id,
                    evaluation_b.id,
                ],
            }
            ids = {
                "admin_a": admin_a.id,
                "evaluator_a": evaluator_a.id,
                "admin_b": admin_b.id,
                "evaluator_b": evaluator_b.id,
                "exam_a": exam_a.id,
                "exam_b": exam_b.id,
                "subject_a": subject_a.id,
                "subject_b": subject_b.id,
                "script_a": script_a.id,
                "script_b": script_b.id,
                "corrupt_script_a": corrupt_script_a.id,
                "corrupt_script_b": corrupt_script_b.id,
                "allocation_a": allocation_a.id,
                "allocation_b": allocation_b.id,
                "evaluation_corrupt_a": evaluation_corrupt_a.id,
                "evaluation_corrupt_b": evaluation_corrupt_b.id,
                "evaluation_b": evaluation_b.id,
                "evaluator_a_name": f"Tenant A Evaluator {suffix}",
                "evaluator_b_name": f"Tenant B Evaluator {suffix}",
                "admin_a_token": api_module.create_token(admin_a),
                "evaluator_a_token": api_module.create_token(evaluator_a),
                "admin_b_token": api_module.create_token(admin_b),
                "evaluator_b_token": api_module.create_token(evaluator_b),
            }

        def headers(token: str) -> dict[str, str]:
            return {"Authorization": f"Bearer {token}"}

        def expect(response, status: int, label: str) -> None:
            assert response.status_code == status, (
                f"{label}: expected HTTP {status}, got {response.status_code}: {response.text}"
            )

        admin_a_headers = headers(ids["admin_a_token"])
        admin_b_headers = headers(ids["admin_b_token"])
        evaluator_a_headers = headers(ids["evaluator_a_token"])
        evaluator_b_headers = headers(ids["evaluator_b_token"])

        # Administrator list/search/dashboard surfaces remain institution-scoped.
        for token_headers, own_script, foreign_script, own_evaluator_name, foreign_evaluator_name, foreign_subject_name in [
            (
                admin_a_headers,
                ids["script_a"],
                ids["script_b"],
                ids["evaluator_a_name"],
                ids["evaluator_b_name"],
                f"Tenant B Subject {suffix}",
            ),
            (
                admin_b_headers,
                ids["script_b"],
                ids["script_a"],
                ids["evaluator_b_name"],
                ids["evaluator_a_name"],
                f"Tenant A Subject {suffix}",
            ),
        ]:
            scripts = client.get(
                "/admin/scripts",
                params={"search": suffix, "limit": 100},
                headers=token_headers,
            )
            expect(scripts, 200, "institution-scoped admin script list")
            script_payload = scripts.json()
            assert script_payload["total"] == 1, script_payload
            assert [item["script_id"] for item in script_payload["items"]] == [own_script]
            assert foreign_script not in {item["script_id"] for item in script_payload["items"]}
            own_item = script_payload["items"][0]
            assert [item["evaluator_name"] for item in own_item["allocations"]] == [own_evaluator_name]
            assert foreign_evaluator_name not in scripts.text
            foreign_evaluator_search = client.get(
                "/admin/scripts",
                params={"search": foreign_evaluator_name, "limit": 100},
                headers=token_headers,
            )
            expect(foreign_evaluator_search, 200, "foreign evaluator search")
            assert foreign_evaluator_search.json()["total"] == 0

            foreign_subject_search = client.get(
                "/admin/scripts",
                params={"search": foreign_subject_name, "limit": 100},
                headers=token_headers,
            )
            expect(foreign_subject_search, 200, "foreign subject search")
            assert foreign_subject_search.json()["total"] == 0

            users = client.get(
                "/admin/users",
                params={"search": suffix, "limit": 100},
                headers=token_headers,
            )
            expect(users, 200, "institution-scoped admin user list")
            assert users.json()["total"] == 2, users.json()
            assert foreign_evaluator_name not in users.text

            examinations = client.get(
                "/examinations",
                params={"search": suffix, "limit": 100},
                headers=token_headers,
            )
            expect(examinations, 200, "institution-scoped examination list")
            assert examinations.json()["total"] == 1, examinations.json()

            dashboard = client.get("/admin/dashboard", headers=token_headers)
            expect(dashboard, 200, "institution-scoped dashboard")
            assert dashboard.json()["total_scripts"] == 1, dashboard.json()

        # Evaluator lists and every script-bound read/write route reject both
        # foreign scripts and same-institution scripts whose subject hierarchy
        # points into another institution.
        for token_headers, own_script, foreign_script, corrupt_script, own_corrupt_evaluation, foreign_evaluation in [
            (
                evaluator_a_headers,
                ids["script_a"],
                ids["script_b"],
                ids["corrupt_script_a"],
                ids["evaluation_corrupt_a"],
                ids["evaluation_b"],
            ),
            (
                evaluator_b_headers,
                ids["script_b"],
                ids["script_a"],
                ids["corrupt_script_b"],
                ids["evaluation_corrupt_b"],
                ids["evaluation_corrupt_a"],
            ),
        ]:
            listing = client.get("/evaluator/scripts", headers=token_headers)
            expect(listing, 200, "evaluator script list")
            assert [item["script_id"] for item in listing.json()] == [own_script]

            for script_id in (foreign_script, corrupt_script):
                expect(
                    client.get(f"/evaluator/scripts/{script_id}/questions", headers=token_headers),
                    404,
                    "cross-institution question/rubric access",
                )
                expect(
                    client.get(f"/evaluator/scripts/{script_id}/evaluation", headers=token_headers),
                    404,
                    "cross-institution evaluation read",
                )
                expect(
                    client.post(
                        "/evaluations",
                        json={"script_id": script_id, "marks": []},
                        headers=token_headers,
                    ),
                    404,
                    "cross-institution draft save",
                )

            expect(
                client.post(
                    f"/evaluations/{foreign_evaluation}/submit",
                    headers=token_headers,
                ),
                404,
                "cross-institution submission",
            )
            expect(
                client.post(
                    f"/evaluations/{own_corrupt_evaluation}/submit",
                    headers=token_headers,
                ),
                404,
                "submission for a script with a foreign subject hierarchy",
            )

        # Private storage must not be touched for a foreign or hierarchy-corrupt
        # script: authorization fails before an object key is resolved.
        original_get_object = api_module.get_object
        storage_reads: list[str] = []

        def forbidden_object_read(key: str):
            storage_reads.append(key)
            raise AssertionError(f"Unauthorized tenant attempted storage read: {key}")

        api_module.get_object = forbidden_object_read
        try:
            for token_headers, script_ids in [
                (evaluator_a_headers, [ids["script_b"], ids["corrupt_script_a"]]),
                (evaluator_b_headers, [ids["script_a"], ids["corrupt_script_b"]]),
            ]:
                for script_id in script_ids:
                    expect(
                        client.get(f"/evaluator/scripts/{script_id}/pdf", headers=token_headers),
                        404,
                        "cross-institution private PDF access",
                    )
        finally:
            api_module.get_object = original_get_object
        assert storage_reads == [], storage_reads

        # Parent examination/subject routes and PDF upload also fail closed.
        for token_headers, foreign_exam, foreign_subject in [
            (admin_a_headers, ids["exam_b"], ids["subject_b"]),
            (admin_b_headers, ids["exam_a"], ids["subject_a"]),
        ]:
            expect(
                client.get(f"/examinations/{foreign_exam}/subjects", headers=token_headers),
                404,
                "cross-institution subject list",
            )
            expect(
                client.post(
                    f"/examinations/{foreign_exam}/subjects",
                    json={"code": f"NO-{suffix}", "name": "Must not exist", "max_marks": 10},
                    headers=token_headers,
                ),
                404,
                "cross-institution subject creation",
            )
            expect(
                client.get(f"/subjects/{foreign_subject}/questions", headers=token_headers),
                404,
                "cross-institution question list",
            )
            expect(
                client.post(
                    f"/subjects/{foreign_subject}/questions",
                    json={"question_number": "X", "max_marks": 1, "rubric": "must not leak"},
                    headers=token_headers,
                ),
                404,
                "cross-institution question creation",
            )
            upload = client.post(
                "/scripts/upload",
                data={
                    "subject_id": foreign_subject,
                    "candidate_name": "Synthetic Cross-Tenant Candidate",
                    "register_number": f"NO-{suffix}",
                },
                files={"file": ("synthetic.pdf", b"%PDF-1.4\n%%EOF", "application/pdf")},
                headers=token_headers,
            )
            expect(upload, 404, "cross-institution PDF upload")

        # Assignment and user-management routes reject foreign identifiers and
        # reject mismatched script/evaluator institutions independently.
        expect(
            client.post(
                "/allocations",
                json={"script_id": ids["script_b"], "evaluator_id": ids["evaluator_a"]},
                headers=admin_a_headers,
            ),
            404,
            "assigning a foreign script",
        )
        expect(
            client.post(
                "/allocations",
                json={"script_id": ids["script_a"], "evaluator_id": ids["evaluator_b"]},
                headers=admin_a_headers,
            ),
            400,
            "assigning a foreign evaluator",
        )
        expect(
            client.post(
                f"/allocations/{ids['allocation_b']}/revoke",
                headers=admin_a_headers,
            ),
            404,
            "revoking a foreign allocation",
        )
        expect(
            client.patch(
                f"/admin/users/{ids['evaluator_b']}/active",
                params={"active": "false"},
                headers=admin_a_headers,
            ),
            404,
            "deactivating a foreign user",
        )
        expect(
            client.post(
                "/allocations",
                json={"script_id": ids["corrupt_script_a"], "evaluator_id": ids["evaluator_a"]},
                headers=admin_a_headers,
            ),
            404,
            "assigning a hierarchy-corrupt script",
        )

        expect(
            client.post(
                "/allocations",
                json={"script_id": ids["script_a"], "evaluator_id": ids["evaluator_b"]},
                headers=admin_b_headers,
            ),
            404,
            "tenant B assigning a tenant A script",
        )
        expect(
            client.post(
                "/allocations",
                json={"script_id": ids["script_b"], "evaluator_id": ids["evaluator_a"]},
                headers=admin_b_headers,
            ),
            400,
            "tenant B assigning a tenant A evaluator",
        )
        expect(
            client.post(
                "/allocations",
                json={"script_id": ids["corrupt_script_b"], "evaluator_id": ids["evaluator_b"]},
                headers=admin_b_headers,
            ),
            404,
            "tenant B assigning a hierarchy-corrupt script",
        )
        expect(
            client.post(
                f"/allocations/{ids['allocation_a']}/revoke",
                headers=admin_b_headers,
            ),
            404,
            "tenant B revoking tenant A allocation",
        )
        expect(
            client.patch(
                f"/admin/users/{ids['evaluator_a']}/active",
                params={"active": "false"},
                headers=admin_b_headers,
            ),
            404,
            "tenant B deactivating tenant A user",
        )

        print(
            "PostgreSQL tenant-isolation workflow passed: symmetric institution-scoped "
            "admin/evaluator lists, dashboard counts, cross-tenant CRUD denial, "
            "foreign-evaluator redaction, hierarchy-corrupt script rejection, "
            "and zero unauthorized private-storage reads."
        )
    finally:
        client.close()
        if previous_override is None:
            api_module.app.dependency_overrides.pop(get_db, None)
        else:
            api_module.app.dependency_overrides[get_db] = previous_override

        with FixtureSessionLocal() as db:
            evaluation_ids = fixture_ids["evaluations"]
            script_ids = fixture_ids["scripts"]
            subject_ids = fixture_ids["subjects"]
            exam_ids = fixture_ids["exams"]
            user_ids = fixture_ids["users"]
            institution_ids = fixture_ids["institutions"]
            if evaluation_ids:
                db.query(Evaluation).filter(Evaluation.id.in_(evaluation_ids)).delete(
                    synchronize_session=False
                )
            if script_ids:
                db.query(Allocation).filter(Allocation.script_id.in_(script_ids)).delete(
                    synchronize_session=False
                )
                db.query(EvaluationScript).filter(EvaluationScript.id.in_(script_ids)).delete(
                    synchronize_session=False
                )
            if subject_ids:
                db.query(Question).filter(Question.subject_id.in_(subject_ids)).delete(
                    synchronize_session=False
                )
                db.query(Subject).filter(Subject.id.in_(subject_ids)).delete(
                    synchronize_session=False
                )
            if exam_ids:
                db.query(Examination).filter(Examination.id.in_(exam_ids)).delete(
                    synchronize_session=False
                )
            if institution_ids:
                db.query(AuditEvent).filter(
                    AuditEvent.institution_id.in_(institution_ids)
                ).delete(synchronize_session=False)
            if user_ids:
                db.query(UserProfile).filter(UserProfile.user_id.in_(user_ids)).delete(
                    synchronize_session=False
                )
                db.query(User).filter(User.id.in_(user_ids)).delete(
                    synchronize_session=False
                )
            if institution_ids:
                db.query(Institution).filter(Institution.id.in_(institution_ids)).delete(
                    synchronize_session=False
                )
            db.commit()

        api_module.engine.dispose()
        fixture_engine.dispose()


if __name__ == "__main__":
    main()
