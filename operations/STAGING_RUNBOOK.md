# SDVS Controlled Staging Runbook

**Status:** execution procedure; not production approval  
**Applies to:** a dedicated, non-production SDVS environment  
**Data rule:** synthetic candidate, institution, evaluator and examination records only

This runbook turns the staging gate in [issue #40](https://github.com/shivugitec-source/SDVS/issues/40) into an operator-executable sequence. It does not provision cloud resources, create accounts, store credentials, or authorize real examination data.

## 1. Entry criteria and change record

Before starting, the environment owner must record:

- Release commit SHA and container image digests.
- Staging API HTTPS origin, DNS/TLS owner and deployment operator.
- Dedicated PostgreSQL instance/database and private object bucket.
- Separate SMTP and SMS test-provider credentials, held only in the deployment secret manager.
- Named staging test accounts for at least two institutions, one SUPER_ADMIN, one EXAM_CONTROLLER and two EVALUATOR users.
- Backup destination, restore destination, retention settings and recovery operator.
- Approved maintenance window, rollback/forward-fix decision owner and incident contact.

Do not proceed if staging shares production credentials, database, object bucket, OTP sender identity, or candidate data. Do not put secret values in GitHub issues, pull requests, logs, shell history, screenshots or this repository.

Record a release manifest:

| Field | Value |
|---|---|
| SDVS commit SHA | |
| API image digest | |
| Frontend artifact digest | |
| Alembic revision before / after | |
| PostgreSQL version | |
| Object-store provider / region | |
| Deployment timestamp (UTC) | |
| Operator / approver | |

## 2. Release and configuration checks

1. Select an immutable commit SHA; do not deploy a moving branch name.
2. **Understand the current CI boundary before recording release evidence.** On the current repository workflows, CI compiles and tests the backend, exercises PostgreSQL migrations/privileges and disposable storage recovery, installs the locked React dependencies, runs the TypeScript/Vite production build, and executes browser integration tests. It does **not** currently build and publish an immutable backend container image, publish a versioned evaluator frontend artifact, or run a dependency/container/artifact vulnerability scanner. A green CI result therefore does not prove image provenance, artifact publication, or vulnerability scanning. Before staging, the release operator must build the backend image and frontend bundle from the selected immutable SHA in the approved build environment, record the image digest and frontend bundle/archive SHA-256, scan dependencies and release artifacts with institution-approved tools, and retain scanner names/versions, scan-database timestamp, findings, and formally accepted exceptions in the release evidence. Do not treat an unperformed scan as a pass or waive findings outside the institution's security policy.
3. Confirm TLS certificate validity, DNS, ingress limits, upload size limits and outbound connectivity to the staging OTP providers.
4. Configure secrets outside source control. Use distinct random values for database bootstrap, `SDVS_MIGRATOR_PASSWORD`, `SDVS_APP_PASSWORD`, `JWT_SECRET`, `OTP_SECRET`, SMTP and Twilio credentials.
5. Keep bootstrap administration disabled after the initial controlled account provisioning (`DEV_BOOTSTRAP=0`).
6. Confirm private object storage is enabled and required by staging configuration (`REQUIRE_R2=1` when using the R2 adapter). Do not accept a silent fallback to local filesystem storage in a multi-instance staging deployment.
7. Confirm the API receives only the `sdvs_app` database credential. The migration job receives only `sdvs_migrator`; only the short-lived provisioning operation may receive the database bootstrap credential.

Do not expose any secret through frontend build-time variables, browser JavaScript, public Pages, or CI artifacts.

## 3. Database adoption and migration gate

**Command working directory:** Commands in this section are written relative to the repository's `backend/` directory, which contains `alembic.ini` and `scripts/`. Before running `alembic ...` or `python scripts/...`, change to `backend/` (`cd backend` from the repository root). If you must remain at the repository root, use `alembic -c backend/alembic.ini ...` and `python backend/scripts/...` instead. The provisioning SQL path below is repository-root-relative (`backend/sql/provision_roles.sql`); from `backend/`, use `sql/provision_roles.sql`. Set `DATABASE_URL` only for the role required by each step, and never include its value in captured evidence.

For a fresh disposable staging database:

1. Provision the restricted database roles using the reviewed `backend/sql/provision_roles.sql` procedure.
2. Run Alembic migrations as `sdvs_migrator` with `alembic upgrade head`.
3. Run `python scripts/verify_runtime_privileges.py` using the `sdvs_app` connection.
4. Confirm the API starts using only `sdvs_app` and validates the current Alembic head, required grants, valuation/identity/tenant-integrity triggers and active-allocation unique index.

For an existing or sanitized legacy database, do not apply migrations until all of the following are completed:

1. Stop application writes and take a database backup.
2. Prove that the backup restores into an isolated database.
3. Run `python scripts/check_schema_parity.py` as `sdvs_migrator`; require an exact match to the `0001_initial` baseline before stamping.
4. Run `python scripts/report_tenant_integrity.py` as a read-only preflight and review all six integrity categories.
5. Check duplicate active script/evaluator pairs using the query in the repository README and resolve them only through the authorized allocation-revocation workflow.
6. Stop on any schema mismatch, duplicate active pair or tenant-integrity violation. Do not stamp over drift, delete rows, disable triggers or manually rewrite tenant IDs to force migration success.
7. Only after written approval of the reviewed preflight, follow the existing-database adoption procedure in the README, then apply the remaining Alembic revisions.

Capture migration stdout/stderr, revision before/after, preflight reports and runtime privilege verification. Never include connection strings or passwords in the evidence bundle.

## 4. Two-channel OTP and session tests

Use only synthetic staging accounts and provider test credentials.

- Request an OTP for a registered staging account and confirm email and SMS arrive through the intended channels.
- Verify each code against the same challenge; confirm a JWT is not issued after only one channel succeeds.
- Confirm wrong, expired, replayed and cross-challenge codes are rejected.
- Verify resend, rate-limit, lockout and provider-failure behavior against the documented policy; record observed behavior and any policy gap.
- Confirm JWT expiry is enforced and deactivated users cannot continue authenticated operations.
- Confirm OTPs, secrets and full contact details are not written to application logs or returned in API errors.

Do not copy OTP values, phone numbers, email addresses or bearer tokens into issue comments or test reports.

## 5. Synthetic evaluator lifecycle and isolation

Create two synthetic institutions with separate users and records. Exercise:

1. SUPER_ADMIN provisions users and verifies institution membership.
2. EXAM_CONTROLLER creates examination/subject/question/script records and assigns scripts.
3. Two evaluators authenticate independently and access only their allocated scripts.
4. Evaluators save drafts, submit marks, and verify server-side mark bounds and total calculation.
5. Confirm submitted valuations cannot be modified through normal APIs or direct runtime-role SQL.
6. Confirm audit events are recorded and cannot be updated/deleted by the runtime role.
7. Attempt cross-institution reads and writes through every relevant API surface and with the restricted database runtime role. All unauthorized attempts must fail without disclosing the other institution's records.
8. Upload and retrieve synthetic PDFs; verify private object access, authorization, size limits and content-type handling.

Capture test case IDs and pass/fail outcomes, not candidate-like personal information.

## 6. Backup and restore rehearsal

A successful CI restore on disposable services is not a substitute for this staging rehearsal.

1. Take a PostgreSQL backup using the approved staging backup mechanism.
2. Record backup start/end time, size, encryption status and checksum.
3. Back up the private object bucket or the required object versions using the approved mechanism.
4. Restore database and objects into separate, isolated restore targets. Do not overwrite the active staging environment.
5. Verify Alembic revision, institution/user counts, synthetic valuation totals, audit records, object keys and PDF checksums.
6. Run a read-only API smoke test against the restored database and object store.
7. Record measured RPO and RTO. Compare them with institution-approved targets.
8. Have a second operator review the restore evidence and cleanup plan.

A same-provider or same-region restore does not prove geographic disaster recovery. WAL/point-in-time recovery, cross-region replication and independent-account recovery must be tested separately if they are part of the institution's required recovery objectives.

## 7. Exit criteria

Staging is accepted only when all conditions are true:

- Release SHA and artifact digests are recorded and traceable.
- Migration and tenant-integrity preflights are clean and retained.
- API uses the restricted runtime database identity.
- Two-channel OTP and session controls pass with staging providers.
- Evaluator lifecycle, immutability and cross-institution isolation pass.
- Private PDF storage and authorization pass.
- Database and object restore succeeds, with measured RPO/RTO meeting approved targets.
- Security, privacy/retention, monitoring, alerting and incident-response gaps are documented and accepted.
- A designated institutional owner signs off the staging evidence.

Any failed security, tenant-isolation, migration, OTP, or restore check is a release blocker. Record the exact failing test and logs with secrets redacted, repair the cause, redeploy a new immutable SHA, and repeat the affected tests plus regression suite.

## 8. Evidence checklist

- [ ] Release manifest and artifact digests
- [ ] Sanitized configuration review (no secret values)
- [ ] Schema parity and tenant-integrity reports
- [ ] Alembic migration and runtime privilege evidence
- [ ] OTP delivery, expiry and rejection test results
- [ ] Evaluator lifecycle and immutability test results
- [ ] Cross-institution isolation test results
- [ ] Private PDF upload/retrieval evidence
- [ ] Database and object restore checksums
- [ ] Measured RPO/RTO and independent review
- [ ] Security/privacy/retention review
- [ ] Institutional staging acceptance

**Production gate:** staging acceptance is necessary but not sufficient for production. Production additionally requires an approved operational owner, production security review, institution-specific privacy/retention policy, production-grade independent recovery, monitoring/on-call coverage, and explicit institutional authorization.
