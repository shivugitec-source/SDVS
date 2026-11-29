# Shivashirwad Digital Valuation System (SDVS)

MVP starter scaffold for anonymous, question-wise university examination valuation.

## Included
- FastAPI backend with SQLAlchemy and PostgreSQL configuration
- Institution-scoped users and starter role checks
- Examination, subject, question, script, allocation and evaluation endpoints
- Question-wise mark validation and server-side total calculation
- Draft saving and submission locking
- Audit event records
- React/Vite evaluator interface with English/Kannada toggle
- Docker Compose development environment

## Product surfaces and their boundaries

SDVS contains separate browser and service components. They are not interchangeable:

1. **Offline browser prototype (docs/index.html)** — the GitHub Pages dashboard uses fictional sample data and browser-local IndexedDB. It does not authenticate to the FastAPI API or read institutional records.
2. **Static master-admin client (docs/admin.html)** — this page is a browser-based API client for master-admin OTP sign-in and administrative endpoints. It requires an operator to configure the URL of a separately hosted HTTPS API. Publishing this HTML file to GitHub Pages does not deploy that API; no live backend is currently deployed or verified.
3. **Connected evaluator frontend (frontend/)** — the React/Vite application implements the two-channel email/mobile OTP flow and calls evaluator API routes. CI compiles it with TypeScript and Vite, but the build is not a deployment. A live evaluator session against a hosted API has not been verified.
4. **Backend API (backend/)** — the FastAPI service contains authentication, authorization, valuation and storage endpoints. The repository workflows do not deploy this service. It requires a separately configured HTTPS host, persistent PostgreSQL, private object storage and OTP delivery providers.

The GitHub Pages workflow publishes only docs/. It publishes the offline dashboard prototype and the static master-admin client, but it does not deploy the React evaluator frontend or FastAPI backend. The dashboard prototype remains browser-local; the admin page cannot operate without a separately deployed API. Do not enter real student data in the prototype.

## Local development

1. Copy `.env.example` to `.env` and replace every placeholder.
2. Generate three distinct database passwords, for example with `openssl rand -hex 32`: `POSTGRES_PASSWORD`, `SDVS_MIGRATOR_PASSWORD`, and `SDVS_APP_PASSWORD`. Keep them different.
3. Replace `JWT_SECRET`, `OTP_SECRET`, bootstrap credentials, and any SMTP/Twilio placeholders.
4. Start PostgreSQL, role provisioning, migrations, and API with `docker compose up --build`.
5. Start the connected evaluator frontend: `cd frontend && npm ci && npm run dev`.
6. The evaluator frontend defaults to `http://localhost:8000` for its API. Set `VITE_API_URL` when using a different local API address; never put credentials or secrets in Vite variables.
7. API documentation: `http://localhost:8000/docs`; frontend: `http://localhost:5173`.

Compose deliberately separates database credentials:

- `devs` is the bootstrap PostgreSQL administrator. Only the short-lived `provision` service receives its password.
- `sdvs_migrator` is a non-superuser owner of the SDVS schema and is used only by the Alembic migration service.
- `sdvs_app` is the API runtime role. It has application DML privileges but no schema DDL, trigger administration, or Alembic version-table mutation.

The API container does not receive the bootstrap or migrator passwords. The migration container does not receive the bootstrap or runtime passwords.

## Database migrations and PostgreSQL roles

PostgreSQL schema changes are versioned with Alembic. Revision 0001 creates the initial relational schema; revision 0002 installs valuation immutability triggers; revision 0003 installs database guards for user identity, credentials, roles, and profile contact fields; revision 0004 adds a partial unique index allowing at most one active allocation per script/evaluator pair while retaining inactive history; revision 0005 installs tenant-integrity triggers for scripts, allocations, evaluations, identity mappings, question marks, and audit events, and makes tenant-defining parent references immutable. Revision 0004 fails closed if duplicate active pairs already exist. Revision 0005 runs a six-category legacy-data preflight and fails closed without rewriting rows when tenant inconsistencies remain.

### Separate database roles

| Role | Purpose | Privileges |
|---|---|---|
| `devs` | Bootstrap administrator used only for provisioning | Database administration; never used by API or migration services |
| `sdvs_migrator` | Alembic migration identity and schema owner | Non-superuser DDL on the SDVS `public` schema |
| `sdvs_app` | FastAPI runtime identity | Required application DML; no schema DDL or trigger administration |

