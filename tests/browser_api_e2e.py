#!/usr/bin/env python3
"""Connected Chromium-to-FastAPI integration test using only synthetic data.

The React UI talks to the real local FastAPI app through the restricted
PostgreSQL runtime role, with a separate fixture administrator connection and
the real boto3 adapter pointed at an isolated rclone S3-compatible server.
OTP delivery is captured in-process; no external provider, real account,
production credential, or cloud service is used.
"""
from __future__ import annotations

import hashlib
import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlparse
from urllib.request import Request, urlopen

from playwright.sync_api import sync_playwright
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker

ROOT = Path(__file__).resolve().parents[1]
BASE_URL = "http://localhost:5173"
API_URL = "http://127.0.0.1:8000"
EMAIL = "evaluator@example.test"
PHONE = "+15555550123"
SECOND_EMAIL = "evaluator-two@example.test"
SECOND_PHONE = "+15555550124"
CANDIDATE_NAME = "Synthetic Candidate"
REGISTER_NUMBER = "REG-SYNTH-001"
ANONYMOUS_CODE = "SDVS-E2E-001"
SECOND_ANONYMOUS_CODE = "SDVS-E2E-002"
BUCKET = "sdvs-browser-e2e"


def api_request(path: str, method: str = "GET", payload=None, token: str | None = None):
    headers = {"Accept": "application/json"}
    data = None
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"
    if token:
        headers["Authorization"] = f"Bearer {token}"
    request = Request(API_URL + path, data=data, headers=headers, method=method)
    try:
        with urlopen(request, timeout=10) as response:
            return response.status, response.read(), response.headers
    except HTTPError as error:
        return error.code, error.read(), error.headers


def wait_for_http(url: str, description: str, attempts: int = 60) -> None:
    last_error = None
    for _ in range(attempts):
        try:
            with urlopen(url, timeout=1) as response:
                if response.status == 200:
                    return
        except (OSError, URLError) as error:
            last_error = error
        time.sleep(0.25)
    raise RuntimeError(f"{description} did not become ready: {last_error}")


