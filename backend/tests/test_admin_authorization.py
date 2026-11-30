import hashlib
import io
import json
import unittest
import uuid
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from pypdf import PdfWriter

from fastapi.testclient import TestClient
from fastapi import HTTPException
from jose import jwt
from sqlalchemy import create_engine, text
from sqlalchemy.dialects import postgresql
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.config import settings
from app.db import Base, get_db
from app.main import app, assigned_script, claim_otp_attempt, get_allocations_for_update, get_evaluation_for_update, get_otp_request_user_for_update, get_user_for_update, otp_digest
from app.models import (Allocation, AuditEvent, Candidate, Evaluation, EvaluationScript, Examination, IdentityMapping, Institution, OTPChallenge, Question, QuestionMark, Role, Status, Subject, User, UserProfile)
from app.security import create_token, mask_email_address


class AdminAuthorizationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.engine = create_engine(
            "sqlite+pysqlite://",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )
        Base.metadata.create_all(bind=cls.engine)
        cls.SessionLocal = sessionmaker(
            bind=cls.engine, autoflush=False, autocommit=False
        )

        with cls.SessionLocal() as db:
            institution = Institution(name="SDVS Test Institution A", code="TEST-A")
            other_institution = Institution(name="SDVS Test Institution B", code="TEST-B")
            db.add_all([institution, other_institution])
            db.flush()

            master = User(
                institution_id=institution.id,
                username="master-a@example.test",
                password_hash="not-used-by-this-test",
                role=Role.SUPER_ADMIN,
            )
            evaluator = User(
                institution_id=institution.id,
                username="evaluator-a@example.test",
                password_hash="not-used-by-this-test",
                role=Role.EVALUATOR,
            )
            inactive_master = User(
                institution_id=institution.id,
                username="inactive-master@example.test",
                password_hash="not-used-by-this-test",
                role=Role.SUPER_ADMIN,
                active=False,
            )
            other_master = User(
                institution_id=other_institution.id,
                username="master-b@example.test",
                password_hash="not-used-by-this-test",
                role=Role.SUPER_ADMIN,
            )
            exam_controller = User(
                institution_id=institution.id,
                username="exam-controller@example.test",
                password_hash="not-used-by-this-test",
                role=Role.EXAM_CONTROLLER,
            )
            db.add_all([master, evaluator, inactive_master, other_master, exam_controller])
            db.flush()

            db.add_all([
                UserProfile(
                    user_id=master.id,
                    full_name="Fictional Master A",
                    email="master-a@example.test",
                    phone="+919000000001",
                ),
                UserProfile(
                    user_id=evaluator.id,
                    full_name="Fictional Evaluator A",
                    email="evaluator-a@example.test",
                    phone="+919000000002",
                ),
                UserProfile(
                    user_id=inactive_master.id,
                    full_name="Inactive Master A",
                    email="inactive-master@example.test",
                    phone="+919000000003",
                ),
                UserProfile(
                    user_id=other_master.id,
                    full_name="Fictional Master B",
                    email="master-b@example.test",
                    phone="+919000000004",
                ),
                UserProfile(
                    user_id=exam_controller.id,
                    full_name="Fictional Exam Controller",
                    email="exam-controller@example.test",
                    phone="+919000000005",
                ),
            ])
            db.commit()

            cls.master_id = master.id
            cls.evaluator_id = evaluator.id
            cls.inactive_master_id = inactive_master.id
            cls.other_master_id = other_master.id
            cls.exam_controller_id = exam_controller.id
            cls.institution_id = institution.id
            cls.master_token = create_token(master)
            cls.evaluator_token = create_token(evaluator)
            cls.inactive_token = create_token(inactive_master)
            cls.exam_controller_token = create_token(exam_controller)

        def override_get_db():
            with cls.SessionLocal() as db:
                yield db

        app.dependency_overrides[get_db] = override_get_db
        # Deliberately do not enter TestClient as a context manager: the app's
        # production startup hook must not create or touch a real local database.
        cls.client = TestClient(app)

    @classmethod
    def tearDownClass(cls):
        cls.client.close()
        app.dependency_overrides.pop(get_db, None)
        Base.metadata.drop_all(bind=cls.engine)
        cls.engine.dispose()

    def setUp(self):
        # OTP tests share one in-memory database; clear prior challenges so
        # each test exercises only the challenge it creates.
        with self.SessionLocal() as db:
            db.query(OTPChallenge).delete(synchronize_session=False)
            db.commit()

    def test_email_masking_handles_short_local_parts_without_exposing_separator(self):
        self.assertEqual(mask_email_address("a@example.test"), "a***@example.test")
        self.assertEqual(mask_email_address("ab@example.test"), "ab***@example.test")
        self.assertEqual(mask_email_address("alice@example.test"), "al***@example.test")
        self.assertEqual(mask_email_address("not-an-email"), "***")

    def test_admin_user_list_requires_authentication(self):
        response = self.client.get("/admin/users")
        self.assertEqual(response.status_code, 401)
        self.assertEqual(response.headers.get("www-authenticate"), "Bearer")

    def test_openapi_documents_bearer_jwt_without_password_token_endpoint(self):
        schema = self.client.get("/openapi.json").json()
        security_schemes = schema["components"]["securitySchemes"]
        bearer = security_schemes["HTTPBearer"]
        self.assertEqual(bearer["type"], "http")
        self.assertEqual(bearer["scheme"], "bearer")
        self.assertNotIn("flows", bearer)
        self.assertNotIn("tokenUrl", json.dumps(security_schemes))

    def test_password_only_login_returns_gone_without_issuing_a_token(self):
        response = self.client.post(
            "/auth/login",
            json={
                "username": "evaluator-a@example.test",
                "password": "not-a-valid-credential",
            },
        )
        self.assertEqual(response.status_code, 410, response.text)
        self.assertEqual(
            response.json()["detail"],
            "Password-only login is disabled. Use email and mobile OTP verification.",
        )
        self.assertNotIn("access_token", response.json())

    def test_evaluator_cannot_access_master_admin_user_list(self):
        response = self.client.get(
            "/admin/users",
            headers={"Authorization": f"Bearer {self.evaluator_token}"},
        )
        self.assertEqual(response.status_code, 403)

    def test_admin_user_list_is_paginated_searchable_and_institution_scoped(self):
        suffix = uuid.uuid4().hex[:8]
        user_ids = []
        other_user_id = None
        headers = {"Authorization": f"Bearer {self.master_token}"}
        try:
            with self.SessionLocal() as db:
                other_institution_id = db.get(User, self.other_master_id).institution_id
                for index in range(2):
                    email = f"sdvs-user-page-{suffix}-{index}@example.test"
                    account = User(
                        institution_id=self.institution_id,
                        username=email,
                        password_hash="not-used-by-this-test",
                        role=Role.EVALUATOR,
                        active=index == 0,
                    )
                    db.add(account)
                    db.flush()
                    user_ids.append(account.id)
                    db.add(UserProfile(
                        user_id=account.id,
                        full_name=f"SDVS User Page {suffix} {index}",
                        email=email,
                        phone=f"+9198{suffix}{index}",
                    ))
                outside = User(
                    institution_id=other_institution_id,
                    username=f"sdvs-user-page-{suffix}-outside@example.test",
                    password_hash="not-used-by-this-test",
                    role=Role.EVALUATOR,
                )
                db.add(outside)
                db.flush()
                other_user_id = outside.id
                db.add(UserProfile(
                    user_id=outside.id,
                    full_name=f"SDVS User Page {suffix} Outside",
                    email=outside.username,
                    phone=f"+9197{suffix}99",
                ))
                db.commit()

            first = self.client.get(
                "/admin/users",
                params={"search": f"SDVS User Page {suffix}", "limit": 1},
                headers=headers,
            )
            self.assertEqual(first.status_code, 200, first.text)
            first_page = first.json()
            self.assertEqual(first_page["total"], 2)
            self.assertEqual(len(first_page["items"]), 1)
            self.assertTrue(first_page["has_more"])
            self.assertEqual(first_page["limit"], 1)
            self.assertEqual(first_page["offset"], 0)

            second = self.client.get(
                "/admin/users",
                params={"search": f"SDVS User Page {suffix}", "limit": 1, "offset": 1},
                headers=headers,
            )
            self.assertEqual(second.status_code, 200, second.text)
            second_page = second.json()
            self.assertEqual(second_page["total"], 2)
            self.assertEqual(len(second_page["items"]), 1)
            self.assertFalse(second_page["has_more"])
            returned_ids = {item["id"] for item in first_page["items"] + second_page["items"]}
            self.assertEqual(returned_ids, set(user_ids))
            self.assertNotIn(other_user_id, returned_ids)

            active_evaluators = self.client.get(
                "/admin/users",
                params={
                    "search": f"SDVS User Page {suffix}",
                    "role": "EVALUATOR",
                    "active": "true",
                    "limit": 10,
                },
                headers=headers,
            )
            self.assertEqual(active_evaluators.status_code, 200, active_evaluators.text)
            filtered_page = active_evaluators.json()
            self.assertEqual(filtered_page["total"], 1)
            self.assertEqual(filtered_page["items"][0]["id"], user_ids[0])
            self.assertTrue(filtered_page["items"][0]["active"])

            invalid_role = self.client.get(
                "/admin/users",
                params={"role": "ROOT"},
                headers=headers,
            )
            self.assertEqual(invalid_role.status_code, 422)
        finally:
            with self.SessionLocal() as db:
                cleanup_ids = user_ids + ([other_user_id] if other_user_id else [])
                if cleanup_ids:
                    db.query(UserProfile).filter(UserProfile.user_id.in_(cleanup_ids)).delete(
                        synchronize_session=False
                    )
                    db.query(User).filter(User.id.in_(cleanup_ids)).delete(
                        synchronize_session=False
                    )
                    db.commit()

    def test_admin_script_list_is_paginated_searchable_anonymous_and_institution_scoped(self):
        fixture = self._create_evaluation_assignment()
        suffix = uuid.uuid4().hex[:8]
        candidate_name = f"Sensitive Candidate {suffix}"
        register_number = f"PRIVATE-{suffix}"
        candidate_id = other_script_id = second_script_id = None
        try:
            with self.SessionLocal() as db:
                script = db.get(EvaluationScript, fixture["script_id"])
                script.anonymous_code = f"SDVS-PAGE-{suffix}-A"
                candidate = Candidate(
                    institution_id=self.institution_id,
                    register_number=register_number,
                    full_name=candidate_name,
                )
                db.add(candidate)
                db.flush()
                candidate_id = candidate.id
                db.add(IdentityMapping(candidate_id=candidate.id, script_id=script.id))

                second_script = EvaluationScript(
                    institution_id=self.institution_id,
                    subject_id=script.subject_id,
                    anonymous_code=f"SDVS-PAGE-{suffix}-B",
                    object_key=f"unused-page-{suffix}.pdf",
                    pdf_sha256="0" * 64,
                    page_count=1,
                )
                db.add(second_script)
                db.flush()
                second_script_id = second_script.id

                other_institution_id = db.get(User, self.other_master_id).institution_id
                other_exam = Examination(
                    institution_id=other_institution_id,
                    name=f"Other institution {suffix}",
                    academic_year="2026-27",
                )
                db.add(other_exam)
                db.flush()
                other_subject = Subject(
                    examination_id=other_exam.id,
                    code=f"OTHER-{suffix}",
                    name="Other institution subject",
                    max_marks=10,
                )
                db.add(other_subject)
                db.flush()
                other_script = EvaluationScript(
                    institution_id=other_institution_id,
                    subject_id=other_subject.id,
                    anonymous_code=f"SDVS-OTHER-{suffix}",
                    object_key="other-institution.pdf",
                    pdf_sha256="0" * 64,
                    page_count=1,
                )
                db.add(other_script)
                db.flush()
                other_script_id = other_script.id
                db.commit()

            headers = {"Authorization": f"Bearer {self.master_token}"}
            all_response = self.client.get(
                "/admin/scripts?limit=100&offset=0",
                headers=headers,
            )
            self.assertEqual(all_response.status_code, 200, all_response.text)
            all_payload = all_response.json()
            all_items = all_payload["items"]
            own_script = next(
                item for item in all_items if item["script_id"] == fixture["script_id"]
            )
            self.assertNotIn(other_script_id, {item["script_id"] for item in all_items})
            self.assertEqual(all_payload["total"], len(all_items))
            self.assertTrue(own_script["anonymous_code"].startswith("SDVS-PAGE-"))
            self.assertEqual(len(own_script["allocations"]), 1)
            self.assertEqual(own_script["allocations"][0]["evaluator_id"], self.evaluator_id)
            self.assertEqual(
                own_script["allocations"][0]["evaluator_name"],
                "Fictional Evaluator A",
            )
            self.assertNotIn(candidate_name, all_response.text)
            self.assertNotIn(register_number, all_response.text)
            self.assertNotIn("candidate_id", own_script)
            self.assertNotIn("register_number", own_script)

            unique_search = f"search={suffix}"
            first_page = self.client.get(
                f"/admin/scripts?limit=1&offset=0&{unique_search}",
                headers=headers,
            )
            second_page = self.client.get(
                f"/admin/scripts?limit=1&offset=1&{unique_search}",
                headers=headers,
            )
            self.assertEqual(first_page.status_code, 200, first_page.text)
            self.assertEqual(second_page.status_code, 200, second_page.text)
            self.assertEqual(first_page.json()["total"], 2)
            self.assertEqual(second_page.json()["total"], 2)
            self.assertEqual(len(first_page.json()["items"]), 1)
            self.assertEqual(len(second_page.json()["items"]), 1)
            self.assertTrue(first_page.json()["has_more"])
            self.assertFalse(second_page.json()["has_more"])
            self.assertEqual(
                {
                    first_page.json()["items"][0]["script_id"],
                    second_page.json()["items"][0]["script_id"],
                },
                {fixture["script_id"], second_script_id},
            )

            evaluator_search = self.client.get(
                "/admin/scripts?limit=100&search=Fictional%20Evaluator%20A",
                headers=headers,
            )
            self.assertEqual(evaluator_search.status_code, 200, evaluator_search.text)
            evaluator_items = evaluator_search.json()["items"]
            self.assertIn(fixture["script_id"], {item["script_id"] for item in evaluator_items})
            self.assertTrue(all(item["allocations"] for item in evaluator_items))

            candidate_search = self.client.get(
                f"/admin/scripts?limit=100&search={candidate_name.replace(' ', '%20')}",
                headers=headers,
            )
            self.assertEqual(candidate_search.status_code, 200, candidate_search.text)
            self.assertEqual(candidate_search.json()["total"], 0)

            invalid_limit = self.client.get(
                "/admin/scripts?limit=101",
                headers=headers,
            )
            self.assertEqual(invalid_limit.status_code, 422)

            for token in (self.evaluator_token, self.exam_controller_token):
                denied = self.client.get(
                    "/admin/scripts",
                    headers={"Authorization": f"Bearer {token}"},
                )
                self.assertEqual(denied.status_code, 403)
        finally:
            with self.SessionLocal() as db:
                script_ids = [fixture["script_id"]]
                if second_script_id:
                    script_ids.append(second_script_id)
                if other_script_id:
                    script_ids.append(other_script_id)
                subject_ids = {
                    db.get(EvaluationScript, script_id).subject_id
                    for script_id in script_ids
                    if db.get(EvaluationScript, script_id) is not None
                }
                exam_ids = {
                    db.get(Subject, subject_id).examination_id
                    for subject_id in subject_ids
                    if db.get(Subject, subject_id) is not None
                }
                db.query(IdentityMapping).filter(
                    IdentityMapping.script_id.in_(script_ids)
                ).delete(synchronize_session=False)
                if candidate_id:
                    db.query(Candidate).filter_by(id=candidate_id).delete(
                        synchronize_session=False
                    )
                db.query(QuestionMark).filter_by(
                    evaluation_id=fixture["evaluation_id"]
                ).delete(synchronize_session=False)
                db.query(Evaluation).filter_by(
                    id=fixture["evaluation_id"]
                ).delete(synchronize_session=False)
                db.query(Allocation).filter(
                    Allocation.script_id.in_(script_ids)
                ).delete(synchronize_session=False)
                db.query(EvaluationScript).filter(
                    EvaluationScript.id.in_(script_ids)
                ).delete(synchronize_session=False)
                if subject_ids:
                    db.query(Question).filter(
                        Question.subject_id.in_(subject_ids)
                    ).delete(synchronize_session=False)
                    db.query(Subject).filter(
                        Subject.id.in_(subject_ids)
                    ).delete(synchronize_session=False)
                if exam_ids:
                    db.query(Examination).filter(
                        Examination.id.in_(exam_ids)
                    ).delete(synchronize_session=False)
                db.commit()

    def test_evaluator_creation_creates_otp_ready_profile_for_exam_controller(self):
        suffix = str(uuid.uuid4().int % 100000000).zfill(8)
        email = f"evaluator-{suffix}@example.test"
        phone = f"+9198{suffix}"
        response = self.client.post(
            "/users/evaluators",
            json={
                "full_name": "Fictional OTP Evaluator",
                "email": email,
                "phone": phone,
            },
            headers={"Authorization": f"Bearer {self.exam_controller_token}"},
        )
        self.assertEqual(response.status_code, 200, response.text)
        payload = response.json()
        self.assertEqual(payload["email"], email)
        self.assertEqual(payload["phone"], phone)
        self.assertEqual(payload["role"], "EVALUATOR")
        self.assertNotIn("password", payload)
        self.assertNotIn("password_hash", payload)

        with self.SessionLocal() as db:
            account = db.query(User).filter_by(
                institution_id=self.institution_id, username=email
            ).one()
            profile = db.query(UserProfile).filter_by(user_id=account.id).one()
            self.assertEqual(account.role, Role.EVALUATOR)
            self.assertTrue(account.active)
            self.assertEqual(profile.full_name, "Fictional OTP Evaluator")
            self.assertEqual(profile.email, email)
            self.assertEqual(profile.phone, phone)
            self.assertFalse(profile.email_verified)
            self.assertFalse(profile.phone_verified)
            event = db.query(AuditEvent).filter_by(
                action="EVALUATOR_CREATED", entity_id=account.id
            ).one()
            self.assertEqual(json.loads(event.detail), {
                "email": email, "role": "EVALUATOR"
            })

        # Keep the shared class-level fixture isolated for later authorization tests.
        with self.SessionLocal() as db:
            db.query(AuditEvent).filter_by(
                action="EVALUATOR_CREATED", entity_id=payload["id"]
            ).delete(synchronize_session=False)
            db.query(UserProfile).filter_by(
                user_id=payload["id"]
            ).delete(synchronize_session=False)
            db.query(User).filter_by(id=payload["id"]).delete(synchronize_session=False)
            db.commit()

    def test_provisioned_evaluator_completes_two_channel_otp_and_accesses_assigned_script(self):
        suffix = str(uuid.uuid4().int % 100000000).zfill(8)
        email = f"otp-e2e-{suffix}@example.test"
        phone = f"+9198{suffix}"
        evaluator_id = None
        fixture = None

        try:
            provisioned = self.client.post(
                "/users/evaluators",
                json={
                    "full_name": "Fictional OTP End-to-End Evaluator",
                    "email": email,
                    "phone": phone,
                },
                headers={"Authorization": f"Bearer {self.master_token}"},
            )
            self.assertEqual(provisioned.status_code, 200, provisioned.text)
            account = provisioned.json()
            evaluator_id = account["id"]
            self.assertEqual(account["role"], "EVALUATOR")
            self.assertNotIn("password", account)
            self.assertNotIn("password_hash", account)

            fixture = self._create_evaluation_assignment(evaluator_id=evaluator_id)
            delivered = {}

            with (
                patch(
                    "app.main.send_email_otp",
                    side_effect=lambda destination, code: delivered.__setitem__(
                        "email", (destination, code)
                    ),
                ),
                patch(
                    "app.main.send_sms_otp",
                    side_effect=lambda destination, code: delivered.__setitem__(
                        "phone", (destination, code)
                    ),
                ),
                patch("app.main.secrets.randbelow", side_effect=[123456, 654321]),
            ):
                requested = self.client.post(
                    "/auth/request-otp",
                    json={"email": email},
                )

            self.assertEqual(requested.status_code, 200, requested.text)
            self.assertEqual(
                delivered,
                {
                    "email": (email, "123456"),
                    "phone": (phone, "654321"),
                },
            )
            self.assertEqual(requested.json()["email_masked"], "ot***@example.test")
            self.assertTrue(requested.json()["phone_masked"].endswith(phone[-4:]))

            email_verified = self.client.post(
                "/auth/verify-otp",
                json={"email": email, "channel": "email", "code": "123456"},
            )
            self.assertEqual(email_verified.status_code, 200, email_verified.text)
            self.assertTrue(email_verified.json()["verified"])
            self.assertFalse(email_verified.json()["both_channels_verified"])
            self.assertNotIn("access_token", email_verified.json())

            phone_verified = self.client.post(
                "/auth/verify-otp",
                json={"email": email, "channel": "phone", "code": "654321"},
            )
            self.assertEqual(phone_verified.status_code, 200, phone_verified.text)
            session = phone_verified.json()
            self.assertTrue(session["both_channels_verified"])
            self.assertEqual(session["token_type"], "bearer")
            self.assertEqual(session["user"]["role"], "EVALUATOR")
            token = session["access_token"]
            self.assertTrue(token)

            evaluator_headers = {"Authorization": f"Bearer {token}"}
            scripts = self.client.get(
                "/evaluator/scripts",
                headers=evaluator_headers,
            )
            self.assertEqual(scripts.status_code, 200, scripts.text)
            self.assertEqual(
                [item["script_id"] for item in scripts.json()],
                [fixture["script_id"]],
            )
            self.assertNotIn(email, scripts.text)
            self.assertNotIn(phone, scripts.text)

            questions = self.client.get(
                f"/evaluator/scripts/{fixture['script_id']}/questions",
                headers=evaluator_headers,
            )
            self.assertEqual(questions.status_code, 200, questions.text)
            self.assertEqual(len(questions.json()), 1)
            self.assertEqual(questions.json()[0]["question_number"], "1")

            evaluation = self.client.get(
                f"/evaluator/scripts/{fixture['script_id']}/evaluation",
                headers=evaluator_headers,
            )
            self.assertEqual(evaluation.status_code, 200, evaluation.text)
            self.assertEqual(evaluation.json()["status"], "DRAFT")
            self.assertEqual(len(evaluation.json()["marks"]), 1)

            # Exercise the complete draft lifecycle through the authenticated API.
            # Clearing all marks must make submission fail with an explicit missing
            # question list rather than silently submitting an incomplete valuation.
            empty_draft = self.client.post(
                "/evaluations",
                json={"script_id": fixture["script_id"], "marks": []},
                headers=evaluator_headers,
            )
            self.assertEqual(empty_draft.status_code, 200, empty_draft.text)
            evaluation_id = empty_draft.json()["evaluation_id"]
            self.assertEqual(evaluation_id, fixture["evaluation_id"])
            self.assertEqual(float(empty_draft.json()["draft_total"]), 0.0)

            incomplete_submission = self.client.post(
                f"/evaluations/{evaluation_id}/submit",
                headers=evaluator_headers,
            )
            self.assertEqual(incomplete_submission.status_code, 422)
            self.assertEqual(
                incomplete_submission.json()["detail"],
                {
                    "message": "Evaluate every question before submission",
                    "missing": ["1"],
                },
            )

            first_save = self.client.post(
                "/evaluations",
                json={
                    "script_id": fixture["script_id"],
                    "marks": [{
                        "question_id": fixture["question_id"],
                        "marks": 6,
                        "remark": "Initial draft remark",
                        "private_note": "Initial internal note",
                    }],
                },
                headers=evaluator_headers,
            )
            self.assertEqual(first_save.status_code, 200, first_save.text)
            self.assertEqual(first_save.json()["evaluation_id"], evaluation_id)
            self.assertEqual(float(first_save.json()["draft_total"]), 6.0)

            with self.SessionLocal() as db:
                first_mark = db.query(QuestionMark).filter_by(
                    evaluation_id=evaluation_id
                ).one()
                first_mark_id = first_mark.id

            # Saving the same question again must update the existing row rather
            # than insert a duplicate question mark.
            second_save = self.client.post(
                "/evaluations",
                json={
                    "script_id": fixture["script_id"],
                    "marks": [{
                        "question_id": fixture["question_id"],
                        "marks": 7,
                        "remark": "Reviewed draft remark",
                        "private_note": "Reviewed internal note",
                    }],
                },
                headers=evaluator_headers,
            )
            self.assertEqual(second_save.status_code, 200, second_save.text)
            self.assertEqual(second_save.json()["evaluation_id"], evaluation_id)
            self.assertEqual(float(second_save.json()["draft_total"]), 7.0)

            with self.SessionLocal() as db:
                updated_marks = db.query(QuestionMark).filter_by(
                    evaluation_id=evaluation_id
                ).all()
                self.assertEqual(len(updated_marks), 1)
                self.assertEqual(updated_marks[0].id, first_mark_id)
                self.assertEqual(float(updated_marks[0].marks), 7.0)
                self.assertEqual(updated_marks[0].remark, "Reviewed draft remark")
                self.assertEqual(updated_marks[0].private_note, "Reviewed internal note")

            invalid_save = self.client.post(
                "/evaluations",
                json={
                    "script_id": fixture["script_id"],
                    "marks": [{
                        "question_id": fixture["question_id"],
                        "marks": 11,
                    }],
                },
                headers=evaluator_headers,
            )
            self.assertEqual(invalid_save.status_code, 422, invalid_save.text)
            unchanged_draft = self.client.get(
                f"/evaluator/scripts/{fixture['script_id']}/evaluation",
                headers=evaluator_headers,
            )
            self.assertEqual(unchanged_draft.status_code, 200, unchanged_draft.text)
            self.assertEqual(unchanged_draft.json()["status"], "DRAFT")
            self.assertEqual(float(unchanged_draft.json()["marks"][0]["marks"]), 7.0)

            submitted = self.client.post(
                f"/evaluations/{evaluation_id}/submit",
                headers=evaluator_headers,
            )
            self.assertEqual(submitted.status_code, 200, submitted.text)
            submitted_payload = submitted.json()
            self.assertEqual(submitted_payload["status"], "SUBMITTED")
            self.assertEqual(float(submitted_payload["total_marks"]), 7.0)
            self.assertRegex(
                submitted_payload["content_sha256"],
                r"^[0-9a-f]{64}$",
            )

            locked_save = self.client.post(
                "/evaluations",
                json={
                    "script_id": fixture["script_id"],
                    "marks": [{
                        "question_id": fixture["question_id"],
                        "marks": 1,
                    }],
                },
                headers=evaluator_headers,
            )
            self.assertEqual(locked_save.status_code, 409)
            self.assertEqual(
                locked_save.json()["detail"],
                "Submitted evaluation is locked",
            )

            duplicate_submission = self.client.post(
                f"/evaluations/{evaluation_id}/submit",
                headers=evaluator_headers,
            )
            self.assertEqual(duplicate_submission.status_code, 409)
            self.assertEqual(
                duplicate_submission.json()["detail"],
                "Already submitted",
            )

            final_evaluation = self.client.get(
                f"/evaluator/scripts/{fixture['script_id']}/evaluation",
                headers=evaluator_headers,
            )
            self.assertEqual(final_evaluation.status_code, 200, final_evaluation.text)
            self.assertEqual(final_evaluation.json()["status"], "SUBMITTED")
            self.assertEqual(float(final_evaluation.json()["total_marks"]), 7.0)
            self.assertEqual(float(final_evaluation.json()["marks"][0]["marks"]), 7.0)

            with self.SessionLocal() as db:
                persisted = db.get(Evaluation, evaluation_id)
                persisted_mark = db.query(QuestionMark).filter_by(
                    evaluation_id=evaluation_id
                ).one()
                submitted_script = db.get(EvaluationScript, fixture["script_id"])
                self.assertEqual(persisted.status, Status.SUBMITTED)
                self.assertIsNotNone(persisted.submitted_at)
                self.assertEqual(
                    persisted.content_hash,
                    submitted_payload["content_sha256"],
                )
                self.assertEqual(float(persisted.total_marks), 7.0)
                self.assertEqual(persisted_mark.id, first_mark_id)
                self.assertEqual(float(persisted_mark.marks), 7.0)
                self.assertEqual(submitted_script.status, "SUBMITTED")

            self.assertEqual(
                self.client.get(
                    "/admin/dashboard",
                    headers=evaluator_headers,
                ).status_code,
                403,
            )
            self.assertEqual(
                self.client.get(
                    "/admin/users",
                    headers=evaluator_headers,
                ).status_code,
                403,
            )
        finally:
            if evaluator_id:
                with self.SessionLocal() as db:
                    db.query(OTPChallenge).filter_by(
                        user_id=evaluator_id
                    ).delete(synchronize_session=False)
                    db.query(AuditEvent).filter_by(
                        entity_id=evaluator_id
                    ).delete(synchronize_session=False)
                    if fixture:
                        db.query(AuditEvent).filter_by(
                            entity_id=fixture["evaluation_id"]
                        ).delete(synchronize_session=False)
                        db.query(QuestionMark).filter_by(
                            evaluation_id=fixture["evaluation_id"]
                        ).delete(synchronize_session=False)
                        db.query(Evaluation).filter_by(
                            id=fixture["evaluation_id"]
                        ).delete(synchronize_session=False)
                        db.query(Allocation).filter_by(
                            id=fixture["allocation_id"]
                        ).delete(synchronize_session=False)
                        script = db.get(EvaluationScript, fixture["script_id"])
                        subject_id = script.subject_id if script else None
                        db.query(EvaluationScript).filter_by(
                            id=fixture["script_id"]
                        ).delete(synchronize_session=False)
                        if subject_id:
                            subject = db.get(Subject, subject_id)
                            examination_id = subject.examination_id if subject else None
                            db.query(Question).filter_by(
                                subject_id=subject_id
                            ).delete(synchronize_session=False)
                            db.query(Subject).filter_by(
                                id=subject_id
                            ).delete(synchronize_session=False)
                            if examination_id:
                                db.query(Examination).filter_by(
                                    id=examination_id
                                ).delete(synchronize_session=False)
                    db.query(UserProfile).filter_by(
                        user_id=evaluator_id
                    ).delete(synchronize_session=False)
                    db.query(User).filter_by(
                        id=evaluator_id
                    ).delete(synchronize_session=False)
                    db.commit()

    def test_full_synthetic_examination_upload_assignment_and_submission_lifecycle(self):
        suffix = uuid.uuid4().hex[:8]
        exam_id = subject_id = question_id = script_id = allocation_id = evaluation_id = None
        stored_objects = {}
        candidate_name = f"Synthetic Candidate {suffix}"
        register_number = f"SYNTH-{suffix}"
        evaluator_email = "evaluator-a@example.test"
        evaluator_phone = "+919000000002"
        admin_headers = {"Authorization": f"Bearer {self.master_token}"}

        try:
            exam_response = self.client.post(
                "/examinations",
                json={
                    "name": f"Synthetic Lifecycle Examination {suffix}",
                    "academic_year": "2026-27",
                },
                headers=admin_headers,
            )
            self.assertEqual(exam_response.status_code, 200, exam_response.text)
            exam_id = exam_response.json()["id"]

            subject_response = self.client.post(
                f"/examinations/{exam_id}/subjects",
                json={
                    "code": f"SYN-{suffix}",
                    "name": "Synthetic Lifecycle Subject",
                    "max_marks": 10,
                },
                headers=admin_headers,
            )
            self.assertEqual(subject_response.status_code, 200, subject_response.text)
            subject_id = subject_response.json()["id"]

            question_response = self.client.post(
                f"/subjects/{subject_id}/questions",
                json={
                    "question_number": "1",
                    "max_marks": 10,
                    "rubric": "Synthetic rubric; award marks for the stated method.",
                },
                headers=admin_headers,
            )
            self.assertEqual(question_response.status_code, 200, question_response.text)
            question_id = question_response.json()["id"]

            writer = PdfWriter()
            writer.add_blank_page(width=72, height=72)
            source_pdf = io.BytesIO()
            writer.write(source_pdf)
            raw_pdf = source_pdf.getvalue()
            self.assertTrue(raw_pdf.startswith(b"%PDF-"))

            def store_private_object(key, content, content_type="application/pdf"):
                self.assertEqual(content_type, "application/pdf")
                stored_objects[key] = content

            with patch("app.main.put_object", side_effect=store_private_object):
                upload_response = self.client.post(
                    "/scripts/upload",
                    data={
                        "subject_id": subject_id,
                        "candidate_name": candidate_name,
                        "register_number": register_number,
                    },
                    files={
                        "file": (
                            "synthetic-anonymous-answer.pdf",
                            raw_pdf,
                            "application/pdf",
                        )
                    },
                    headers=admin_headers,
                )
            self.assertEqual(upload_response.status_code, 200, upload_response.text)
            upload_payload = upload_response.json()
            self.assertEqual(
                set(upload_payload),
                {"script_id", "anonymous_code", "page_count", "sha256"},
            )
            script_id = upload_payload["script_id"]
            self.assertTrue(upload_payload["anonymous_code"].startswith("SDVS-"))
            self.assertEqual(upload_payload["page_count"], 1)
            self.assertRegex(upload_payload["sha256"], r"^[0-9a-f]{64}$")
            self.assertNotIn(candidate_name, upload_response.text)
            self.assertNotIn(register_number, upload_response.text)
            self.assertEqual(len(stored_objects), 1)

            with self.SessionLocal() as db:
                script = db.get(EvaluationScript, script_id)
                self.assertIsNotNone(script)
                self.assertEqual(script.pdf_sha256, upload_payload["sha256"])
                self.assertEqual(
                    hashlib.sha256(stored_objects[script.object_key]).hexdigest(),
                    script.pdf_sha256,
                )
                mapping = db.query(IdentityMapping).filter_by(script_id=script_id).one()
                candidate = db.get(Candidate, mapping.candidate_id)
                self.assertEqual(candidate.full_name, candidate_name)
                self.assertEqual(candidate.register_number, register_number)

            admin_script_list = self.client.get(
                "/admin/scripts",
                params={"search": upload_payload["anonymous_code"]},
                headers=admin_headers,
            )
            self.assertEqual(admin_script_list.status_code, 200, admin_script_list.text)
            self.assertEqual(admin_script_list.json()["total"], 1)
            self.assertNotIn(candidate_name, admin_script_list.text)
            self.assertNotIn(register_number, admin_script_list.text)

            evaluator_headers_before_assignment = {
                "Authorization": f"Bearer {self.evaluator_token}"
            }
            unassigned_pdf = self.client.get(
                f"/evaluator/scripts/{script_id}/pdf",
                headers=evaluator_headers_before_assignment,
            )
            self.assertEqual(unassigned_pdf.status_code, 404)

            allocation_response = self.client.post(
                "/allocations",
                json={"script_id": script_id, "evaluator_id": self.evaluator_id},
                headers=admin_headers,
            )
            self.assertEqual(allocation_response.status_code, 200, allocation_response.text)
            allocation_id = allocation_response.json()["allocation_id"]

            delivered = {}
            with (
                patch(
                    "app.main.send_email_otp",
                    side_effect=lambda destination, code: delivered.__setitem__(
                        "email", (destination, code)
                    ),
                ),
                patch(
                    "app.main.send_sms_otp",
                    side_effect=lambda destination, code: delivered.__setitem__(
                        "phone", (destination, code)
                    ),
                ),
                patch("app.main.secrets.randbelow", side_effect=[135790, 246801]),
            ):
                requested = self.client.post(
                    "/auth/request-otp",
                    json={"email": evaluator_email},
                )
            self.assertEqual(requested.status_code, 200, requested.text)
            self.assertEqual(
                delivered,
                {
                    "email": (evaluator_email, "135790"),
                    "phone": (evaluator_phone, "246801"),
                },
            )

            email_verified = self.client.post(
                "/auth/verify-otp",
                json={
                    "email": evaluator_email,
                    "channel": "email",
                    "code": "135790",
                },
            )
            self.assertEqual(email_verified.status_code, 200, email_verified.text)
            self.assertFalse(email_verified.json()["both_channels_verified"])
            self.assertNotIn("access_token", email_verified.json())

            phone_verified = self.client.post(
                "/auth/verify-otp",
                json={
                    "email": evaluator_email,
                    "channel": "phone",
                    "code": "246801",
                },
            )
            self.assertEqual(phone_verified.status_code, 200, phone_verified.text)
            session = phone_verified.json()
            self.assertTrue(session["both_channels_verified"])
            self.assertEqual(session["user"]["role"], "EVALUATOR")
            evaluator_headers = {
                "Authorization": f"Bearer {session['access_token']}"
            }

            assigned_scripts = self.client.get(
                "/evaluator/scripts",
                headers=evaluator_headers,
            )
            self.assertEqual(assigned_scripts.status_code, 200, assigned_scripts.text)
            self.assertIn(
                script_id,
                {item["script_id"] for item in assigned_scripts.json()},
            )
            self.assertNotIn(candidate_name, assigned_scripts.text)
            self.assertNotIn(register_number, assigned_scripts.text)

            with patch("app.main.get_object", return_value=b"tampered-pdf"):
                corrupted_pdf = self.client.get(
                    f"/evaluator/scripts/{script_id}/pdf",
                    headers=evaluator_headers,
                )
            self.assertEqual(corrupted_pdf.status_code, 503)
            self.assertEqual(
                corrupted_pdf.json()["detail"],
                "Stored PDF integrity check failed.",
            )

            with patch(
                "app.main.get_object",
                side_effect=lambda key: stored_objects[key],
            ):
                retrieved_pdf = self.client.get(
                    f"/evaluator/scripts/{script_id}/pdf",
                    headers=evaluator_headers,
                )
            self.assertEqual(retrieved_pdf.status_code, 200, retrieved_pdf.text)
            self.assertEqual(retrieved_pdf.headers["content-type"], "application/pdf")
            self.assertEqual(retrieved_pdf.headers["cache-control"], "no-store, private")
            self.assertEqual(
                hashlib.sha256(retrieved_pdf.content).hexdigest(),
                upload_payload["sha256"],
            )

            questions = self.client.get(
                f"/evaluator/scripts/{script_id}/questions",
                headers=evaluator_headers,
            )
            self.assertEqual(questions.status_code, 200, questions.text)
            self.assertEqual(len(questions.json()), 1)
            self.assertEqual(questions.json()[0]["id"], question_id)
            self.assertNotIn(candidate_name, questions.text)
            self.assertNotIn(register_number, questions.text)

            initial_evaluation = self.client.get(
                f"/evaluator/scripts/{script_id}/evaluation",
                headers=evaluator_headers,
            )
            self.assertEqual(initial_evaluation.status_code, 200, initial_evaluation.text)
            self.assertEqual(initial_evaluation.json()["status"], "DRAFT")
            self.assertIsNone(initial_evaluation.json()["id"])
            self.assertEqual(initial_evaluation.json()["marks"], [])

            saved = self.client.post(
                "/evaluations",
                json={
                    "script_id": script_id,
                    "marks": [{
                        "question_id": question_id,
                        "marks": 8.25,
                        "remark": "Synthetic valuation complete.",
                        "private_note": "Synthetic internal note.",
                    }],
                },
                headers=evaluator_headers,
            )
            self.assertEqual(saved.status_code, 200, saved.text)
            evaluation_id = saved.json()["evaluation_id"]
            self.assertEqual(float(saved.json()["draft_total"]), 8.25)

            submitted = self.client.post(
                f"/evaluations/{evaluation_id}/submit",
                headers=evaluator_headers,
            )
            self.assertEqual(submitted.status_code, 200, submitted.text)
            submitted_payload = submitted.json()
            self.assertEqual(submitted_payload["status"], "SUBMITTED")
            self.assertEqual(float(submitted_payload["total_marks"]), 8.25)
            self.assertRegex(
                submitted_payload["content_sha256"],
                r"^[0-9a-f]{64}$",
            )

            locked_save = self.client.post(
                "/evaluations",
                json={
                    "script_id": script_id,
                    "marks": [{"question_id": question_id, "marks": 1}],
                },
                headers=evaluator_headers,
            )
            self.assertEqual(locked_save.status_code, 409)
            repeated_submit = self.client.post(
                f"/evaluations/{evaluation_id}/submit",
                headers=evaluator_headers,
            )
            self.assertEqual(repeated_submit.status_code, 409)

            final_evaluation = self.client.get(
                f"/evaluator/scripts/{script_id}/evaluation",
                headers=evaluator_headers,
            )
            self.assertEqual(final_evaluation.status_code, 200, final_evaluation.text)
            self.assertEqual(final_evaluation.json()["status"], "SUBMITTED")
            self.assertEqual(float(final_evaluation.json()["total_marks"]), 8.25)
            self.assertEqual(float(final_evaluation.json()["marks"][0]["marks"]), 8.25)
            self.assertNotIn(candidate_name, final_evaluation.text)
            self.assertNotIn(register_number, final_evaluation.text)

            with self.SessionLocal() as db:
                persisted = db.get(Evaluation, evaluation_id)
                submitted_script = db.get(EvaluationScript, script_id)
                self.assertEqual(persisted.status, Status.SUBMITTED)
                self.assertEqual(
                    persisted.content_hash,
                    submitted_payload["content_sha256"],
                )
                self.assertEqual(float(persisted.total_marks), 8.25)
                self.assertEqual(submitted_script.status, "SUBMITTED")

            self.assertEqual(
                self.client.get(
                    "/admin/dashboard",
                    headers=evaluator_headers,
                ).status_code,
                403,
            )
        finally:
            with self.SessionLocal() as db:
                db.query(OTPChallenge).filter_by(
                    user_id=self.evaluator_id
                ).delete(synchronize_session=False)

                evaluation_ids = []
                allocation_ids = []
                candidate_ids = []
                if script_id:
                    evaluation_ids = [
                        row.id for row in db.query(Evaluation).filter_by(
                            script_id=script_id,
                            evaluator_id=self.evaluator_id,
                        ).all()
                    ]
                    allocation_ids = [
                        row.id for row in db.query(Allocation).filter_by(
                            script_id=script_id
                        ).all()
                    ]
                    mappings = db.query(IdentityMapping).filter_by(
                        script_id=script_id
                    ).all()
                    candidate_ids = [row.candidate_id for row in mappings]
                if evaluation_ids:
                    db.query(QuestionMark).filter(
                        QuestionMark.evaluation_id.in_(evaluation_ids)
                    ).delete(synchronize_session=False)
                    db.query(Evaluation).filter(
                        Evaluation.id.in_(evaluation_ids)
                    ).delete(synchronize_session=False)
                if allocation_ids:
                    db.query(Allocation).filter(
                        Allocation.id.in_(allocation_ids)
                    ).delete(synchronize_session=False)
                if script_id:
                    db.query(IdentityMapping).filter_by(
                        script_id=script_id
                    ).delete(synchronize_session=False)
                    db.query(EvaluationScript).filter_by(
                        id=script_id
                    ).delete(synchronize_session=False)
                if candidate_ids:
                    db.query(Candidate).filter(
                        Candidate.id.in_(candidate_ids)
                    ).delete(synchronize_session=False)
                if subject_id:
                    db.query(Question).filter_by(
                        subject_id=subject_id
                    ).delete(synchronize_session=False)
                    db.query(Subject).filter_by(
                        id=subject_id
                    ).delete(synchronize_session=False)
                if exam_id:
                    db.query(Examination).filter_by(
                        id=exam_id
                    ).delete(synchronize_session=False)

                entity_ids = [
                    value for value in [
                        exam_id, subject_id, question_id, script_id,
                        allocation_id, evaluation_id, *evaluation_ids, *allocation_ids,
                    ] if value
                ]
                if entity_ids:
                    db.query(AuditEvent).filter(
                        AuditEvent.entity_id.in_(entity_ids)
                    ).delete(synchronize_session=False)
                db.commit()

    def test_evaluator_creation_rejects_legacy_password_only_contract(self):
        response = self.client.post(
            "/users/evaluators",
            data={"username": "legacy-evaluator", "password": "not-used-12345"},
            headers={"Authorization": f"Bearer {self.master_token}"},
        )
        self.assertEqual(response.status_code, 422, response.text)
        with self.SessionLocal() as db:
            self.assertIsNone(db.query(User).filter_by(
                institution_id=self.institution_id, username="legacy-evaluator"
            ).first())

    def test_evaluator_cannot_create_evaluator_accounts(self):
        response = self.client.post(
            "/users/evaluators",
            json={
                "full_name": "Unauthorized Evaluator",
                "email": "unauthorized-evaluator@example.test",
                "phone": "+919876543210",
            },
            headers={"Authorization": f"Bearer {self.evaluator_token}"},
        )
        self.assertEqual(response.status_code, 403, response.text)

    def test_evaluator_cannot_read_unassigned_subject_rubric(self):
        fixture = self._create_evaluation_assignment()
        suffix = uuid.uuid4().hex
        with self.SessionLocal() as db:
            assigned_script = db.get(EvaluationScript, fixture["script_id"])
            assigned_subject = db.get(Subject, assigned_script.subject_id)
            assigned_question = db.get(Question, fixture["question_id"])
            assigned_question.rubric = "Fictional rubric for the assigned script"

            unassigned_subject = Subject(
                examination_id=assigned_subject.examination_id,
                code=f"UNASSIGNED-{suffix[:8]}",
                name="Unassigned subject",
                max_marks=10,
            )
            db.add(unassigned_subject)
            db.flush()
            unassigned_question = Question(
                subject_id=unassigned_subject.id,
                question_number="1",
                max_marks=10,
                rubric="Fictional confidential rubric for an unassigned subject",
            )
            db.add(unassigned_question)
            db.commit()
            unassigned_subject_id = unassigned_subject.id

        evaluator_headers = {"Authorization": f"Bearer {self.evaluator_token}"}
        denied = self.client.get(
            f"/subjects/{unassigned_subject_id}/questions",
            headers=evaluator_headers,
        )
        self.assertEqual(denied.status_code, 403)
        self.assertEqual(denied.json()["detail"], "Insufficient permissions")

        assigned = self.client.get(
            f"/evaluator/scripts/{fixture['script_id']}/questions",
            headers=evaluator_headers,
        )
        self.assertEqual(assigned.status_code, 200, assigned.text)
        self.assertEqual(
            assigned.json()[0]["rubric"],
            "Fictional rubric for the assigned script",
        )

        administrator = self.client.get(
            f"/subjects/{unassigned_subject_id}/questions",
            headers={"Authorization": f"Bearer {self.master_token}"},
        )
        self.assertEqual(administrator.status_code, 200, administrator.text)
        self.assertEqual(
            administrator.json()[0]["rubric"],
            "Fictional confidential rubric for an unassigned subject",
        )


    def test_super_admin_list_is_scoped_to_its_institution(self):
        response = self.client.get(
            "/admin/users",
            headers={"Authorization": f"Bearer {self.master_token}"},
        )
        self.assertEqual(response.status_code, 200)
        page = response.json()
        self.assertEqual(page["total"], 4)
        self.assertEqual(page["limit"], 25)
        self.assertFalse(page["has_more"])
        returned_ids = {item["id"] for item in page["items"]}
        self.assertEqual(
            returned_ids,
            {self.master_id, self.evaluator_id, self.inactive_master_id, self.exam_controller_id},
        )
        self.assertNotIn(self.other_master_id, returned_ids)

    def test_admin_dashboard_excludes_submissions_from_another_institution(self):
        fixture = self._create_evaluation_assignment()
        foreign_evaluator_id = None
        foreign_evaluation_id = None
        try:
            baseline_response = self.client.get(
                "/admin/dashboard",
                headers={"Authorization": f"Bearer {self.master_token}"},
            )
            self.assertEqual(baseline_response.status_code, 200, baseline_response.text)
            baseline = baseline_response.json()

            with self.SessionLocal() as db:
                other_institution_id = db.get(User, self.other_master_id).institution_id
                foreign_evaluator = User(
                    institution_id=other_institution_id,
                    username=f"foreign-evaluator-{uuid.uuid4().hex}@example.test",
                    password_hash="not-used-by-this-test",
                    role=Role.EVALUATOR,
                )
                db.add(foreign_evaluator)
                db.flush()
                foreign_evaluation = Evaluation(
                    script_id=fixture["script_id"],
                    evaluator_id=foreign_evaluator.id,
                    status=Status.SUBMITTED,
                    total_marks=10,
                    content_hash="f" * 64,
                )
                db.add(foreign_evaluation)
                db.commit()
                foreign_evaluator_id = foreign_evaluator.id
                foreign_evaluation_id = foreign_evaluation.id

            response = self.client.get(
                "/admin/dashboard",
                headers={"Authorization": f"Bearer {self.master_token}"},
            )
            self.assertEqual(response.status_code, 200, response.text)
            dashboard = response.json()
            self.assertEqual(dashboard["total_scripts"], baseline["total_scripts"])
            self.assertEqual(dashboard["evaluated"], baseline["evaluated"])
            self.assertEqual(dashboard["pending"], baseline["pending"])
        finally:
            with self.SessionLocal() as db:
                if foreign_evaluation_id:
                    db.query(Evaluation).filter_by(id=foreign_evaluation_id).delete(
                        synchronize_session=False
                    )
                if foreign_evaluator_id:
                    db.query(User).filter_by(id=foreign_evaluator_id).delete(
                        synchronize_session=False
                    )
                db.query(QuestionMark).filter_by(
                    evaluation_id=fixture["evaluation_id"]
                ).delete(synchronize_session=False)
                db.query(Evaluation).filter_by(
                    id=fixture["evaluation_id"]
                ).delete(synchronize_session=False)
                db.query(Allocation).filter_by(
                    id=fixture["allocation_id"]
                ).delete(synchronize_session=False)
                script = db.get(EvaluationScript, fixture["script_id"])
                subject_id = script.subject_id if script else None
                subject = db.get(Subject, subject_id) if subject_id else None
                exam_id = subject.examination_id if subject else None
                db.query(EvaluationScript).filter_by(
                    id=fixture["script_id"]
                ).delete(synchronize_session=False)
                if subject_id:
                    db.query(Question).filter_by(subject_id=subject_id).delete(
                        synchronize_session=False
                    )
                    db.query(Subject).filter_by(id=subject_id).delete(
                        synchronize_session=False
                    )
                if exam_id:
                    db.query(Examination).filter_by(id=exam_id).delete(
                        synchronize_session=False
                    )
                db.commit()

    def test_database_role_overrides_an_elevated_token_role_claim(self):
        forged_claims = {
            "sub": self.evaluator_id,
            "inst": self.institution_id,
            "role": Role.SUPER_ADMIN.value,
            "exp": datetime.now(timezone.utc) + timedelta(minutes=5),
        }
        token = jwt.encode(
            forged_claims,
            settings.jwt_secret,
            algorithm=settings.jwt_algorithm,
        )
        response = self.client.get(
            "/admin/users",
            headers={"Authorization": f"Bearer {token}"},
        )
        self.assertEqual(response.status_code, 403)

    def test_inactive_user_token_is_rejected(self):
        response = self.client.get(
            "/admin/users",
            headers={"Authorization": f"Bearer {self.inactive_token}"},
        )
        self.assertEqual(response.status_code, 401)


    def test_deactivated_account_cannot_complete_an_existing_otp_challenge(self):
        email = "inactive-master@example.test"
        batch_id = "inactive-otp-test"
        expires_at = datetime.now(timezone.utc) + timedelta(minutes=5)
        with self.SessionLocal() as db:
            db.add_all([
                OTPChallenge(
                    user_id=self.inactive_master_id,
                    batch_id=batch_id,
                    channel="email",
                    code_hash=otp_digest("123456"),
                    expires_at=expires_at,
                ),
                OTPChallenge(
                    user_id=self.inactive_master_id,
                    batch_id=batch_id,
                    channel="phone",
                    code_hash=otp_digest("654321"),
                    expires_at=expires_at,
                    consumed=True,
                ),
            ])
            db.commit()

        response = self.client.post(
            "/auth/verify-otp",
            json={"email": email, "channel": "email", "code": "123456"},
        )
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.json()["detail"], "This account is inactive.")

    def test_two_channel_otp_is_required_and_each_code_is_single_use(self):
        email = "master-a@example.test"
        batch_id = "otp-single-use-test-0001"
        expires_at = datetime.now(timezone.utc) + timedelta(minutes=5)
        with self.SessionLocal() as db:
            db.add_all([
                OTPChallenge(
                    user_id=self.master_id,
                    batch_id=batch_id,
                    channel="email",
                    code_hash=otp_digest("112233"),
                    expires_at=expires_at,
                ),
                OTPChallenge(
                    user_id=self.master_id,
                    batch_id=batch_id,
                    channel="phone",
                    code_hash=otp_digest("445566"),
                    expires_at=expires_at,
                ),
            ])
            db.commit()

        email_response = self.client.post(
            "/auth/verify-otp",
            json={"email": email, "channel": "email", "code": "112233"},
        )
        self.assertEqual(email_response.status_code, 200)
        email_result = email_response.json()
        self.assertTrue(email_result["verified"])
        self.assertFalse(email_result["both_channels_verified"])
        self.assertEqual(email_result["next_channel"], "phone")
        self.assertNotIn("access_token", email_result)

        phone_response = self.client.post(
            "/auth/verify-otp",
            json={"email": email, "channel": "phone", "code": "445566"},
        )
        self.assertEqual(phone_response.status_code, 200)
        phone_result = phone_response.json()
        self.assertTrue(phone_result["both_channels_verified"])
        self.assertEqual(phone_result["token_type"], "bearer")
        token = phone_result["access_token"]
        self.assertTrue(token)
        authorized = self.client.get(
            "/admin/users",
            headers={"Authorization": f"Bearer {token}"},
        )
        self.assertEqual(authorized.status_code, 200)

        for channel, code in (("email", "112233"), ("phone", "445566")):
            replay = self.client.post(
                "/auth/verify-otp",
                json={"email": email, "channel": channel, "code": code},
            )
            self.assertEqual(replay.status_code, 400)
            self.assertEqual(replay.json()["detail"], "Request a new OTP first.")


    def test_new_otp_batch_invalidates_older_unconsumed_challenges(self):
        email = "master-a@example.test"
        old_batch_id = "otp-replaced-batch-test-0001"
        expires_at = datetime.now(timezone.utc) + timedelta(minutes=5)
        with self.SessionLocal() as db:
            db.add_all([
                OTPChallenge(
                    user_id=self.master_id,
                    batch_id=old_batch_id,
                    channel="email",
                    code_hash=otp_digest("101010"),
                    expires_at=expires_at,
                    consumed=True,
                ),
                OTPChallenge(
                    user_id=self.master_id,
                    batch_id=old_batch_id,
                    channel="phone",
                    code_hash=otp_digest("202020"),
                    expires_at=expires_at,
                ),
            ])
            db.commit()

        delivered = {}
        with (
            patch(
                "app.main.send_email_otp",
                side_effect=lambda destination, code: delivered.__setitem__("email", code),
            ),
            patch(
                "app.main.send_sms_otp",
                side_effect=lambda destination, code: delivered.__setitem__("phone", code),
            ),
            patch("app.main.secrets.randbelow", side_effect=[303030, 404040]),
        ):
            requested = self.client.post("/auth/request-otp", json={"email": email})

        self.assertEqual(requested.status_code, 200)
        self.assertEqual(delivered, {"email": "303030", "phone": "404040"})
        with self.SessionLocal() as db:
            old_phone = db.query(OTPChallenge).filter_by(
                batch_id=old_batch_id, channel="phone"
            ).one()
            self.assertTrue(old_phone.consumed)

        email_verified = self.client.post(
            "/auth/verify-otp",
            json={"email": email, "channel": "email", "code": delivered["email"]},
        )
        self.assertEqual(email_verified.status_code, 200)
        self.assertFalse(email_verified.json()["both_channels_verified"])
        self.assertNotIn("access_token", email_verified.json())

        phone_verified = self.client.post(
            "/auth/verify-otp",
            json={"email": email, "channel": "phone", "code": delivered["phone"]},
        )
        self.assertEqual(phone_verified.status_code, 200)
        self.assertTrue(phone_verified.json()["both_channels_verified"])
        self.assertIn("access_token", phone_verified.json())

        stale_phone = self.client.post(
            "/auth/verify-otp",
            json={"email": email, "channel": "phone", "code": "202020"},
        )
        self.assertEqual(stale_phone.status_code, 400)
        self.assertEqual(stale_phone.json()["detail"], "Request a new OTP first.")

    def test_stale_otp_request_cannot_consume_a_challenge_twice(self):
        batch_id = "otp-concurrent-claim-test-0001"
        expires_at = datetime.now(timezone.utc) + timedelta(minutes=5)
        with self.SessionLocal() as db:
            challenge = OTPChallenge(
                user_id=self.master_id,
                batch_id=batch_id,
                channel="email",
                code_hash=otp_digest("123123"),
                expires_at=expires_at,
            )
            db.add(challenge)
            db.commit()
            challenge_id = challenge.id

        # Model two requests that both read the same unconsumed challenge.
        # The second keeps a detached, stale snapshot while the first commits.
        with self.SessionLocal() as db:
            stale_challenge = db.get(OTPChallenge, challenge_id)
            db.expunge(stale_challenge)

        with self.SessionLocal() as db:
            current_challenge = db.get(OTPChallenge, challenge_id)
            self.assertTrue(claim_otp_attempt(db, current_challenge, consume=True))
            db.commit()

        with self.SessionLocal() as db:
            self.assertFalse(claim_otp_attempt(db, stale_challenge, consume=True))
            db.rollback()
            persisted = db.get(OTPChallenge, challenge_id)
            self.assertTrue(persisted.consumed)
            self.assertEqual(persisted.attempts, 1)

    def test_stale_otp_request_cannot_exceed_attempt_limit(self):
        batch_id = "otp-concurrent-limit-test-0001"
        expires_at = datetime.now(timezone.utc) + timedelta(minutes=5)
        with self.SessionLocal() as db:
            challenge = OTPChallenge(
                user_id=self.master_id,
                batch_id=batch_id,
                channel="email",
                code_hash=otp_digest("123123"),
                expires_at=expires_at,
                attempts=4,
            )
            db.add(challenge)
            db.commit()
            challenge_id = challenge.id

        # Model two requests that both read the fourth attempt before either
        # writes. The conditional UPDATE must allow only one to claim attempt 5.
        with self.SessionLocal() as db:
            stale_challenge = db.get(OTPChallenge, challenge_id)
            db.expunge(stale_challenge)

        with self.SessionLocal() as db:
            current_challenge = db.get(OTPChallenge, challenge_id)
            self.assertTrue(claim_otp_attempt(db, current_challenge, consume=False))
            db.commit()

        with self.SessionLocal() as db:
            self.assertFalse(claim_otp_attempt(db, stale_challenge, consume=False))
            db.rollback()
            persisted = db.get(OTPChallenge, challenge_id)
            self.assertEqual(persisted.attempts, 5)
            self.assertFalse(persisted.consumed)

    def test_expired_otp_is_rejected_even_when_the_code_matches(self):
        email = "master-a@example.test"
        batch_id = "otp-expired-test-0001"
        expires_at = datetime.now(timezone.utc) - timedelta(minutes=1)
        with self.SessionLocal() as db:
            db.add(OTPChallenge(
                user_id=self.master_id,
                batch_id=batch_id,
                channel="email",
                code_hash=otp_digest("778899"),
                expires_at=expires_at,
            ))
            db.commit()

        response = self.client.post(
            "/auth/verify-otp",
            json={"email": email, "channel": "email", "code": "778899"},
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["detail"], "OTP expired. Request a new one.")

        with self.SessionLocal() as db:
            challenge = db.query(OTPChallenge).filter_by(batch_id=batch_id).one()
            self.assertFalse(challenge.consumed)
            self.assertEqual(challenge.attempts, 0)

    def test_stale_otp_request_cannot_claim_a_challenge_after_expiry(self):
        batch_id = "otp-expiry-claim-test-0001"
        expires_at = datetime.now(timezone.utc) + timedelta(minutes=5)
        with self.SessionLocal() as db:
            challenge = OTPChallenge(
                user_id=self.master_id,
                batch_id=batch_id,
                channel="email",
                code_hash=otp_digest("456456"),
                expires_at=expires_at,
            )
            db.add(challenge)
            db.commit()
            challenge_id = challenge.id

        # The request read a live challenge, but its atomic claim happens
        # after the expiry boundary. The database predicate must reject it.
        with self.SessionLocal() as db:
            stale_challenge = db.get(OTPChallenge, challenge_id)
            db.expunge(stale_challenge)

        with self.SessionLocal() as db:
            claim_time = expires_at + timedelta(seconds=1)
            self.assertFalse(
                claim_otp_attempt(
                    db, stale_challenge, consume=True, now=claim_time
                )
            )
            db.rollback()
            persisted = db.get(OTPChallenge, challenge_id)
            self.assertFalse(persisted.consumed)
            self.assertEqual(persisted.attempts, 0)

    def test_otp_is_locked_after_five_incorrect_attempts(self):
        email = "master-a@example.test"
        batch_id = "otp-attempt-limit-test-0001"
        expires_at = datetime.now(timezone.utc) + timedelta(minutes=5)
        with self.SessionLocal() as db:
            db.add(OTPChallenge(
                user_id=self.master_id,
                batch_id=batch_id,
                channel="email",
                code_hash=otp_digest("999999"),
                expires_at=expires_at,
            ))
            db.commit()

        for attempt in range(5):
            response = self.client.post(
                "/auth/verify-otp",
                json={"email": email, "channel": "email", "code": "000000"},
            )
            self.assertEqual(response.status_code, 400, f"Incorrect attempt {attempt + 1} should be rejected.")

        locked_response = self.client.post(
            "/auth/verify-otp",
            json={"email": email, "channel": "email", "code": "999999"},
        )
        self.assertEqual(locked_response.status_code, 429)
        self.assertEqual(
            locked_response.json()["detail"],
            "Too many incorrect attempts. Request a new OTP.",
        )

        with self.SessionLocal() as db:
            challenge = db.query(OTPChallenge).filter_by(batch_id=batch_id).one()
            self.assertEqual(challenge.attempts, 5)
            self.assertFalse(challenge.consumed)


    def test_otp_request_rate_limit_uses_postgresql_account_row_lock(self):
        class RecordingSession:
            statement = None

            def scalar(self, statement):
                self.statement = statement
                return None

        recorder = RecordingSession()
        get_otp_request_user_for_update(recorder, self.master_id)
        sql = str(recorder.statement.compile(dialect=postgresql.dialect()))
        self.assertIn("FOR UPDATE", sql.upper())
        self.assertIn("from users", sql.lower())

        with (
            patch(
                "app.main.get_otp_request_user_for_update",
                wraps=get_otp_request_user_for_update,
            ) as account_lock,
            patch("app.main.send_email_otp"),
            patch("app.main.send_sms_otp"),
        ):
            response = self.client.post(
                "/auth/request-otp",
                json={"email": "master-a@example.test"},
            )

        self.assertEqual(response.status_code, 200)
        account_lock.assert_called_once()

    def test_otp_requests_are_rate_limited_after_two_batches_per_minute(self):
        email = "master-a@example.test"
        with (
            patch("app.main.send_email_otp") as email_delivery,
            patch("app.main.send_sms_otp") as sms_delivery,
        ):
            first = self.client.post("/auth/request-otp", json={"email": email})
            second = self.client.post("/auth/request-otp", json={"email": email})
            third = self.client.post("/auth/request-otp", json={"email": email})

        self.assertEqual(first.status_code, 200)
        self.assertEqual(second.status_code, 200)
        self.assertEqual(third.status_code, 429)
        self.assertEqual(
            third.json()["detail"],
            "Please wait 60 seconds before requesting another OTP.",
        )
        self.assertEqual(email_delivery.call_count, 2)
        self.assertEqual(sms_delivery.call_count, 2)

        with self.SessionLocal() as db:
            challenges = db.query(OTPChallenge).filter_by(
                user_id=self.master_id
            ).all()
            self.assertEqual(len(challenges), 4)
            self.assertEqual(sum(challenge.consumed for challenge in challenges), 2)
            active = [challenge for challenge in challenges if not challenge.consumed]
            self.assertEqual({challenge.channel for challenge in active}, {"email", "phone"})
            self.assertEqual(len({challenge.batch_id for challenge in active}), 1)


    def test_email_delivery_failure_invalidates_new_otp_batch(self):
        with (
            patch(
                "app.main.send_email_otp",
                side_effect=HTTPException(502, "Email delivery failed."),
            ) as email_delivery,
            patch("app.main.send_sms_otp") as sms_delivery,
        ):
            response = self.client.post(
                "/auth/request-otp",
                json={"email": "master-a@example.test"},
            )

        self.assertEqual(response.status_code, 502)
        email_delivery.assert_called_once()
        sms_delivery.assert_not_called()
        with self.SessionLocal() as db:
            challenges = db.query(OTPChallenge).filter_by(
                user_id=self.master_id
            ).all()
            self.assertEqual(len(challenges), 2)
            self.assertTrue(all(challenge.consumed for challenge in challenges))

    def test_sms_delivery_failure_invalidates_partially_delivered_otp_batch(self):
        delivered_email_codes = []
        with (
            patch(
                "app.main.send_email_otp",
                side_effect=lambda destination, code: delivered_email_codes.append(code),
            ) as email_delivery,
            patch(
                "app.main.send_sms_otp",
                side_effect=HTTPException(502, "SMS delivery failed."),
            ) as sms_delivery,
        ):
            response = self.client.post(
                "/auth/request-otp",
                json={"email": "master-a@example.test"},
            )

        self.assertEqual(response.status_code, 502)
        email_delivery.assert_called_once()
        sms_delivery.assert_called_once()
        self.assertEqual(len(delivered_email_codes), 1)
        with self.SessionLocal() as db:
            challenges = db.query(OTPChallenge).filter_by(
                user_id=self.master_id
            ).all()
            self.assertEqual(len(challenges), 2)
            self.assertTrue(all(challenge.consumed for challenge in challenges))

        replay = self.client.post(
            "/auth/verify-otp",
            json={
                "email": "master-a@example.test",
                "channel": "email",
                "code": delivered_email_codes[0],
            },
        )
        self.assertEqual(replay.status_code, 400)
        self.assertEqual(replay.json()["detail"], "Request a new OTP first.")


    def _create_evaluation_assignment(self, evaluator_id=None):
        suffix = uuid.uuid4().hex
        evaluator_id = evaluator_id or self.evaluator_id
        with self.SessionLocal() as db:
            examination = Examination(
                institution_id=self.institution_id,
                name=f"Authorization test {suffix}",
                academic_year="2026-27",
            )
            db.add(examination)
            db.flush()
            subject = Subject(
                examination_id=examination.id,
                code=f"AUTH-{suffix[:8]}",
                name="Authorization test subject",
                max_marks=10,
            )
            db.add(subject)
            db.flush()
            question = Question(
                subject_id=subject.id,
                question_number="1",
                max_marks=10,
            )
            db.add(question)
            db.flush()
            script = EvaluationScript(
                institution_id=self.institution_id,
                subject_id=subject.id,
                anonymous_code=f"SDVS-{suffix[:12]}",
                object_key="unused-test-object.pdf",
                pdf_sha256="0" * 64,
                page_count=1,
            )
            db.add(script)
            db.flush()
            allocation = Allocation(
                script_id=script.id,
                evaluator_id=evaluator_id,
                active=True,
            )
            db.add(allocation)
            db.flush()
            evaluation = Evaluation(
                script_id=script.id,
                evaluator_id=evaluator_id,
                status=Status.DRAFT,
            )
            db.add(evaluation)
            db.flush()
            question_mark = QuestionMark(
                evaluation_id=evaluation.id,
                question_id=question.id,
                marks=5,
            )
            db.add(question_mark)
            db.commit()
            return {
                "allocation_id": allocation.id,
                "evaluation_id": evaluation.id,
                "script_id": script.id,
                "question_id": question.id,
                "question_mark_id": question_mark.id,
            }

    def test_exam_controller_can_revoke_allocation_and_repeated_revoke_is_idempotent(self):
        fixture = self._create_evaluation_assignment()
        headers = {"Authorization": f"Bearer {self.exam_controller_token}"}

        with (
            patch(
                "app.main.get_user_for_update",
                wraps=get_user_for_update,
            ) as evaluator_lock,
            patch(
                "app.main.get_allocations_for_update",
                wraps=get_allocations_for_update,
            ) as allocation_lock,
        ):
            first = self.client.post(
                f"/allocations/{fixture['allocation_id']}/revoke",
                headers=headers,
            )
        self.assertEqual(first.status_code, 200, first.text)
        self.assertEqual(
            first.json(),
            {
                "allocation_id": fixture["allocation_id"],
                "active": False,
                "revoked": True,
                "revoked_count": 1,
            },
        )
        evaluator_lock.assert_called_once()
        allocation_lock.assert_called_once()

        with self.SessionLocal() as db:
            allocation = db.get(Allocation, fixture["allocation_id"])
            self.assertFalse(allocation.active)
            events = db.query(AuditEvent).filter_by(
                action="SCRIPT_ALLOCATION_REVOKED",
                entity_id=fixture["allocation_id"],
            ).all()
            self.assertEqual(len(events), 1)
            self.assertEqual(
                json.loads(events[0].detail),
                {
                    "script_id": fixture["script_id"],
                    "evaluator_id": self.evaluator_id,
                },
            )

        second = self.client.post(
            f"/allocations/{fixture['allocation_id']}/revoke",
            headers=headers,
        )
        self.assertEqual(second.status_code, 200, second.text)
        self.assertEqual(second.json()["revoked"], False)
        self.assertEqual(second.json()["revoked_count"], 0)
        with self.SessionLocal() as db:
            self.assertEqual(
                db.query(AuditEvent).filter_by(
                    action="SCRIPT_ALLOCATION_REVOKED",
                    entity_id=fixture["allocation_id"],
                ).count(),
                1,
            )

        scripts = self.client.get(
            "/evaluator/scripts",
            headers={"Authorization": f"Bearer {self.evaluator_token}"},
        )
        self.assertEqual(scripts.status_code, 200, scripts.text)
        self.assertNotIn(fixture["script_id"], {item["script_id"] for item in scripts.json()})

    def test_allocation_creation_is_idempotent_for_an_active_assignment(self):
        fixture = self._create_evaluation_assignment()
        response = self.client.post(
            "/allocations",
            json={
                "script_id": fixture["script_id"],
                "evaluator_id": self.evaluator_id,
            },
            headers={"Authorization": f"Bearer {self.exam_controller_token}"},
        )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["allocation_id"], fixture["allocation_id"])
        with self.SessionLocal() as db:
            self.assertEqual(
                db.query(Allocation).filter_by(
                    script_id=fixture["script_id"],
                    evaluator_id=self.evaluator_id,
                    active=True,
                ).count(),
                1,
            )

    def test_revocation_disables_all_duplicate_active_assignment_rows(self):
        fixture = self._create_evaluation_assignment()
        # Simulate a pre-0004 legacy database: duplicates must be revocable before
        # the migration can install the partial unique index.
        with self.SessionLocal() as db:
            db.execute(text("DROP INDEX uq_allocations_active_script_evaluator"))
            duplicate = Allocation(
                script_id=fixture["script_id"],
                evaluator_id=self.evaluator_id,
                active=True,
            )
            db.add(duplicate)
            db.commit()
            duplicate_id = duplicate.id

        try:
            response = self.client.post(
                f"/allocations/{fixture['allocation_id']}/revoke",
                headers={"Authorization": f"Bearer {self.exam_controller_token}"},
            )
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(response.json()["revoked_count"], 2)
            with self.SessionLocal() as db:
                rows = db.query(Allocation).filter_by(
                    script_id=fixture["script_id"],
                    evaluator_id=self.evaluator_id,
                ).all()
                self.assertEqual(len(rows), 2)
                self.assertTrue(all(not row.active for row in rows))
                self.assertEqual(
                    db.query(AuditEvent).filter_by(
                        action="SCRIPT_ALLOCATION_REVOKED",
                        entity_id=fixture["allocation_id"],
                    ).count(),
                    1,
                )
                self.assertEqual(
                    db.query(AuditEvent).filter_by(
                        action="SCRIPT_ALLOCATION_REVOKED",
                        entity_id=duplicate_id,
                    ).count(),
                    1,
                )
        finally:
            with self.SessionLocal() as db:
                # Restore the test database invariant even if an assertion fails.
                db.execute(
                    text(
                        "UPDATE allocations SET active = false "
                        "WHERE script_id = :script_id AND evaluator_id = :evaluator_id"
                    ),
                    {"script_id": fixture["script_id"], "evaluator_id": self.evaluator_id},
                )
                db.execute(
                    text(
                        "CREATE UNIQUE INDEX uq_allocations_active_script_evaluator "
                        "ON allocations (script_id, evaluator_id) WHERE active = 1"
                    )
                )
                db.commit()

        scripts = self.client.get(
            "/evaluator/scripts",
            headers={"Authorization": f"Bearer {self.evaluator_token}"},
        )
        self.assertEqual(scripts.status_code, 200, scripts.text)
        self.assertNotIn(fixture["script_id"], {item["script_id"] for item in scripts.json()})

    def test_evaluator_cannot_revoke_an_allocation(self):
        fixture = self._create_evaluation_assignment()
        response = self.client.post(
            f"/allocations/{fixture['allocation_id']}/revoke",
            headers={"Authorization": f"Bearer {self.evaluator_token}"},
        )
        self.assertEqual(response.status_code, 403, response.text)
        with self.SessionLocal() as db:
            allocation = db.get(Allocation, fixture["allocation_id"])
            self.assertTrue(allocation.active)
            self.assertEqual(
                db.query(AuditEvent).filter_by(
                    action="SCRIPT_ALLOCATION_REVOKED",
                    entity_id=fixture["allocation_id"],
                ).count(),
                0,
            )

    def test_allocation_revocation_is_scoped_to_the_actor_institution(self):
        suffix = uuid.uuid4().hex
        with self.SessionLocal() as db:
            other_master = db.get(User, self.other_master_id)
            other_institution_id = other_master.institution_id
            other_evaluator = User(
                institution_id=other_institution_id,
                username=f"other-evaluator-{suffix}@example.test",
                password_hash="not-used-by-this-test",
                role=Role.EVALUATOR,
            )
            db.add(other_evaluator)
            db.flush()
            examination = Examination(
                institution_id=other_institution_id,
                name=f"Other institution exam {suffix}",
                academic_year="2026-27",
            )
            db.add(examination)
            db.flush()
            subject = Subject(
                examination_id=examination.id,
                code=f"OTHER-{suffix[:8]}",
                name="Other institution subject",
                max_marks=10,
            )
            db.add(subject)
            db.flush()
            script = EvaluationScript(
                institution_id=other_institution_id,
                subject_id=subject.id,
                anonymous_code=f"SDVS-{suffix[:12]}",
                object_key="unused-other-institution.pdf",
                pdf_sha256="0" * 64,
                page_count=1,
            )
            db.add(script)
            db.flush()
            allocation = Allocation(
                script_id=script.id,
                evaluator_id=other_evaluator.id,
                active=True,
            )
            db.add(allocation)
            db.commit()
            allocation_id = allocation.id

        response = self.client.post(
            f"/allocations/{allocation_id}/revoke",
            headers={"Authorization": f"Bearer {self.exam_controller_token}"},
        )
        self.assertEqual(response.status_code, 404, response.text)
        self.assertEqual(response.json()["detail"], "Allocation not found")
        with self.SessionLocal() as db:
            self.assertTrue(db.get(Allocation, allocation_id).active)

    def test_allocation_create_and_revocation_use_consistent_postgresql_lock_order(self):
        class RecordingSession:
            statements = []

            def scalar(self, statement):
                self.statements.append(statement)
                return None

            def scalars(self, statement):
                self.statements.append(statement)

                class EmptyResult:
                    def all(self):
                        return []

                return EmptyResult()

        recorder = RecordingSession()
        get_user_for_update(recorder, "evaluator-lock-test")
        get_allocations_for_update(recorder, "script-lock-test", "evaluator-lock-test")
        self.assertEqual(len(recorder.statements), 2)
        user_sql = str(recorder.statements[0].compile(dialect=postgresql.dialect()))
        allocation_sql = str(recorder.statements[1].compile(dialect=postgresql.dialect()))
        self.assertIn("FOR UPDATE", user_sql.upper())
        self.assertIn("users", user_sql.lower())
        self.assertIn("FOR UPDATE", allocation_sql.upper())
        self.assertIn("allocations", allocation_sql.lower())

    def test_revoked_allocation_cannot_submit_a_saved_draft(self):
        fixture = self._create_evaluation_assignment()
        revoked = self.client.post(
            f"/allocations/{fixture['allocation_id']}/revoke",
            headers={"Authorization": f"Bearer {self.exam_controller_token}"},
        )
        self.assertEqual(revoked.status_code, 200, revoked.text)

        response = self.client.post(
            f"/evaluations/{fixture['evaluation_id']}/submit",
            headers={"Authorization": f"Bearer {self.evaluator_token}"},
        )
        self.assertEqual(response.status_code, 404)
        self.assertEqual(response.json()["detail"], "Script not found")

        with self.SessionLocal() as db:
            evaluation = db.get(Evaluation, fixture["evaluation_id"])
            script = db.get(EvaluationScript, fixture["script_id"])
            self.assertEqual(evaluation.status, Status.DRAFT)
            self.assertIsNone(evaluation.content_hash)
            self.assertEqual(script.status, "UPLOADED")

    def test_active_allocation_can_submit_a_complete_draft(self):
        fixture = self._create_evaluation_assignment()
        response = self.client.post(
            f"/evaluations/{fixture['evaluation_id']}/submit",
            headers={"Authorization": f"Bearer {self.evaluator_token}"},
        )
        self.assertEqual(response.status_code, 200, response.text)
        payload = response.json()
        self.assertEqual(payload["status"], "SUBMITTED")
        self.assertEqual(payload["total_marks"], "5.00")
        self.assertRegex(payload["content_sha256"], r"^[0-9a-f]{64}$")

        with self.SessionLocal() as db:
            evaluation = db.get(Evaluation, fixture["evaluation_id"])
            script = db.get(EvaluationScript, fixture["script_id"])
            self.assertEqual(evaluation.status, Status.SUBMITTED)
            self.assertEqual(evaluation.content_hash, payload["content_sha256"])
            self.assertEqual(script.status, "SUBMITTED")


    def test_revoked_allocation_cannot_download_assigned_pdf(self):
        fixture = self._create_evaluation_assignment()
        revoked = self.client.post(
            f"/allocations/{fixture['allocation_id']}/revoke",
            headers={"Authorization": f"Bearer {self.exam_controller_token}"},
        )
        self.assertEqual(revoked.status_code, 200, revoked.text)

        with patch("app.main.get_object") as get_object:
            response = self.client.get(
                f"/evaluator/scripts/{fixture['script_id']}/pdf",
                headers={"Authorization": f"Bearer {self.evaluator_token}"},
            )

        self.assertEqual(response.status_code, 404, response.text)
        self.assertEqual(response.json()["detail"], "Script not found")
        get_object.assert_not_called()

    def test_assigned_pdf_is_served_when_stored_sha256_matches(self):
        import hashlib

        fixture = self._create_evaluation_assignment()
        pdf_bytes = b"%PDF-1.4\\n% SDVS integrity fixture\\n%%EOF\\n"
        expected_digest = hashlib.sha256(pdf_bytes).hexdigest()
        with self.SessionLocal() as db:
            script = db.get(EvaluationScript, fixture["script_id"])
            script.pdf_sha256 = expected_digest
            db.commit()

        with patch("app.main.get_object", return_value=pdf_bytes) as get_object:
            response = self.client.get(
                f"/evaluator/scripts/{fixture['script_id']}/pdf",
                headers={"Authorization": f"Bearer {self.evaluator_token}"},
            )

        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.content, pdf_bytes)
        self.assertEqual(response.headers["content-type"], "application/pdf")
        self.assertEqual(response.headers["cache-control"], "no-store, private")
        get_object.assert_called_once_with("unused-test-object.pdf")

    def test_assigned_pdf_is_rejected_when_stored_sha256_does_not_match(self):
        import hashlib

        fixture = self._create_evaluation_assignment()
        original_pdf = b"%PDF-1.4\\n% original stored object\\n%%EOF\\n"
        tampered_pdf = b"%PDF-1.4\\n% substituted object\\n%%EOF\\n"
        expected_digest = hashlib.sha256(original_pdf).hexdigest()
        with self.SessionLocal() as db:
            script = db.get(EvaluationScript, fixture["script_id"])
            script.pdf_sha256 = expected_digest
            db.commit()

        with patch("app.main.get_object", return_value=tampered_pdf) as get_object:
            response = self.client.get(
                f"/evaluator/scripts/{fixture['script_id']}/pdf",
                headers={"Authorization": f"Bearer {self.evaluator_token}"},
            )

        self.assertEqual(response.status_code, 503, response.text)
        self.assertEqual(response.json()["detail"], "Stored PDF integrity check failed.")
        get_object.assert_called_once_with("unused-test-object.pdf")

    def test_submitted_evaluation_rejects_draft_changes_and_preserves_hash(self):
        fixture = self._create_evaluation_assignment()
        headers = {"Authorization": f"Bearer {self.evaluator_token}"}

        submitted = self.client.post(
            f"/evaluations/{fixture['evaluation_id']}/submit",
            headers=headers,
        )
        self.assertEqual(submitted.status_code, 200, submitted.text)
        submitted_hash = submitted.json()["content_sha256"]

        with self.SessionLocal() as db:
            evaluation = db.get(Evaluation, fixture["evaluation_id"])
            original_submitted_at = evaluation.submitted_at
            original_total = evaluation.total_marks
            original_mark = db.query(QuestionMark).filter_by(
                evaluation_id=fixture["evaluation_id"]
            ).one()
            original_mark_id = original_mark.id
            original_mark_value = original_mark.marks

        attempted_change = self.client.post(
            "/evaluations",
            json={
                "script_id": fixture["script_id"],
                "marks": [
                    {"question_id": fixture["question_id"], "marks": 1}
                ],
            },
            headers=headers,
        )
        self.assertEqual(attempted_change.status_code, 409, attempted_change.text)
        self.assertEqual(
            attempted_change.json()["detail"],
            "Submitted evaluation is locked",
        )

        with self.SessionLocal() as db:
            evaluation = db.get(Evaluation, fixture["evaluation_id"])
            persisted_mark = db.query(QuestionMark).filter_by(
                evaluation_id=fixture["evaluation_id"]
            ).one()
            self.assertEqual(evaluation.status, Status.SUBMITTED)
            self.assertEqual(evaluation.content_hash, submitted_hash)
            self.assertEqual(evaluation.submitted_at, original_submitted_at)
            self.assertEqual(evaluation.total_marks, original_total)
            self.assertEqual(persisted_mark.id, original_mark_id)
            self.assertEqual(persisted_mark.marks, original_mark_value)

    def test_draft_save_and_submission_lock_allocation_before_evaluation(self):
        fixture = self._create_evaluation_assignment()
        events = []

        def track_assignment(script_id, user, db, **kwargs):
            events.append(("allocation", kwargs.get("lock_allocation")))
            return assigned_script(script_id, user, db, **kwargs)

        def track_evaluation(db, evaluator_id, **kwargs):
            events.append(("evaluation", kwargs))
            return get_evaluation_for_update(db, evaluator_id, **kwargs)

        headers = {"Authorization": f"Bearer {self.evaluator_token}"}
        with (
            patch("app.main.assigned_script", side_effect=track_assignment),
            patch("app.main.get_evaluation_for_update", side_effect=track_evaluation),
        ):
            saved = self.client.post(
                "/evaluations",
                json={
                    "script_id": fixture["script_id"],
                    "marks": [{"question_id": fixture["question_id"], "marks": 6}],
                },
                headers=headers,
            )
        self.assertEqual(saved.status_code, 200, saved.text)
        with self.SessionLocal() as db:
            updated_marks = db.query(QuestionMark).filter_by(
                evaluation_id=fixture["evaluation_id"]
            ).all()
            self.assertEqual(len(updated_marks), 1)
            self.assertEqual(updated_marks[0].id, fixture["question_mark_id"])
            self.assertEqual(float(updated_marks[0].marks), 6.0)
        self.assertEqual(
            events,
            [
                ("allocation", True),
                ("evaluation", {"script_id": fixture["script_id"]}),
            ],
        )

        events.clear()
        with (
            patch("app.main.assigned_script", side_effect=track_assignment),
            patch("app.main.get_evaluation_for_update", side_effect=track_evaluation),
        ):
            submitted = self.client.post(
                f"/evaluations/{fixture['evaluation_id']}/submit",
                headers=headers,
            )
        self.assertEqual(submitted.status_code, 200, submitted.text)
        self.assertEqual(
            events,
            [
                ("allocation", True),
                ("evaluation", {"evaluation_id": fixture["evaluation_id"]}),
            ],
        )

    def test_examinations_and_subjects_are_paginated_and_institution_scoped(self):
        suffix = uuid.uuid4().hex[:8]
        headers = {"Authorization": f"Bearer {self.master_token}"}
        created_exam_id = None
        created_subject_id = None
        outside_exam_id = None
        outside_subject_id = None
        try:
            with self.SessionLocal() as db:
                other_institution_id = db.get(User, self.other_master_id).institution_id
                outside_exam = Examination(
                    institution_id=other_institution_id,
                    name=f"Outside SDVS Exam {suffix}",
                    academic_year="2026-27",
                )
                db.add(outside_exam)
                db.flush()
                outside_exam_id = outside_exam.id
                outside_subject = Subject(
                    examination_id=outside_exam.id,
                    code=f"OUT-{suffix}",
                    name="Outside subject",
                    max_marks=100,
                )
                db.add(outside_subject)
                db.commit()
                outside_subject_id = outside_subject.id

            created = self.client.post(
                "/examinations",
                json={"name": f"SDVS Examination {suffix}", "academic_year": "2026-27"},
                headers=headers,
            )
            self.assertEqual(created.status_code, 200, created.text)
            created_exam_id = created.json()["id"]

            non_finite_subject = self.client.post(
                f"/examinations/{created_exam_id}/subjects",
                content=f'{{"code":"INF-{suffix}","name":"Invalid non-finite subject","max_marks":1e309}}',
                headers={**headers, "Content-Type": "application/json"},
            )
            self.assertEqual(non_finite_subject.status_code, 422, non_finite_subject.text)
            self.assertEqual(non_finite_subject.json()["detail"][0]["type"], "finite_number")
            self.assertNotIn('"input"', json.dumps(non_finite_subject.json()))

            subject_response = self.client.post(
                f"/examinations/{created_exam_id}/subjects",
                json={"code": f"SUB-{suffix}", "name": "Fictional Mathematics", "max_marks": 100},
                headers=headers,
            )
            self.assertEqual(subject_response.status_code, 200, subject_response.text)
            created_subject_id = subject_response.json()["id"]

            question_response = self.client.post(
                f"/subjects/{created_subject_id}/questions",
                json={"question_number": "Q1", "max_marks": 10, "rubric": "Synthetic rubric"},
                headers=headers,
            )
            self.assertEqual(question_response.status_code, 200, question_response.text)

            exact_limit_question = self.client.post(
                f"/subjects/{created_subject_id}/questions",
                json={"question_number": "Q2", "max_marks": 90},
                headers=headers,
            )
            self.assertEqual(exact_limit_question.status_code, 200, exact_limit_question.text)

            over_limit_question = self.client.post(
                f"/subjects/{created_subject_id}/questions",
                json={"question_number": "Q3", "max_marks": 0.01},
                headers=headers,
            )
            self.assertEqual(over_limit_question.status_code, 422, over_limit_question.text)
            self.assertEqual(
                over_limit_question.json()["detail"],
                "Total question maximum marks cannot exceed the subject maximum marks.",
            )

            duplicate_question = self.client.post(
                f"/subjects/{created_subject_id}/questions",
                json={"question_number": "Q1", "max_marks": 1},
                headers=headers,
            )
            self.assertEqual(duplicate_question.status_code, 409, duplicate_question.text)

            exam_page = self.client.get(
                "/examinations",
                params={"search": suffix, "limit": 1, "offset": 0},
                headers=headers,
            )
            self.assertEqual(exam_page.status_code, 200, exam_page.text)
            exam_payload = exam_page.json()
            self.assertEqual(exam_payload["total"], 1)
            self.assertEqual(len(exam_payload["items"]), 1)
            self.assertEqual(exam_payload["items"][0]["id"], created_exam_id)
            self.assertEqual(exam_payload["items"][0]["subject_count"], 1)
            self.assertFalse(exam_payload["has_more"])

            subject_page = self.client.get(
                f"/examinations/{created_exam_id}/subjects",
                params={"limit": 1, "offset": 0},
                headers=headers,
            )
            self.assertEqual(subject_page.status_code, 200, subject_page.text)
            subject_payload = subject_page.json()
            self.assertEqual(subject_payload["total"], 1)
            self.assertEqual(subject_payload["items"][0]["id"], created_subject_id)
            self.assertEqual(subject_payload["items"][0]["question_count"], 2)

            outside_subjects = self.client.get(
                f"/examinations/{outside_exam_id}/subjects",
                headers=headers,
            )
            self.assertEqual(outside_subjects.status_code, 404)

            evaluator_denied = self.client.get(
                "/examinations",
                headers={"Authorization": f"Bearer {self.evaluator_token}"},
            )
            self.assertEqual(evaluator_denied.status_code, 403)
            evaluator_subject_denied = self.client.get(
                f"/examinations/{created_exam_id}/subjects",
                headers={"Authorization": f"Bearer {self.evaluator_token}"},
            )
            self.assertEqual(evaluator_subject_denied.status_code, 403)
        finally:
            exam_ids = [value for value in (created_exam_id, outside_exam_id) if value]
            subject_ids = [value for value in (created_subject_id, outside_subject_id) if value]
            with self.SessionLocal() as db:
                if subject_ids:
                    db.query(AuditEvent).filter(AuditEvent.entity_id.in_(subject_ids)).delete(synchronize_session=False)
                    db.query(Question).filter(Question.subject_id.in_(subject_ids)).delete(synchronize_session=False)
                    db.query(Subject).filter(Subject.id.in_(subject_ids)).delete(synchronize_session=False)
                if exam_ids:
                    db.query(AuditEvent).filter(AuditEvent.entity_id.in_(exam_ids)).delete(synchronize_session=False)
                    db.query(Examination).filter(Examination.id.in_(exam_ids)).delete(synchronize_session=False)
                db.commit()

    def _create_upload_subject(self):
        suffix = uuid.uuid4().hex
        with self.SessionLocal() as db:
            examination = Examination(
                institution_id=self.institution_id,
                name=f"Upload test {suffix}",
                academic_year="2026-27",
            )
            db.add(examination)
            db.flush()
            subject = Subject(
                examination_id=examination.id,
                code=f"UPLOAD-{suffix[:8]}",
                name="Upload test subject",
                max_marks=10,
            )
            db.add(subject)
            db.commit()
            return subject.id

    def test_script_upload_requires_admin_role_before_storage(self):
        subject_id = self._create_upload_subject()
        suffix = uuid.uuid4().hex
        candidate_name = f"Fictional Unauthorized Candidate {suffix[:8]}"
        register_number = f"REG-UNAUTHORIZED-{suffix[:12].upper()}"
        writer = PdfWriter()
        writer.add_blank_page(width=72, height=72)
        source = io.BytesIO()
        writer.write(source)
        pdf = source.getvalue()
        form_data = {
            "subject_id": subject_id,
            "candidate_name": candidate_name,
            "register_number": register_number,
        }
        files = {"file": ("unauthorized.pdf", pdf, "application/pdf")}

        with patch("app.main.put_object") as put_object:
            unauthenticated = self.client.post(
                "/scripts/upload",
                data=form_data,
                files=files,
            )
            evaluator_denied = self.client.post(
                "/scripts/upload",
                data=form_data,
                files=files,
                headers={"Authorization": f"Bearer {self.evaluator_token}"},
            )

        self.assertEqual(unauthenticated.status_code, 401, unauthenticated.text)
        self.assertEqual(evaluator_denied.status_code, 403, evaluator_denied.text)
        put_object.assert_not_called()

        with self.SessionLocal() as db:
            self.assertIsNone(
                db.query(Candidate).filter_by(register_number=register_number).first()
            )
            self.assertIsNone(
                db.query(EvaluationScript)
                .filter_by(subject_id=subject_id)
                .filter(EvaluationScript.anonymous_code.like("SDVS-%"))
                .filter(EvaluationScript.object_key.like("SDVS-%"))
                .first()
            )

    def test_pdf_upload_rejects_payload_over_configured_limit_before_storage(self):
        subject_id = self._create_upload_subject()
        oversized_pdf = b"%PDF-" + b"x" * (1024 * 1024 - 4)
        self.assertEqual(len(oversized_pdf), 1024 * 1024 + 1)

        with patch("app.main.settings.max_upload_mb", 1), patch("app.main.put_object") as put_object:
            response = self.client.post(
                "/scripts/upload",
                data={
                    "subject_id": subject_id,
                    "candidate_name": "Fictional Oversized Candidate",
                    "register_number": "REG-OVERSIZED-001",
                },
                files={"file": ("oversized.pdf", oversized_pdf, "application/pdf")},
                headers={"Authorization": f"Bearer {self.master_token}"},
            )

        self.assertEqual(response.status_code, 413, response.text)
        self.assertEqual(response.json()["detail"], "PDF exceeds upload limit")
        put_object.assert_not_called()

    def test_pdf_upload_keeps_candidate_identity_out_of_anonymous_response_and_audit(self):
        subject_id = self._create_upload_subject()
        candidate_name = "Fictional Candidate Upload Test"
        register_number = "REG-UPLOAD-001"
        writer = PdfWriter()
        writer.add_blank_page(width=72, height=72)
        source = io.BytesIO()
        writer.write(source)
        source_pdf = source.getvalue()

        with patch("app.main.put_object") as put_object:
            response = self.client.post(
                "/scripts/upload",
                data={
                    "subject_id": subject_id,
                    "candidate_name": candidate_name,
                    "register_number": register_number,
                },
                files={"file": ("sample.pdf", source_pdf, "application/pdf")},
                headers={"Authorization": f"Bearer {self.master_token}"},
            )

        self.assertEqual(response.status_code, 200, response.text)
        payload = response.json()
        self.assertEqual(set(payload), {"script_id", "anonymous_code", "page_count", "sha256"})
        self.assertNotIn(candidate_name, json.dumps(payload))
        self.assertNotIn(register_number, json.dumps(payload))
        self.assertEqual(payload["page_count"], 1)

        put_object.assert_called_once()
        object_key, stored_pdf = put_object.call_args.args
        self.assertEqual(object_key, f"{payload['anonymous_code']}.pdf")
        self.assertTrue(stored_pdf.startswith(b"%PDF-"))
        expected_digest = hashlib.sha256(stored_pdf).hexdigest()
        self.assertEqual(payload["sha256"], expected_digest)

        with self.SessionLocal() as db:
            script = db.get(EvaluationScript, payload["script_id"])
            self.assertEqual(script.anonymous_code, payload["anonymous_code"])
            self.assertEqual(script.pdf_sha256, expected_digest)
            mapping = db.query(IdentityMapping).filter_by(script_id=script.id).one()
            candidate = db.get(Candidate, mapping.candidate_id)
            self.assertEqual(candidate.full_name, candidate_name)
            self.assertEqual(candidate.register_number, register_number)
            audit_event = db.query(AuditEvent).filter_by(
                action="SCRIPT_UPLOADED",
                entity_id=script.id,
            ).one()
            audit_detail = json.loads(audit_event.detail)
            self.assertEqual(
                audit_detail,
                {"anonymous_code": payload["anonymous_code"], "sha256": expected_digest},
            )
            self.assertNotIn(candidate_name, audit_event.detail)
            self.assertNotIn(register_number, audit_event.detail)

    def test_pdf_upload_rejects_malformed_pdf_before_storage(self):
        subject_id = self._create_upload_subject()
        candidate_name = "Fictional Malformed Candidate"
        register_number = "REG-MALFORMED-001"
        malformed_pdf = b"%PDF-1.7\\nthis is not a valid PDF\\n%%EOF"

        with patch("app.main.put_object") as put_object:
            response = self.client.post(
                "/scripts/upload",
                data={
                    "subject_id": subject_id,
                    "candidate_name": candidate_name,
                    "register_number": register_number,
                },
                files={"file": ("malformed.pdf", malformed_pdf, "application/pdf")},
                headers={"Authorization": f"Bearer {self.master_token}"},
            )

        self.assertEqual(response.status_code, 422, response.text)
        self.assertEqual(response.json()["detail"], "PDF is invalid or unreadable")
        put_object.assert_not_called()

        with self.SessionLocal() as db:
            self.assertIsNone(
                db.query(Candidate).filter_by(register_number=register_number).first()
            )

    def test_pdf_upload_rejects_encrypted_pdf_before_storage(self):
        subject_id = self._create_upload_subject()
        candidate_name = "Fictional Encrypted Candidate"
        register_number = "REG-ENCRYPTED-001"
        writer = PdfWriter()
        writer.add_blank_page(width=72, height=72)
        writer.encrypt(user_password="fixture-password")
        source = io.BytesIO()
        writer.write(source)
        encrypted_pdf = source.getvalue()

        with patch("app.main.put_object") as put_object:
            response = self.client.post(
                "/scripts/upload",
                data={
                    "subject_id": subject_id,
                    "candidate_name": candidate_name,
                    "register_number": register_number,
                },
                files={"file": ("encrypted.pdf", encrypted_pdf, "application/pdf")},
                headers={"Authorization": f"Bearer {self.master_token}"},
            )

        self.assertEqual(response.status_code, 422, response.text)
        self.assertEqual(response.json()["detail"], "Encrypted PDFs are not accepted")
        put_object.assert_not_called()

        with self.SessionLocal() as db:
            self.assertIsNone(
                db.query(Candidate).filter_by(register_number=register_number).first()
            )
