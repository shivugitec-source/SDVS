#!/usr/bin/env python3
"""Browser-level evaluator UI contract test with a synthetic, mocked API.

This exercises the built React application in Chromium. It deliberately does
not claim a live FastAPI, OTP-provider, or object-storage integration test.
"""
from __future__ import annotations

import json
import subprocess
import sys
import time
from pathlib import Path
from urllib.request import urlopen
from urllib.error import URLError
from urllib.parse import urlparse

from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parents[1]
BASE_URL = "http://127.0.0.1:4173"
API_URL = "http://127.0.0.1:8000"
SCRIPT_ID = "synthetic-script-id"
TOKEN = "synthetic-evaluator-token"
PDF_BYTES = b"%PDF-1.4\n% synthetic browser fixture\n%%EOF\n"


def main() -> None:
    server = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "http.server",
            "4173",
            "--directory",
            str(ROOT / "frontend" / "dist"),
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        for _ in range(40):
            try:
                with urlopen(BASE_URL, timeout=1) as response:
                    if response.status == 200:
                        break
            except (OSError, URLError):
                time.sleep(0.25)
        else:
            raise RuntimeError("Built React application did not start on port 4173.")

        calls: list[dict] = []
        verified_channels: list[str] = []
        requested_email = ""
        next_session_role = "EVALUATOR"
        script_status = "PENDING"
        session_expired = False

        cors_headers = {
            "Access-Control-Allow-Origin": BASE_URL,
            "Access-Control-Allow-Methods": "GET, POST, OPTIONS",
            "Access-Control-Allow-Headers": "Authorization, Content-Type",
            "Vary": "Origin",
        }

        def json_reply(route, payload: dict | list, status: int = 200) -> None:
            route.fulfill(
                status=status,
                body=json.dumps(payload),
                headers={**cors_headers, "Content-Type": "application/json"},
            )

        def handle_api(route) -> None:
            nonlocal requested_email, next_session_role, script_status, session_expired
            request = route.request
            parsed = urlparse(request.url)
            path = parsed.path
            method = request.method.upper()

            if method == "OPTIONS":
                route.fulfill(status=204, headers=cors_headers)
                return

            body = {}
            if request.post_data:
                body = json.loads(request.post_data)

            calls.append(
                {
                    "method": method,
                    "path": path,
                    "authorization": request.headers.get("authorization", ""),
                    "body": body,
                }
            )

            if method == "POST" and path == "/auth/request-otp":
                requested_email = body.get("email", "")
                verified_channels.clear()
                if requested_email not in {"evaluator@example.test", "other-evaluator@example.test"}:
                    json_reply(route, {"detail": "Unknown synthetic account."}, 404)
                    return
                json_reply(
                    route,
                    {
                        "message": "Synthetic verification codes sent.",
                        "email_masked": "ev***@example.test",
                        "phone_masked": "******4321",
                        "expires_in_minutes": 5,
                    },
                )
                return

            if method == "POST" and path == "/auth/verify-otp":
                channel = body.get("channel")
                expected = {"email": "135790", "phone": "246801"}
                if body.get("email") != requested_email or channel not in expected:
                    json_reply(route, {"detail": "Invalid synthetic challenge."}, 400)
                    return
                if body.get("code") != expected[channel]:
                    json_reply(route, {"detail": "Invalid synthetic code."}, 400)
                    return
                if channel == "phone" and "email" not in verified_channels:
                    json_reply(route, {"detail": "Email must be verified first."}, 409)
                    return
                if channel not in verified_channels:
                    verified_channels.append(channel)
                if len(verified_channels) < 2:
                    json_reply(
                        route,
                        {
                            "verified": True,
                            "both_channels_verified": False,
                            "next_channel": "phone" if channel == "email" else "email",
                        },
                    )
                    return
                json_reply(
                    route,
                    {
                        "verified": True,
                        "both_channels_verified": True,
                        "access_token": TOKEN,
                        "token_type": "bearer",
                        "user": {"id": "synthetic-user", "role": next_session_role},
                    },
                )
                return

            if method == "GET" and path == "/evaluator/scripts":
                if session_expired:
                    json_reply(route, {"detail": "Invalid or expired token."}, 401)
                    return
                if request.headers.get("authorization") != f"Bearer {TOKEN}":
                    json_reply(route, {"detail": "Missing evaluator token."}, 401)
                    return
                json_reply(
                    route,
                    [
                        {
                            "script_id": SCRIPT_ID,
                            "anonymous_code": "SDVS-SYNTHETIC-001",
                            "subject_name": "Synthetic Mathematics",
                            "page_count": 1,
                            "status": script_status,
                        }
                    ],
                )
                return

            if method == "GET" and path == f"/evaluator/scripts/{SCRIPT_ID}/questions":
                json_reply(
                    route,
                    [
                        {
                            "id": "synthetic-question-id",
                            "question_number": "1",
                            "max_marks": 10,
                            "rubric": "Synthetic rubric",
                        }
                    ],
                )
                return

            if method == "GET" and path == f"/evaluator/scripts/{SCRIPT_ID}/evaluation":
                json_reply(route, {"id": None, "status": "DRAFT", "marks": []})
                return

            if method == "GET" and path == f"/evaluator/scripts/{SCRIPT_ID}/pdf":
                route.fulfill(
                    status=200,
                    body=PDF_BYTES,
                    headers={
                        **cors_headers,
                        "Content-Type": "application/pdf",
                        "Cache-Control": "no-store, private",
                    },
                )
                return

            if method == "POST" and path == "/evaluations":
                if session_expired:
                    json_reply(route, {"detail": "Invalid or expired token."}, 401)
                    return
                if request.headers.get("authorization") != f"Bearer {TOKEN}":
                    json_reply(route, {"detail": "Missing evaluator token."}, 401)
                    return
                if body.get("script_id") != SCRIPT_ID:
                    json_reply(route, {"detail": "Unexpected script."}, 422)
                    return
                marks = body.get("marks", [])
                if len(marks) != 1 or marks[0].get("marks") != 8.5:
                    json_reply(route, {"detail": "Unexpected synthetic marks."}, 422)
                    return
                json_reply(
                    route,
                    {
                        "id": "synthetic-evaluation-id",
                        "evaluation_id": "synthetic-evaluation-id",
                        "status": "DRAFT",
                        "draft_total": "8.50",
                    },
                )
                return

            if method == "POST" and path == "/evaluations/synthetic-evaluation-id/submit":
                if request.headers.get("authorization") != f"Bearer {TOKEN}":
                    json_reply(route, {"detail": "Missing evaluator token."}, 401)
                    return
                script_status = "SUBMITTED"
                json_reply(
                    route,
                    {
                        "id": "synthetic-evaluation-id",
                        "status": "SUBMITTED",
                        "total_marks": "8.50",
                        "content_sha256": "a" * 64,
                    },
                )
                return

            json_reply(route, {"detail": f"Unexpected API request: {method} {path}"}, 404)

        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True)
            try:
                page = browser.new_page()
                page.set_default_timeout(15000)
                page.on("pageerror", lambda error: print(f"Browser page error: {error}"))
                page.on(
                    "console",
                    lambda message: print(f"Browser console error: {message.text}")
                    if message.type == "error" else None,
                )
                page.route(f"{API_URL}/**", handle_api)
                page.goto(BASE_URL, wait_until="networkidle")

                page.locator('input[type="email"]').fill("Evaluator@Example.Test")
                page.get_by_role("button", name="Send verification codes").click()
                page.get_by_text(
                    "Codes sent to ev***@example.test and ******4321. Expires in 5 minutes.",
                    exact=True,
                ).wait_for()
                page.locator('input[inputmode="numeric"]').fill("135790")
                page.get_by_role("button", name="Verify email").click()
                page.get_by_text(
                    "Email verified. Now verify your registered mobile number."
                ).wait_for()
                page.locator('input[inputmode="numeric"]').fill("246801")
                page.get_by_role("button", name="Verify mobile").click()

                try:
                    page.get_by_role("heading", name="Examination dashboard").wait_for()
                except Exception:
                    print("DEBUG login/dashboard body:", page.locator("body").inner_text())
                    print("DEBUG API calls:", json.dumps(calls, indent=2))
                    raise
                page.get_by_role("button", name="Open evaluation").click()
                page.locator('iframe[title="Anonymous script"]').wait_for()
                page.locator('input[type="number"]').fill("8.5")

                with page.expect_response(
                    lambda response: response.url == f"{API_URL}/evaluations"
                    and response.request.method == "POST"
                ) as draft_response:
                    page.get_by_role("button", name="Save draft").click()
                assert draft_response.value.status == 200

                with page.expect_response(
                    lambda response: response.url
                    == f"{API_URL}/evaluations/synthetic-evaluation-id/submit"
                    and response.request.method == "POST"
                ) as submit_response:
                    page.get_by_role("button", name="Review & submit").click()
                assert submit_response.value.status == 200
                page.get_by_text("Valuation submitted and locked.").wait_for()

                evaluator_calls = list(calls)
                assert any(
                    item["method"] == "GET" and item["path"] == "/evaluator/scripts"
                    for item in evaluator_calls
                )
                assert any(
                    item["method"] == "POST"
                    and item["path"] == "/evaluations/synthetic-evaluation-id/submit"
                    for item in evaluator_calls
                )
                assert all(
                    "/admin/dashboard" not in item["path"]
                    and item["path"] != "/auth/login"
                    for item in evaluator_calls
                )
                assert all(
                    item["authorization"] == f"Bearer {TOKEN}"
                    for item in evaluator_calls
                    if item["path"].startswith("/evaluator/")
                    or item["path"] in {"/evaluations"}
                )

                page.get_by_role("button", name="Sign out").click()
                login_email = page.locator('input[type="email"]')
                login_email.wait_for()
                assert login_email.input_value() == "", "Sign-out must clear the previous evaluator email."
                assert page.get_by_text(
                    "Codes sent to ev***@example.test and ******4321. Expires in 5 minutes.",
                    exact=True,
                ).count() == 0, "Sign-out must clear prior OTP delivery details."

                # Reset the shared synthetic script fixture after the previous submission.
                script_status = "PENDING"

                # An authenticated API 401 clears the evaluator session and private in-memory state.
                expiry_page = browser.new_page()
                expiry_page.set_default_timeout(15000)
                expiry_page.route(f"{API_URL}/**", handle_api)
                expiry_page.goto(BASE_URL, wait_until="networkidle")
                expiry_page.locator('input[type="email"]').fill("evaluator@example.test")
                expiry_page.get_by_role("button", name="Send verification codes").click()
                expiry_page.locator('input[inputmode="numeric"]').fill("135790")
                expiry_page.get_by_role("button", name="Verify email").click()
                expiry_page.get_by_text(
                    "Email verified. Now verify your registered mobile number."
                ).wait_for()
                expiry_page.locator('input[inputmode="numeric"]').fill("246801")
                expiry_page.get_by_role("button", name="Verify mobile").click()
                expiry_page.get_by_role("heading", name="Examination dashboard").wait_for()
                expiry_page.get_by_role("button", name="Open evaluation").click()
                expiry_page.locator('iframe[title="Anonymous script"]').wait_for()
                expiry_page.locator('input[type="number"]').fill("8.5")
                expiry_page.locator("article label textarea").fill("synthetic remark")
                expiry_page.locator("details summary").click()
                expiry_page.locator("details textarea").fill("synthetic private note")

                session_expired = True
                with expiry_page.expect_response(
                    lambda response: response.url == f"{API_URL}/evaluations"
                    and response.request.method == "POST"
                ) as expired_draft_response:
                    expiry_page.get_by_role("button", name="Save draft").click()
                assert expired_draft_response.value.status == 401
                expiry_page.locator('input[type="email"]').wait_for()
                assert expiry_page.locator('input[type="email"]').input_value() == "evaluator@example.test"
                expiry_page.get_by_text(
                    "Your secure session has expired. Sign in again to resume your evaluation."
                ).wait_for()
                assert expiry_page.get_by_text("SDVS-SYNTHETIC-001").count() == 0
                assert expiry_page.get_by_text("synthetic private note").count() == 0

                # Re-authenticate as the same evaluator; the in-memory draft is restored without overwriting it.
                session_expired = False
                expiry_page.get_by_role("button", name="Send verification codes").click()
                expiry_page.locator('input[inputmode="numeric"]').fill("135790")
                expiry_page.get_by_role("button", name="Verify email").click()
                expiry_page.get_by_text(
                    "Email verified. Now verify your registered mobile number."
                ).wait_for()
                expiry_page.locator('input[inputmode="numeric"]').fill("246801")
                expiry_page.get_by_role("button", name="Verify mobile").click()
                expiry_page.locator('iframe[title="Anonymous script"]').wait_for()
                assert expiry_page.locator('input[type="number"]').input_value() == "8.5"
                assert expiry_page.locator("article label textarea").input_value() == "synthetic remark"
                expiry_page.locator("details summary").click()
                assert expiry_page.locator("details textarea").input_value() == "synthetic private note"
                expiry_page.get_by_text(
                    "Secure session restored. Your unsaved marks and notes are still available."
                ).wait_for()

                expiry_page.get_by_role("button", name="Sign out").click()
                expiry_page.locator('input[type="email"]').wait_for()
                assert expiry_page.locator('input[type="email"]').input_value() == ""
                expiry_page.close()

                # A different verified evaluator must not inherit the previous account's in-memory draft.
                switch_page = browser.new_page()
                switch_page.set_default_timeout(15000)
                switch_page.route(f"{API_URL}/**", handle_api)
                switch_page.goto(BASE_URL, wait_until="networkidle")
                switch_page.locator('input[type="email"]').fill("evaluator@example.test")
                switch_page.get_by_role("button", name="Send verification codes").click()
                switch_page.locator('input[inputmode="numeric"]').fill("135790")
                switch_page.get_by_role("button", name="Verify email").click()
                switch_page.get_by_text(
                    "Email verified. Now verify your registered mobile number."
                ).wait_for()
                switch_page.locator('input[inputmode="numeric"]').fill("246801")
                switch_page.get_by_role("button", name="Verify mobile").click()
                switch_page.get_by_role("button", name="Open evaluation").click()
                switch_page.locator('input[type="number"]').fill("8.5")
                switch_page.locator("article label textarea").fill("account-one remark")
                switch_page.locator("details summary").click()
                switch_page.locator("details textarea").fill("account-one private note")

                session_expired = True
                with switch_page.expect_response(
                    lambda response: response.url == f"{API_URL}/evaluations"
                    and response.request.method == "POST"
                ) as switched_expired_response:
                    switch_page.get_by_role("button", name="Save draft").click()
                assert switched_expired_response.value.status == 401
                switch_page.locator('input[type="email"]').wait_for()

                session_expired = False
                switch_page.locator('input[type="email"]').fill("other-evaluator@example.test")
                switch_page.get_by_role("button", name="Send verification codes").click()
                switch_page.locator('input[inputmode="numeric"]').fill("135790")
                switch_page.get_by_role("button", name="Verify email").click()
                switch_page.get_by_text(
                    "Email verified. Now verify your registered mobile number."
                ).wait_for()
                switch_page.locator('input[inputmode="numeric"]').fill("246801")
                switch_page.get_by_role("button", name="Verify mobile").click()
                switch_page.get_by_role("heading", name="Examination dashboard").wait_for()
                switch_page.get_by_role("button", name="Open evaluation").click()
                switch_page.locator('iframe[title="Anonymous script"]').wait_for()
                assert switch_page.locator('input[type="number"]').input_value() == ""
                assert switch_page.locator("article label textarea").input_value() == ""
                switch_page.locator("details summary").click()
                assert switch_page.locator("details textarea").input_value() == ""
                switch_page.close()

                # A fully verified non-evaluator account must not enter the evaluator API.
                next_session_role = "SUPER_ADMIN"
                calls_before_rejected_role = len(calls)
                denied_page = browser.new_page()
                denied_page.set_default_timeout(7000)
                denied_page.route(f"{API_URL}/**", handle_api)
                denied_page.goto(BASE_URL, wait_until="networkidle")
                denied_page.locator('input[type="email"]').fill("evaluator@example.test")
                denied_page.get_by_role("button", name="Send verification codes").click()
                denied_page.locator('input[inputmode="numeric"]').fill("135790")
                denied_page.get_by_role("button", name="Verify email").click()
                denied_page.get_by_text(
                    "Email verified. Now verify your registered mobile number."
                ).wait_for()
                denied_page.locator('input[inputmode="numeric"]').fill("246801")
                denied_page.get_by_role("button", name="Verify mobile").click()
                denied_page.get_by_text("This account is not authorized for evaluator access.").wait_for()
                denied_calls = calls[calls_before_rejected_role:]
                assert not any(
                    item["path"].startswith("/evaluator/")
                    for item in denied_calls
                ), "A non-evaluator account reached evaluator API routes."
                denied_page.close()

                print(
                    "Chromium evaluator workflow passed: two-channel OTP, evaluator-only "
                    "routing, PDF viewer, draft save, immutable submission, and non-evaluator rejection."
                )
            finally:
                browser.close()
    finally:
        server.terminate()
        try:
            server.wait(timeout=5)
        except subprocess.TimeoutExpired:
            server.kill()
            server.wait(timeout=5)


if __name__ == "__main__":
    main()
