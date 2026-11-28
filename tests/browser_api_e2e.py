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
CANDIDATE_NAME = "Synthetic Candidate"
REGISTER_NUMBER = "REG-SYNTH-001"
ANONYMOUS_CODE = "SDVS-E2E-001"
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
            EvaluationScript,
            Examination,
            IdentityMapping,
            Institution,
            Question,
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
            assert address == EMAIL
            otp_codes["email"] = code

        def capture_sms_otp(phone: str, code: str) -> None:
            assert phone == PHONE
            otp_codes["phone"] = code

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
                administrator = User(
                    institution_id=institution.id,
                    username="synthetic-admin",
                    password_hash="unused-otp-test-hash",
                    role=Role.SUPER_ADMIN,
                    active=True,
                )
                db.add_all([evaluator, administrator])
                db.flush()

                db.add(
                    UserProfile(
                        user_id=evaluator.id,
                        full_name="Synthetic Evaluator",
                        email=EMAIL,
                        phone=PHONE,
                        email_verified=False,
                        phone_verified=False,
                    )
                )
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
                db.add_all([question, candidate])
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
                db.add(script)
                db.flush()

                identity_mapping = IdentityMapping(
                    candidate_id=candidate.id,
                    script_id=script.id,
                )
                allocation = Allocation(
                    script_id=script.id,
                    evaluator_id=evaluator.id,
                    active=True,
                )
                db.add_all([identity_mapping, allocation])
                db.commit()

                script_id = script.id
                question_id = question.id
                allocation_id = allocation.id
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
                    page.on("pageerror", lambda error: print(f"Browser page error: {error}"))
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
                    assert set(otp_codes) == {"email", "phone"}, (
                        f"Both synthetic OTP deliveries must be captured; captured channels: {sorted(otp_codes)}."
                    )

                    page.locator('input[inputmode="numeric"]').fill(otp_codes["email"])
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
                        page.locator('input[inputmode="numeric"]').fill(otp_codes["phone"])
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
                if bucket_created:
                    s3_client.delete_bucket(Bucket=BUCKET)
            except Exception:
                pass
            api_module.engine.dispose()
            fixture_engine.dispose()


if __name__ == "__main__":
    main()