The `provision` service executes `backend/sql/provision_roles.sql` as the bootstrap administrator. It creates or updates the two service roles, removes role memberships, transfers existing SDVS objects in the dedicated `public` schema to `sdvs_migrator`, and configures grants/default privileges. Review this script before using it against a database that contains non-SDVS objects. The manual SQL companion `backend/sql/immutability_postgres.sql` contains the valuation immutability triggers and user/profile identity guards; Alembic remains the authoritative versioned deployment path. Revision 0004 installs the active-allocation unique index. Revision 0005 installs the tenant-integrity triggers and immutable tenant-parent guards; `python scripts/report_tenant_integrity.py` is a read-only preflight for legacy data.

After every migration, `backend/migrations/env.py` grants runtime DML to `sdvs_app` and reapplies sensitive-table restrictions:

- `sdvs_app` receives table-level UPDATE on `users` because PostgreSQL requires it for the API's `SELECT ... FOR UPDATE` row locks. A database trigger rejects changes to user IDs, institution, username, password hashes, or roles; only `active` may change.
- `sdvs_app` receives table-level UPDATE on `user_profiles` for the same row-lock requirement. A database trigger rejects changes to profile IDs, names, email addresses, and phone numbers; only the email/phone verification flags may change.
- Audit events are readable and insertable but cannot be updated or deleted by the runtime role.
- `alembic_version` is readable by the API but cannot be modified by it.
- The runtime role cannot create schema objects, own application tables, or disable valuation triggers.

Alembic refuses to run unless connected as the non-superuser `sdvs_migrator` schema owner. PostgreSQL API startup refuses to run unless connected as the restricted `sdvs_app` role and verifies the expected grants, current Alembic head, enabled valuation/identity/tenant-integrity triggers, and the active-allocation unique index.

### Fresh Compose database

Run `docker compose up --build`. Compose starts PostgreSQL, provisions the three-role model, applies `alembic upgrade head` as `sdvs_migrator`, and only then starts the API as `sdvs_app`.

### Existing Compose volume

If an older volume was initialized with a previous `devs` password, `POSTGRES_PASSWORD` must initially match the password already stored in PostgreSQL. Start the database, connect with `docker compose exec db psql -U devs -d devs`, rotate the password using the interactive `\password devs` command, then update `POSTGRES_PASSWORD` in `.env` to that new value. Do not leave the old development password in place.

The provisioning service is idempotent and transfers ownership of existing objects in the dedicated `public` schema to `sdvs_migrator`. Take a verified backup and inspect custom objects before running it on an existing or shared database.

### Adopting a pre-Alembic PostgreSQL database

Do not let the normal migration service run against an unversioned legacy database before checking parity. Before the maintenance window, query duplicate active allocations while the current application is available:

```sql
SELECT script_id, evaluator_id, COUNT(*)
FROM allocations
WHERE active IS TRUE
GROUP BY script_id, evaluator_id
HAVING COUNT(*) > 1;
```

Revoke each affected script/evaluator pair through the authorized `POST /allocations/{allocation_id}/revoke` endpoint. Then:

1. Stop application writes, take a verified backup, and confirm that it can be restored.
2. Start only PostgreSQL: `docker compose up -d db`.
3. Provision roles and transfer schema ownership: `docker compose run --rm provision`.
4. Run the read-only parity check as `sdvs_migrator`: `docker compose run --rm migrate python scripts/check_schema_parity.py`.
5. Continue only if the checker reports an exact match to the `0001_initial` baseline. Repeat the duplicate-active-allocation query under the write freeze; if any pair remains, stop and resolve it through the authorized revocation workflow before continuing.
6. Run `docker compose run --rm migrate alembic stamp 0001_initial`, then apply all remaining revisions with `docker compose run --rm migrate alembic upgrade head`.
7. Start the application: `docker compose up --build`.

Migration 0004 repeats the duplicate check and fails closed without modifying allocation rows. Migration 0005 repeats the six-category tenant-integrity preflight inside its transaction and aborts without changing legacy rows or advancing the revision if violations remain. If the schema-parity or tenant-integrity check reports any difference, stop. Do not stamp the database to hide drift; prepare and review a data-preserving forward migration for that schema first.

### Production migration procedure

