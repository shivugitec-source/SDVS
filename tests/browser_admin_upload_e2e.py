#!/usr/bin/env python3
"""Exercise the real Master Admin browser workflow against PostgreSQL and S3.

All accounts, candidate data, PDFs, OTPs, database rows, and object-storage
credentials are synthetic and disposable. OTP delivery is captured in-process;
no external email/SMS provider or cloud account is contacted.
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
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlparse
from urllib.request import Request, urlopen

from playwright.sync_api import sync_playwright
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

ROOT = Path(__file__).resolve().parents[1]
BASE_URL = "http://localhost:5173/admin.html"
API_URL = "http://127.0.0.1:8000"
ADMIN_EMAIL = "synthetic-master-admin@example.test"
ADMIN_PHONE = "+15555550123"
CANDIDATE_NAME = "Synthetic Upload Candidate"
REGISTER_NUMBER = "REG-POSTGRES-E2E-001"
BUCKET = "sdvs-admin-upload-e2e"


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

    with tempfile.TemporaryDirectory(prefix="sdvs-admin-postgres-e2e-") as temporary:
        temporary_path = Path(temporary)
        os.environ.update(
            {
                "JWT_SECRET": "sdvs-ci-admin-jwt-secret-0123456789-abcdefghijkl",
                "OTP_SECRET": "sdvs-ci-admin-otp-secret-0123456789-abcdefghijkl",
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
        sys.path.insert(0, str(ROOT / "backend"))

        import uvicorn
        from botocore.exceptions import ClientError
        from pypdf import PdfWriter
        from app import main as api_module
        from app import storage
        from app.models import (
            AuditEvent,
            Candidate,
            IdentityMapping,
            Institution,
            Role,
            User,
            UserProfile,
            EvaluationScript,
        )

        fixture_engine = create_engine(fixture_database_url, pool_pre_ping=True)
        FixtureSessionLocal = sessionmaker(bind=fixture_engine, autoflush=False, autocommit=False)
        otp_codes: dict[str, str] = {}
        admin_tokens: list[str] = []

        def capture_email_otp(_email: str, code: str) -> None:
            otp_codes["email"] = code

        def capture_phone_otp(_phone: str, code: str) -> None:
            otp_codes["phone"] = code

        api_module.send_email_otp = capture_email_otp
        api_module.send_sms_otp = capture_phone_otp

        s3_client = storage._client()
        bucket_created = False
        object_key: str | None = None
        server = None
        api_thread = None
        static_server = None

        try:
            last_error = None
            for _ in range(60):
                try:
                    s3_client.list_buckets()
                    break
                except Exception as error:
                    last_error = error
                    time.sleep(0.5)
            else:
                raise RuntimeError("The isolated S3-compatible service is not ready.") from last_error

            try:
                s3_client.head_bucket(Bucket=BUCKET)
            except ClientError as error:
                code = error.response.get("Error", {}).get("Code", "")
                if code not in {"404", "NoSuchBucket", "NotFound"}:
                    raise
                s3_client.create_bucket(Bucket=BUCKET)
                bucket_created = True

            with FixtureSessionLocal() as db:
                institution = Institution(
                    name="Synthetic PostgreSQL Institution",
                    code="PG-E2E",
                )
                db.add(institution)
                db.flush()
                administrator = User(
                    institution_id=institution.id,
                    username=ADMIN_EMAIL,
                    password_hash="unused-two-channel-otp-test-hash",
                    role=Role.SUPER_ADMIN,
                    active=True,
                )
                db.add(administrator)
                db.flush()
                db.add(
                    UserProfile(
                        user_id=administrator.id,
                        full_name="Synthetic Master Administrator",
                        email=ADMIN_EMAIL,
                        phone=ADMIN_PHONE,
                        email_verified=False,
                        phone_verified=False,
                    )
                )
                db.commit()

            server = uvicorn.Server(
                uvicorn.Config(
                    api_module.app,
                    host="127.0.0.1",
                    port=8000,
                    log_level="warning",
                    access_log=False,
                )
            )
            api_thread = threading.Thread(target=server.run, name="sdvs-admin-postgres-api", daemon=True)
            api_thread.start()
            wait_for_http(API_URL + "/health", "PostgreSQL and S3-backed FastAPI")

            static_server = subprocess.Popen(
                [
                    sys.executable,
                    "-m",
                    "http.server",
                    "5173",
                    "--directory",
                    str(ROOT / "docs"),
                ],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            wait_for_http(BASE_URL, "Master Admin browser portal")

            with sync_playwright() as playwright:
                browser = playwright.chromium.launch(headless=True)
                try:
                    page = browser.new_page()
                    page.set_default_timeout(15000)
                    page_errors: list[str] = []
                    page.on("pageerror", lambda error: page_errors.append(str(error)))
                    api_paths: list[str] = []

                    def record_request(request) -> None:
                        parsed = urlparse(request.url)
                        if parsed.netloc == "127.0.0.1:8000":
                            api_paths.append(parsed.path)

                    def record_response(response) -> None:
                        if response.url == API_URL + "/auth/verify-otp" and response.status == 200:
                            try:
                                payload = response.json()
                            except Exception:
                                return
                            if payload.get("access_token"):
                                admin_tokens.append(payload["access_token"])

                    page.on("request", record_request)
                    page.on("response", record_response)
                    page.goto(BASE_URL, wait_until="networkidle")
                    assert not page_errors, f"Master Admin JavaScript errors during initial load: {page_errors}"

                    page.locator("#api").fill(API_URL)
                    page.locator("#saveApi").click()
                    page.locator("#email").fill(ADMIN_EMAIL)

                    with page.expect_response(
                        lambda response: response.url == API_URL + "/auth/request-otp"
                        and response.request.method == "POST"
                    ) as otp_request:
                        page.locator("#request").click()
                    assert otp_request.value.status == 200
                    page.locator("#otpFields").wait_for(state="visible")
                    assert set(otp_codes) == {"email", "phone"}, (
                        f"Both synthetic OTP deliveries must be captured; got {sorted(otp_codes)}."
                    )

                    page.locator("#emailOtp").fill(otp_codes["email"])
                    page.locator("#phoneOtp").fill(otp_codes["phone"])
                    page.locator("#verify").click()
                    page.locator("#adminPanel").wait_for(state="visible")
                    assert len(admin_tokens) == 1, "Master Admin must receive a JWT only after both OTP channels verify."
                    admin_token = admin_tokens[0]

                    page.locator('button[data-tab="examinations"]').click()
                    page.locator("#examinationsTab").wait_for(state="visible")
                    page.locator("#examName").fill("Synthetic PostgreSQL Upload Examination")
                    page.locator("#examYear").fill("2026-27")

                    with page.expect_response(
                        lambda response: response.url == API_URL + "/examinations"
                        and response.request.method == "POST"
                    ) as exam_response:
                        page.locator("#createExam").click()
                    assert exam_response.value.status == 200
                    exam_id = exam_response.value.json()["id"]
                    page.wait_for_function(
                        "(id) => document.querySelector('#examSelect')?.value === id",
                        arg=exam_id,
                    )

                    page.locator("#subjectCode").fill("PG-SYN-101")
                    page.locator("#subjectName").fill("Synthetic PostgreSQL Mathematics")
                    page.locator("#subjectMaxMarks").fill("10")
                    with page.expect_response(
                        lambda response: response.url == f"{API_URL}/examinations/{exam_id}/subjects"
                        and response.request.method == "POST"
                    ) as subject_response:
                        page.locator("#createSubject").click()
                    assert subject_response.value.status == 200
                    subject_id = subject_response.value.json()["id"]
                    page.wait_for_function(
                        "(id) => document.querySelector('#subjectSelect')?.value === id",
                        arg=subject_id,
                    )

                    page.locator("#questionNumber").fill("1")
                    page.locator("#questionMaxMarks").fill("10")
                    page.locator("#questionRubric").fill("Award marks for the synthetic answer.")
                    with page.expect_response(
                        lambda response: response.url == f"{API_URL}/subjects/{subject_id}/questions"
                        and response.request.method == "POST"
                    ) as question_response:
                        page.locator("#createQuestion").click()
                    assert question_response.value.status == 200

                    writer = PdfWriter()
                    writer.add_blank_page(width=612, height=792)
                    pdf_path = temporary_path / "synthetic-anonymized-answer.pdf"
                    with pdf_path.open("wb") as handle:
                        writer.write(handle)

                    page.locator("#candidateName").fill(CANDIDATE_NAME)
                    page.locator("#registerNumber").fill(REGISTER_NUMBER)
                    page.locator("#scriptPdf").set_input_files(str(pdf_path))
                    page.locator("#uploadRedacted").check()

                    with page.expect_response(
                        lambda response: response.url == API_URL + "/scripts/upload"
                        and response.request.method == "POST"
                    ) as upload_response:
                        page.locator("#uploadScript").click()

                    assert upload_response.value.status == 200
                    upload_result = upload_response.value.json()
                    assert set(upload_result) == {"script_id", "anonymous_code", "page_count", "sha256"}
                    assert upload_result["page_count"] == 1
                    assert len(upload_result["sha256"]) == 64
                    serialized_response = json.dumps(upload_result)
                    assert CANDIDATE_NAME not in serialized_response
                    assert REGISTER_NUMBER not in serialized_response
                    page.get_by_text(
                        f"Uploaded {upload_result['anonymous_code']}",
                        exact=False,
                    ).wait_for()

                    with FixtureSessionLocal() as db:
                        script = db.get(EvaluationScript, upload_result["script_id"])
                        assert script is not None
                        assert script.institution_id is not None
                        assert script.subject_id == subject_id
                        assert script.pdf_sha256 == upload_result["sha256"]
                        object_key = script.object_key
                        mapping = db.scalar(
                            select(IdentityMapping).where(IdentityMapping.script_id == script.id)
                        )
                        assert mapping is not None
                        candidate = db.get(Candidate, mapping.candidate_id)
                        assert candidate is not None
                        assert candidate.full_name == CANDIDATE_NAME
                        assert candidate.register_number == REGISTER_NUMBER
                        audit = db.scalar(
                            select(AuditEvent).where(
                                AuditEvent.action == "SCRIPT_UPLOADED",
                                AuditEvent.entity_id == script.id,
                            )
                        )
                        assert audit is not None

                    stored_pdf = storage.get_object(object_key)
                    assert hashlib.sha256(stored_pdf).hexdigest() == upload_result["sha256"]

                    status, body, _ = api_request(
                        "/admin/scripts?limit=100&offset=0",
                        token=admin_token,
                    )
                    assert status == 200
                    admin_scripts = json.loads(body)
                    assert upload_result["script_id"] in {
                        item["script_id"] for item in admin_scripts["items"]
                    }
                    listing_json = json.dumps(admin_scripts)
                    assert CANDIDATE_NAME not in listing_json
                    assert REGISTER_NUMBER not in listing_json

                    assert "/auth/login" not in api_paths
                    assert "/auth/request-otp" in api_paths
                    assert "/auth/verify-otp" in api_paths
                    assert "/examinations" in api_paths
                    assert any(path.startswith(f"/examinations/{exam_id}/subjects") for path in api_paths)
                    assert any(path.startswith(f"/subjects/{subject_id}/questions") for path in api_paths)
                    assert "/scripts/upload" in api_paths

                    # Create a synthetic evaluator through the actual Master Admin UI,
                    # then exercise evaluator search, assignment, and revocation controls.
                    page.locator('button[data-tab="add"]').click()
                    page.locator("#newName").fill("Synthetic Browser Evaluator")
                    page.locator("#newEmail").fill("synthetic-browser-evaluator@example.test")
                    page.locator("#newPhone").fill("+15555550124")
                    with page.expect_response(
                        lambda response: response.url == API_URL + "/admin/users"
                        and response.request.method == "POST"
                    ) as evaluator_create:
                        page.locator("#createUser").click()
                    assert evaluator_create.value.status == 200
                    evaluator_id = evaluator_create.value.json()["id"]

                    page.locator('button[data-tab="assignments"]').click()
                    page.locator("#assignmentsTab").wait_for(state="visible")
                    page.locator("#assignmentList").get_by_text(upload_result["anonymous_code"]).wait_for()
                    page.locator("#assignmentEvaluatorSearch").fill("Synthetic Browser Evaluator")
                    with page.expect_response(
                        lambda response: response.url.startswith(API_URL + "/admin/users?")
                        and "role=EVALUATOR" in response.url
                        and response.request.method == "GET"
                    ) as evaluator_search:
                        page.locator("#searchAssignmentEvaluators").click()
                    assert evaluator_search.value.status == 200
                    assert "1 active evaluator" in page.locator("#assignmentEvaluatorInfo").inner_text()

                    script_id = upload_result["script_id"]
                    page.locator("#evaluator-" + script_id).select_option(evaluator_id)
                    with page.expect_response(
                        lambda response: response.url == API_URL + "/allocations"
                        and response.request.method == "POST"
                    ) as assignment_response:
                        page.locator('[data-assign-script="' + script_id + '"]').click()
                    assert assignment_response.value.status == 200
                    revoke_button = page.locator("[data-revoke-allocation]")
                    revoke_button.wait_for()
                    allocation_id = revoke_button.get_attribute("data-revoke-allocation")
                    assert allocation_id
                    page.once("dialog", lambda dialog: dialog.accept())
                    with page.expect_response(
                        lambda response: response.url == API_URL + "/allocations/" + allocation_id + "/revoke"
                        and response.request.method == "POST"
                    ) as revoke_response:
                        revoke_button.click()
                    assert revoke_response.value.status == 200
                    page.locator("#assignmentList").get_by_text("Unassigned").wait_for()
                    assert not page_errors, f"Master Admin JavaScript errors: {page_errors}"
                    assert "/allocations" in api_paths
                    assert "/allocations/" + allocation_id + "/revoke" in api_paths

                    print(
                        "PostgreSQL Master Admin browser workflow passed: two-channel OTP, "
                        "examination/subject/question setup, multipart PDF upload, separate identity mapping, "
                        "S3 SHA-256 verification, evaluator creation/search, assignment, revocation, "
                        "identity-free responses, and zero browser JavaScript errors."
                    )
                finally:
                    browser.close()
        finally:
            if server is not None:
                server.should_exit = True
            if api_thread is not None:
                api_thread.join(timeout=10)
            if static_server is not None:
                static_server.terminate()
                try:
                    static_server.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    static_server.kill()
                    static_server.wait(timeout=5)
            if object_key:
                try:
                    s3_client.delete_object(Bucket=BUCKET, Key=object_key)
                except Exception:
                    pass
            if bucket_created:
                try:
                    s3_client.delete_bucket(Bucket=BUCKET)
                except Exception:
                    pass
            try:
                api_module.engine.dispose()
            except Exception:
                pass
            fixture_engine.dispose()


if __name__ == "__main__":
    main()