def main() -> None:
    database_url = os.environ.get("DATABASE_URL", "")
    fixture_database_url = os.environ.get("FIXTURE_DATABASE_URL", "")
    if not database_url.startswith("postgresql+psycopg://"):
        raise RuntimeError("DATABASE_URL must use the disposable PostgreSQL sdvs_app role.")
    if not fixture_database_url.startswith("postgresql+psycopg://"):
        raise RuntimeError("FIXTURE_DATABASE_URL must use the disposable PostgreSQL fixture administrator.")
    if database_url == fixture_database_url:
        raise RuntimeError("API runtime and fixture database roles must be different.")

    with tempfile.TemporaryDirectory(prefix="sdvs-connected-e2e-") as temporary:
        temporary_path = Path(temporary)
        os.environ.update(
            {
                "JWT_SECRET": "sdvs-ci-jwt-secret-0123456789-abcdefghijkl",
                "OTP_SECRET": "sdvs-ci-otp-secret-0123456789-abcdefghijkl",
                "OTP_TTL_MINUTES": "5",
                "REQUIRE_R2": "true",
                "R2_ENDPOINT_URL": "http://127.0.0.1:9000",
                "R2_ACCESS_KEY_ID": "sdvs-ci",
                "R2_SECRET_ACCESS_KEY": "sdvs-ci-secret-0123456789",
                "R2_BUCKET_NAME": BUCKET,
                "R2_REGION": "us-east-1",
                "STORAGE_DIR": str(temporary_path / "unused-local-storage"),
                "MAX_UPLOAD_MB": "25",
                "DEV_BOOTSTRAP": "false",
            }
        )
        sys.path.insert(0, str(ROOT))

        # Import only after setting the isolated test configuration. The app's
        # Settings and SQLAlchemy engine are created at module import time.
        import uvicorn
        from botocore.exceptions import ClientError
        from pypdf import PdfWriter

        from backend.app import main as api_module
        from backend.app.models import (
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
            Subject,
            User,
            UserProfile,
        )
        from backend.app.storage import _client, put_object

        fixture_engine = create_engine(fixture_database_url, pool_pre_ping=True)
        FixtureSessionLocal = sessionmaker(bind=fixture_engine, autoflush=False, autocommit=False)
        otp_codes: dict[str, str] = {}

        def capture_email_otp(address: str, code: str) -> None:
            if address not in {EMAIL, SECOND_EMAIL}:
                raise AssertionError(f"Unexpected synthetic OTP email recipient: {address}")
            otp_codes[f"{address}:email"] = code

        def capture_sms_otp(phone: str, code: str) -> None:
            if phone not in {PHONE, SECOND_PHONE}:
                raise AssertionError(f"Unexpected synthetic OTP phone recipient: {phone}")
            otp_codes[f"{phone}:phone"] = code

        # Replace only the outbound delivery functions in this isolated process.
        # OTP generation, hashing, attempt accounting, expiry, pair matching,
        # single-use consumption, JWT issuance, and role checks remain real.
        api_module.send_email_otp = capture_email_otp
        api_module.send_sms_otp = capture_sms_otp

        s3_client = _client()
        bucket_created = False
        for _ in range(60):
            try:
                s3_client.list_buckets()
                break
            except Exception:
                time.sleep(0.5)
        else:
            raise RuntimeError("The isolated S3-compatible endpoint is not ready.")

        try:
            s3_client.head_bucket(Bucket=BUCKET)
        except ClientError as error:
            code = error.response.get("Error", {}).get("Code", "")
            if code not in {"404", "NoSuchBucket", "NotFound"}:
                raise
            s3_client.create_bucket(Bucket=BUCKET)
            bucket_created = True

        server = uvicorn.Server(
            uvicorn.Config(
                api_module.app,
                host="127.0.0.1",
                port=8000,
                log_level="warning",
                access_log=False,
            )
        )
        api_thread = threading.Thread(target=server.run, name="sdvs-fastapi-e2e", daemon=True)
        static_server = None
        object_key = f"browser-e2e/{uuid.uuid4().hex}.pdf"
        second_object_key = f"browser-e2e/{uuid.uuid4().hex}.pdf"
        original_pdf = b""

        try:
            api_thread.start()
            wait_for_http(API_URL + "/health", "FastAPI and S3-backed health check")
            with api_module.engine.connect() as connection:
                runtime_role = connection.execute(text("SELECT current_user")).scalar_one()
            assert runtime_role == "sdvs_app", (
                f"Connected evaluator API must run as sdvs_app, not {runtime_role!r}."
            )

            writer = PdfWriter()
            writer.add_blank_page(width=612, height=792)
            pdf_buffer = io.BytesIO()
            writer.write(pdf_buffer)
            original_pdf = pdf_buffer.getvalue()
            expected_digest = hashlib.sha256(original_pdf).hexdigest()
            put_object(object_key, original_pdf, "application/pdf")
            put_object(second_object_key, original_pdf, "application/pdf")

            with FixtureSessionLocal() as db:
                institution = Institution(name="Synthetic SDVS Institution", code="E2E")
                db.add(institution)
                db.flush()

                evaluator = User(
                    institution_id=institution.id,
                    username="synthetic-evaluator",
                    password_hash="unused-otp-test-hash",
                    role=Role.EVALUATOR,
                    active=True,
                )
                second_evaluator = User(
                    institution_id=institution.id,
                    username="synthetic-evaluator-two",
                    password_hash="unused-otp-test-hash",
                    role=Role.EVALUATOR,
                    active=True,
                )
                administrator = User(
                    institution_id=institution.id,
                    username="synthetic-admin",
                    password_hash="unused-otp-test-hash",
                    role=Role.SUPER_ADMIN,
                    active=True,
                )
                db.add_all([evaluator, second_evaluator, administrator])
                db.flush()

                db.add_all([
                    UserProfile(
                        user_id=evaluator.id,
                        full_name="Synthetic Evaluator",
                        email=EMAIL,
                        phone=PHONE,
                        email_verified=False,
                        phone_verified=False,
                    ),
                    UserProfile(
                        user_id=second_evaluator.id,
                        full_name="Synthetic Evaluator Two",
                        email=SECOND_EMAIL,
                        phone=SECOND_PHONE,
                        email_verified=False,
                        phone_verified=False,
                    ),
                ])
                examination = Examination(
                    institution_id=institution.id,
                    name="Synthetic Browser E2E Examination",
                    academic_year="2026-27",
                    status="DRAFT",
                )
                db.add(examination)
                db.flush()

                subject = Subject(
                    examination_id=examination.id,
                    code="SYN-MATH",
                    name="Synthetic Mathematics",
                    max_marks=10,
                )
                db.add(subject)
                db.flush()

                question = Question(
                    subject_id=subject.id,
                    question_number="1",
                    max_marks=10,
                    rubric="Award marks for the synthetic solution.",
                )
                candidate = Candidate(
                    institution_id=institution.id,
                    register_number=REGISTER_NUMBER,
                    full_name=CANDIDATE_NAME,
                )
                second_candidate = Candidate(
                    institution_id=institution.id,
                    register_number="REG-SYNTH-002",
                    full_name="Synthetic Candidate Two",
                )
                db.add_all([question, candidate, second_candidate])
                db.flush()

                script = EvaluationScript(
                    institution_id=institution.id,
                    subject_id=subject.id,
                    anonymous_code=ANONYMOUS_CODE,
                    object_key=object_key,
                    pdf_sha256=expected_digest,
                    page_count=1,
                    status="UPLOADED",
                )
                second_script = EvaluationScript(
                    institution_id=institution.id,
                    subject_id=subject.id,
                    anonymous_code=SECOND_ANONYMOUS_CODE,
                    object_key=second_object_key,
                    pdf_sha256=expected_digest,
                    page_count=1,
                    status="UPLOADED",
                )
                db.add_all([script, second_script])
                db.flush()

                identity_mapping = IdentityMapping(
                    candidate_id=candidate.id,
                    script_id=script.id,
                )
                second_identity_mapping = IdentityMapping(
                    candidate_id=second_candidate.id,
                    script_id=second_script.id,
                )
                allocation = Allocation(
                    script_id=script.id,
                    evaluator_id=evaluator.id,
                    active=True,
                )
                second_allocation = Allocation(
                    script_id=second_script.id,
                    evaluator_id=second_evaluator.id,
                    active=True,
                )
                db.add_all([
                    identity_mapping,
                    second_identity_mapping,
                    allocation,
                    second_allocation,
                ])
                db.commit()

                script_id = script.id
                second_script_id = second_script.id
                question_id = question.id
                allocation_id = allocation.id
                second_allocation_id = second_allocation.id
                administrator_token = api_module.create_token(administrator)

            static_server = subprocess.Popen(
                [
                    sys.executable,
                    "-m",
                    "http.server",
                    "5173",
                    "--directory",
                    str(ROOT / "frontend" / "dist"),
                ],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            wait_for_http(BASE_URL, "Built React application")

            # The retired password-only endpoint must remain disabled.
            status, _, _ = api_request(
                "/auth/login",
                method="POST",
                payload={"username": "synthetic-evaluator", "password": "unused"},
            )
            assert status == 410, f"Password-only login unexpectedly returned HTTP {status}."

            with sync_playwright() as playwright:
                browser = playwright.chromium.launch(headless=True)
                try:
                    page = browser.new_page()
                    page.set_default_timeout(15000)
                    browser_errors: list[str] = []
                    page.on("pageerror", lambda error: browser_errors.append(str(error)))
                    api_paths: list[str] = []
                    otp_responses: list[dict] = []

                    def record_request(request) -> None:
                        parsed = urlparse(request.url)
                        if parsed.netloc == "127.0.0.1:8000":
                            api_paths.append(parsed.path)

                    def record_response(response) -> None:
                        if response.url == API_URL + "/auth/verify-otp":
                            try:
                                otp_responses.append(response.json())
                            except Exception:
                                pass

                    page.on("request", record_request)
                    page.on("response", record_response)
                    page.goto(BASE_URL, wait_until="networkidle")

                    page.locator('input[type="email"]').fill(EMAIL)
                    with page.expect_response(
                        lambda response: response.url == API_URL + "/auth/request-otp"
                        and response.request.method == "POST"
                    ) as otp_request_response:
                        page.get_by_role("button", name="Send verification codes").click()
                    assert otp_request_response.value.status == 200, (
                        f"OTP request failed: HTTP {otp_request_response.value.status} "
                        f"{otp_request_response.value.text()}"
                    )
                    page.locator('input[inputmode="numeric"]').wait_for()
                    assert {
                        f"{EMAIL}:email",
                        f"{PHONE}:phone",
                    }.issubset(otp_codes), (
                        f"Both synthetic OTP deliveries must be captured; captured channels: {sorted(otp_codes)}."
                    )

                    page.locator('input[inputmode="numeric"]').fill(otp_codes[f"{EMAIL}:email"])
                    page.get_by_role("button", name="Verify email").click()
                    page.get_by_text(
                        "Email verified. Now verify your registered mobile number."
                    ).wait_for()
                    assert otp_responses[-1]["both_channels_verified"] is False
                    assert "access_token" not in otp_responses[-1]

                    with page.expect_response(
                        lambda response: response.url == API_URL + "/evaluator/scripts"
                        and response.request.method == "GET"
                    ) as scripts_response:
                        page.locator('input[inputmode="numeric"]').fill(otp_codes[f"{PHONE}:phone"])
                        page.get_by_role("button", name="Verify mobile").click()

                    assert otp_responses[-1]["both_channels_verified"] is True
                    assert otp_responses[-1]["token_type"] == "bearer"
                    evaluator_token = otp_responses[-1]["access_token"]
                    assert evaluator_token
                    scripts_payload = scripts_response.value.json()
                    assert len(scripts_payload) == 1
                    assert scripts_payload[0]["script_id"] == script_id
                    serialized_scripts = json.dumps(scripts_payload)
                    assert CANDIDATE_NAME not in serialized_scripts
                    assert REGISTER_NUMBER not in serialized_scripts

                    # Authenticate a second evaluator through the real two-channel
                    # OTP contract so two independent PostgreSQL sessions can be
                    # exercised concurrently without sharing a bearer identity.
                    status, body, _ = api_request(
                        "/auth/request-otp",
                        method="POST",
                        payload={"email": SECOND_EMAIL},
                    )
                    assert status == 200, f"Second evaluator OTP request failed: HTTP {status} {body!r}"
                    status, body, _ = api_request(
                        "/auth/verify-otp",
                        method="POST",
                        payload={
                            "email": SECOND_EMAIL,
                            "channel": "email",
                            "code": otp_codes[f"{SECOND_EMAIL}:email"],
                        },
                    )
                    assert status == 200
                    second_email_result = json.loads(body)
                    assert second_email_result["both_channels_verified"] is False
                    assert "access_token" not in second_email_result
                    status, body, _ = api_request(
                        "/auth/verify-otp",
                        method="POST",
                        payload={
                            "email": SECOND_EMAIL,
                            "channel": "phone",
                            "code": otp_codes[f"{SECOND_PHONE}:phone"],
                        },
                    )
                    assert status == 200
                    second_phone_result = json.loads(body)
                    assert second_phone_result["both_channels_verified"] is True
                    assert second_phone_result["token_type"] == "bearer"
                    second_evaluator_token = second_phone_result["access_token"]
                    assert second_evaluator_token

                    # Two authenticated evaluator sessions concurrently see only
                    # their own allocations and can retrieve their own S3 objects.
                    with ThreadPoolExecutor(max_workers=4) as executor:
                        first_list_future = executor.submit(
                            api_request, "/evaluator/scripts", token=evaluator_token
                        )
                        second_list_future = executor.submit(
                            api_request, "/evaluator/scripts", token=second_evaluator_token
                        )
                        first_pdf_future = executor.submit(
                            api_request, f"/evaluator/scripts/{script_id}/pdf", token=evaluator_token
                        )
                        second_pdf_future = executor.submit(
                            api_request, f"/evaluator/scripts/{second_script_id}/pdf",
                            token=second_evaluator_token,
                        )
                        first_list_result = first_list_future.result(timeout=10)
                        second_list_result = second_list_future.result(timeout=10)
                        first_pdf_result = first_pdf_future.result(timeout=10)
                        second_pdf_result = second_pdf_future.result(timeout=10)

                    assert first_list_result[0] == 200
                    assert [item["script_id"] for item in json.loads(first_list_result[1])] == [script_id]
                    assert second_list_result[0] == 200
                    assert [item["script_id"] for item in json.loads(second_list_result[1])] == [second_script_id]
                    assert first_pdf_result[0] == 200
                    assert hashlib.sha256(first_pdf_result[1]).hexdigest() == expected_digest
                    assert second_pdf_result[0] == 200
                    assert hashlib.sha256(second_pdf_result[1]).hexdigest() == expected_digest
                    status, _, _ = api_request(
                        f"/evaluator/scripts/{second_script_id}/pdf", token=evaluator_token
                    )
                    assert status == 404, "First evaluator must not retrieve the second evaluator's script."
                    status, _, _ = api_request(
                        f"/evaluator/scripts/{script_id}/pdf", token=second_evaluator_token
                    )
                    assert status == 404, "Second evaluator must not retrieve the first evaluator's script."

                    # Start with independent drafts, then race two updates to the
                    # same evaluation. Allocation and evaluation row locks must
                    # serialize writes without duplicate question-mark rows.
                    first_draft_payload = {
                        "script_id": script_id,
                        "marks": [{"question_id": question_id, "marks": 8.0, "remark": "", "private_note": ""}],
                    }
                    second_draft_payload = {
                        "script_id": second_script_id,
                        "marks": [{"question_id": question_id, "marks": 7.0, "remark": "", "private_note": ""}],
                    }
                    with ThreadPoolExecutor(max_workers=2) as executor:
                        first_draft_future = executor.submit(
                            api_request, "/evaluations", method="POST",
                            payload=first_draft_payload, token=evaluator_token,
                        )
                        second_draft_future = executor.submit(
                            api_request, "/evaluations", method="POST",
                            payload=second_draft_payload, token=second_evaluator_token,
                        )
                        first_draft_result = first_draft_future.result(timeout=10)
                        second_draft_result = second_draft_future.result(timeout=10)
                    assert first_draft_result[0] == 200
                    assert second_draft_result[0] == 200
                    second_evaluation_id = json.loads(second_draft_result[1])["id"]

                    update_barrier = threading.Barrier(2)

                    def update_second_draft(mark_value: float):
                        update_barrier.wait(timeout=5)
                        return api_request(
                            "/evaluations",
                            method="POST",
                            payload={
                                "script_id": second_script_id,
                                "marks": [{
                                    "question_id": question_id,
                                    "marks": mark_value,
                                    "remark": "",
                                    "private_note": "",
                                }],
                            },
                            token=second_evaluator_token,
                        )

                    with ThreadPoolExecutor(max_workers=2) as executor:
                        update_one = executor.submit(update_second_draft, 7.25)
                        update_two = executor.submit(update_second_draft, 7.50)
                        update_results = [update_one.result(timeout=10), update_two.result(timeout=10)]
                    assert [result[0] for result in update_results] == [200, 200]
                    status, body, _ = api_request(
                        f"/evaluator/scripts/{second_script_id}/evaluation",
                        token=second_evaluator_token,
                    )
                    assert status == 200
                    saved_marks = json.loads(body)["marks"]
                    assert len(saved_marks) == 1
                    assert Decimal(saved_marks[0]["marks"]) in {Decimal("7.25"), Decimal("7.50")}

                    # Race a final draft update against submission. The update
                    # may win (200) or observe the committed submission (409),
                    # but submission must always hash the exact persisted marks.
                    submit_barrier = threading.Barrier(2)

                    def race_second_save():
                        submit_barrier.wait(timeout=5)
                        return api_request(
                            "/evaluations",
                            method="POST",
                            payload={
                                "script_id": second_script_id,
                                "marks": [{
                                    "question_id": question_id,
                                    "marks": 7.75,
                                    "remark": "",
                                    "private_note": "",
                                }],
                            },
                            token=second_evaluator_token,
                        )

                    def race_second_submit():
                        submit_barrier.wait(timeout=5)
                        return api_request(
                            f"/evaluations/{second_evaluation_id}/submit",
                            method="POST",
                            token=second_evaluator_token,
                        )

                    with ThreadPoolExecutor(max_workers=2) as executor:
                        save_future = executor.submit(race_second_save)
                        submit_future = executor.submit(race_second_submit)
                        save_result = save_future.result(timeout=10)
                        submit_result = submit_future.result(timeout=10)

                    assert save_result[0] in {200, 409}, (
                        f"Concurrent save returned unexpected HTTP {save_result[0]}: {save_result[1]!r}"
                    )
                    assert submit_result[0] == 200, (
                        f"Concurrent submit failed: HTTP {submit_result[0]} {submit_result[1]!r}"
                    )
                    second_submission = json.loads(submit_result[1])
                    assert second_submission["status"] == "SUBMITTED"
                    assert len(second_submission["content_sha256"]) == 64

                    # Recompute the submission digest from committed PostgreSQL
                    # rows, not from the request payload, to prove that the
                    # immutable hash matches the persisted question marks.
                    with FixtureSessionLocal() as db:
                        persisted_evaluation = db.get(Evaluation, second_evaluation_id)
                        persisted_question = db.get(Question, question_id)
                        persisted_marks = db.query(QuestionMark).filter(
                            QuestionMark.evaluation_id == second_evaluation_id
                        ).all()
                        assert persisted_evaluation is not None
                        assert persisted_evaluation.status.value == "SUBMITTED"
                        assert persisted_question is not None
                        assert len(persisted_marks) == 1
                        persisted_mark = persisted_marks[0]
                        persisted_total = Decimal(str(persisted_mark.marks))
                        persisted_payload = [{
                            "question_id": persisted_question.id,
                            "marks": str(persisted_mark.marks),
                            "remark": persisted_mark.remark,
                            "private_note": persisted_mark.private_note,
                        }]
                        persisted_digest = hashlib.sha256(json.dumps({
                            "script_id": persisted_evaluation.script_id,
                            "evaluator_id": persisted_evaluation.evaluator_id,
                            "version": persisted_evaluation.version,
                            "total": str(persisted_total),
                            "marks": persisted_payload,
                        }, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
                        assert persisted_evaluation.content_hash == persisted_digest
                        assert second_submission["content_sha256"] == persisted_digest
                        assert persisted_evaluation.total_marks == persisted_total

                    status, _, _ = api_request(
                        "/evaluations",
                        method="POST",
                        payload=second_draft_payload,
                        token=second_evaluator_token,
                    )
                    assert status == 409, "A submitted evaluation must reject later draft writes."

                    # Hold a real S3 read after the allocation row is locked,
                    # then prove a concurrent administrator revocation is
                    # blocked by PostgreSQL until the PDF response completes.
                    original_get_object = api_module.get_object
                    pdf_read_started = threading.Event()
                    release_pdf_read = threading.Event()

                    def delayed_second_object_read(key: str) -> bytes:
                        content = original_get_object(key)
                        if key == second_object_key:
                            pdf_read_started.set()
                            if not release_pdf_read.wait(timeout=8):
                                raise RuntimeError("Timed out waiting to release the synthetic PDF read.")
                        return content

                    api_module.get_object = delayed_second_object_read
                    second_pdf_path = f"/evaluator/scripts/{second_script_id}/pdf"
                    try:
                        with ThreadPoolExecutor(max_workers=2) as executor:
                            pdf_future = executor.submit(
                                api_request, second_pdf_path, token=second_evaluator_token
                            )
                            assert pdf_read_started.wait(timeout=5), (
                                "The second evaluator did not reach the delayed S3 read."
                            )
                            revoke_future = executor.submit(
                                api_request,
                                f"/allocations/{second_allocation_id}/revoke",
                                method="POST",
                                token=administrator_token,
                            )
                            deadline = time.monotonic() + 5
                            revocation_waiting_on_lock = False
                            while time.monotonic() < deadline:
                                with fixture_engine.connect() as connection:
                                    revocation_waiting_on_lock = connection.execute(text("""
                                        SELECT EXISTS (
                                            SELECT 1
                                            FROM pg_stat_activity
                                            WHERE usename = 'sdvs_app'
                                              AND state = 'active'
                                              AND wait_event_type = 'Lock'
                                              AND query ILIKE '%allocations%'
                                        )
                                    """)).scalar_one()
                                if revocation_waiting_on_lock or revoke_future.done():
                                    break
                                time.sleep(0.05)
                            assert revocation_waiting_on_lock and not revoke_future.done(), (
                                "PostgreSQL did not show the revocation transaction waiting for "
                                "the in-flight evaluator allocation lock."
                            )
                            release_pdf_read.set()
                            second_pdf_during_revoke = pdf_future.result(timeout=10)
                            second_revoke_result = revoke_future.result(timeout=10)
                    finally:
                        release_pdf_read.set()
                        api_module.get_object = original_get_object

                    assert second_pdf_during_revoke[0] == 200
                    assert hashlib.sha256(second_pdf_during_revoke[1]).hexdigest() == expected_digest
                    assert second_revoke_result[0] == 200
                    assert json.loads(second_revoke_result[1])["revoked_count"] == 1
                    status, body, _ = api_request(
                        "/evaluator/scripts", token=second_evaluator_token
                    )
                    assert status == 200 and json.loads(body) == []
                    status, _, _ = api_request(second_pdf_path, token=second_evaluator_token)
                    assert status == 404
                    print(
                        "Concurrent PostgreSQL evaluator sessions passed: isolated script lists, "
                        "parallel S3 reads, serialized same-evaluation draft updates, save/submit "
                        "race with persisted SHA-256 verification, and revocation blocked until "
                        "the in-flight private PDF read completed."
                    )

                    page.get_by_role("heading", name="Examination dashboard").wait_for()
                    body_text = page.locator("body").inner_text()
                    assert CANDIDATE_NAME not in body_text
                    assert REGISTER_NUMBER not in body_text

                    # Exercise the real S3-backed PDF endpoint and its integrity
                    # failure modes before the browser opens the answer script.
                    pdf_path = f"/evaluator/scripts/{script_id}/pdf"
                    status, body, _ = api_request(pdf_path, token=evaluator_token)
                    assert status == 200
                    assert hashlib.sha256(body).hexdigest() == expected_digest

                    put_object(object_key, original_pdf + b"tampered", "application/pdf")
                    status, _, _ = api_request(pdf_path, token=evaluator_token)
                    assert status == 503, f"Corrupted object should fail closed with 503, got {status}."
                    put_object(object_key, original_pdf, "application/pdf")

                    s3_client.delete_object(Bucket=BUCKET, Key=object_key)
                    status, _, _ = api_request(pdf_path, token=evaluator_token)
                    assert status == 404, f"Missing object should return 404, got {status}."
                    put_object(object_key, original_pdf, "application/pdf")

                    with page.expect_response(
                        lambda response: response.url == API_URL + pdf_path
                        and response.request.method == "GET"
                    ) as browser_pdf:
                        page.get_by_role("button", name="Open evaluation").click()
                    assert browser_pdf.value.status == 200
                    assert "application/pdf" in browser_pdf.value.headers.get("content-type", "")
                    pdf_frame = page.locator('iframe[title="Anonymous script"]')
                    pdf_frame.wait_for()
                    assert (pdf_frame.get_attribute("src") or "").startswith("blob:"), (
                        "The evaluator did not bind the fetched PDF to its private blob viewer."
                    )
                    page.locator('input[type="number"]').fill("8.5")

                    with page.expect_response(
                        lambda response: response.url == API_URL + "/evaluations"
                        and response.request.method == "POST"
                    ) as draft_response:
                        page.get_by_role("button", name="Save draft").click()
                    assert draft_response.value.status == 200
                    evaluation_id = draft_response.value.json()["id"]

                    with page.expect_response(
                        lambda response: response.url
                        == f"{API_URL}/evaluations/{evaluation_id}/submit"
                        and response.request.method == "POST"
                    ) as submit_response:
                        page.get_by_role("button", name="Review & submit").click()
                    assert submit_response.value.status == 200
                    submission = submit_response.value.json()
                    assert submission["status"] == "SUBMITTED"
                    assert len(submission["content_sha256"]) == 64

                    script_row = page.locator(".scriptRow").filter(has_text=ANONYMOUS_CODE)
                    script_row.wait_for()
                    assert "SUBMITTED" in script_row.inner_text()
                    assert script_row.get_by_role(
                        "button", name="Open evaluation"
                    ).is_disabled()

                    # Submitted valuation must reject any later draft mutation.
                    status, _, _ = api_request(
                        "/evaluations",
                        method="POST",
                        payload={
                            "script_id": script_id,
                            "marks": [
                                {
                                    "question_id": question_id,
                                    "marks": 8.5,
                                    "remark": "",
                                    "private_note": "",
                                }
                            ],
                        },
                        token=evaluator_token,
                    )
                    assert status == 409, f"Submitted valuation mutation should return 409, got {status}."

                    # An evaluator cannot cross into administrator APIs, and an
                    # administrator cannot use evaluator-only routes.
                    status, _, _ = api_request("/admin/dashboard", token=evaluator_token)
                    assert status == 403
                    status, _, _ = api_request("/evaluator/scripts", token=administrator_token)
                    assert status == 403

                    # Revoke through the actual administrator API. Subsequent
                    # evaluator listing and private-object access must be denied.
                    status, body, _ = api_request(
                        f"/allocations/{allocation_id}/revoke",
                        method="POST",
                        token=administrator_token,
                    )
                    assert status == 200
                    assert json.loads(body)["revoked_count"] == 1
                    status, body, _ = api_request("/evaluator/scripts", token=evaluator_token)
                    assert status == 200 and json.loads(body) == []
                    status, _, _ = api_request(pdf_path, token=evaluator_token)
                    assert status == 404

                    assert "/auth/login" not in api_paths
                    assert "/admin/dashboard" not in api_paths
                    assert "/evaluator/scripts" in api_paths
                    assert all(path.startswith("/evaluator/") or path.startswith("/auth/") or path == "/evaluations" or path.startswith("/evaluations/") for path in api_paths)

                    with FixtureSessionLocal() as db:
                        actions = {
                            event.action
                            for event in db.query(AuditEvent).all()
                        }
                    assert "EVALUATION_SUBMITTED" in actions
                    assert "SCRIPT_ALLOCATION_REVOKED" in actions
                    assert not browser_errors, f"Browser JavaScript errors: {browser_errors}"

                    print(
                        "Connected Chromium/FastAPI/S3 workflow passed: two-channel OTP, "
                        "institution-scoped evaluator data, private PDF digest verification, "
                        "corruption/missing-object fail-closed behavior, draft save, immutable "
                        "submission, role separation, allocation revocation, and post-revocation denial."
                    )
                finally:
                    browser.close()
        finally:
            server.should_exit = True
            api_thread.join(timeout=10)
            if static_server is not None:
                static_server.terminate()
                try:
                    static_server.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    static_server.kill()
                    static_server.wait(timeout=5)
            try:
                s3_client.delete_object(Bucket=BUCKET, Key=object_key)
                s3_client.delete_object(Bucket=BUCKET, Key=second_object_key)
                if bucket_created:
                    s3_client.delete_bucket(Bucket=BUCKET)
            except Exception:
                pass
            api_module.engine.dispose()
            fixture_engine.dispose()


if __name__ == "__main__":
    main()