Provision the roles as a controlled database-administration step. Run `alembic upgrade head` with `DATABASE_URL` set to the `sdvs_migrator` connection, then run `python scripts/verify_runtime_privileges.py` with `DATABASE_URL` set to `sdvs_app`. The API must receive only the runtime connection string; never inject bootstrap or migration credentials into the API process.

SQLite remains a local-development-only path and may create its schema from ORM metadata, including the partial active-allocation unique index. PostgreSQL API startup does not call `Base.metadata.create_all`; it requires the current Alembic head and validates the runtime role, enabled valuation/identity/tenant-integrity triggers, and active-allocation unique index.

The initial revision's downgrade drops SDVS tables and is destructive. CI exercises downgrade only against its disposable PostgreSQL service; do not use `alembic downgrade base` as a production rollback procedure. Production requires a separately reviewed backup/restore and forward-migration plan.

## Security and production-readiness notice

This is a development MVP scaffold, not a production-certified examination system. Do not use real candidate data until institutional identity and MFA review, private encrypted object storage, upload malware scanning, audit archival, privacy/retention review, security testing, production database adoption, and disaster-recovery validation are complete. Five versioned migrations and database-level valuation, identity, and tenant-integrity protections exist in source and CI, but have not been adopted on an institutional database. CI also rehearses a synthetic PostgreSQL and private-object restore across separate disposable services on one runner; this is not production disaster-recovery certification and does not verify independent infrastructure, WAL/point-in-time recovery, or institutional recovery procedures.

Local development defaults to filesystem-backed PDF storage. An S3-compatible private-object adapter is implemented and exercised against disposable CI services, but no production Cloudflare R2 bucket or hosted API is configured. PDF metadata removal does not redact names or other identifiers visibly written on scanned pages. The sample dashboard must not be treated as live examination statistics until connected to an authorised deployment.

## Authentication and master administrator

The authentication API now supports two-channel OTP sign-in:
1. User enters their registered Gmail/email address.
2. SDVS sends one six-digit OTP to that email using Gmail SMTP.
3. SDVS sends a separate six-digit OTP to the registered mobile number through Twilio.
4. Both codes must be verified in the same sign-in challenge before a JWT is issued.

Master administrator endpoints (JWT role SUPER_ADMIN):
- POST /admin/users — provision a user with full name, email, E.164 mobile number and role.
- GET /admin/users — list institution users and verification status.
- PATCH /admin/users/{user_id}/active?active=false — deactivate/reactivate a user.
- POST /auth/request-otp — request both OTPs using {"email":"person@example.com"}.
- POST /auth/verify-otp — verify one channel using {"email":"person@example.com","channel":"email|phone","code":"123456"}. Repeat for the other channel; token is returned only after both codes from that challenge are correct.

Allocation management (SUPER_ADMIN or EXAM_CONTROLLER):
- POST /allocations — create or return the existing active script/evaluator assignment. The database enforces at most one active row for each pair.
- POST /allocations/{allocation_id}/revoke — revoke all active historical rows for the same script/evaluator pair after in-flight evaluator operations release their locks.

### Required deployment configuration
- Set DEV_BOOTSTRAP=1 only for the first controlled bootstrap, and configure BOOTSTRAP_USERNAME, BOOTSTRAP_PASSWORD, BOOTSTRAP_NAME, BOOTSTRAP_EMAIL, and BOOTSTRAP_PHONE. The bootstrap account receives SUPER_ADMIN.
- Configure Gmail SMTP with a Google App Password (not your Gmail account password): SMTP_HOST=smtp.gmail.com, SMTP_PORT=587, SMTP_USER, SMTP_PASSWORD, SMTP_FROM.
- Configure Twilio SMS with TWILIO_ACCOUNT_SID, TWILIO_AUTH_TOKEN, and TWILIO_FROM_NUMBER. Mobile numbers must be in international E.164 format, e.g. +919876543210.
- Set unique random JWT_SECRET and OTP_SECRET. Never commit actual credentials or OTP values.
- Set DEV_BOOTSTRAP=0 after the master administrator has been provisioned.

**Deployment dependency:** OTP delivery, account storage and JWT issuance require the FastAPI backend to be deployed on a secure HTTPS host with persistent PostgreSQL storage and these secrets configured. Do not expose SMTP/Twilio credentials in frontend JavaScript or GitHub Pages.
