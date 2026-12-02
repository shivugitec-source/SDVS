import assert from "node:assert/strict";
import { access, readFile } from "node:fs/promises";
import test from "node:test";
import vm from "node:vm";
import { parseOtpRequest, parseOtpVerification } from "../frontend/src/auth-contract.mjs";

const html = await readFile(new URL("../docs/index.html", import.meta.url), "utf8");
const pagesWorkflow = await readFile(new URL("../.github/workflows/pages.yml", import.meta.url), "utf8");
const adminHtml = await readFile(new URL("../docs/admin.html", import.meta.url), "utf8");
const backendMain = await readFile(new URL("../backend/app/main.py", import.meta.url), "utf8");
const browserApiE2e = await readFile(new URL("./browser_api_e2e.py", import.meta.url), "utf8");
const browserWorkflow = await readFile(new URL("../.github/workflows/browser-e2e.yml", import.meta.url), "utf8");
const tenantIsolationE2e = await readFile(new URL("./postgres_tenant_isolation_e2e.py", import.meta.url), "utf8");
const tenantIntegrityMigration = await readFile(new URL("../backend/migrations/versions/0005_tenant_integrity.py", import.meta.url), "utf8");
const tenantIntegrityReport = await readFile(new URL("../backend/scripts/report_tenant_integrity.py", import.meta.url), "utf8");
const tenantMigrationVerification = await readFile(new URL("../backend/scripts/verify_tenant_integrity_migration.py", import.meta.url), "utf8");
const migrationVerification = await readFile(new URL("../backend/scripts/verify_migrations.py", import.meta.url), "utf8");
const schemaGuard = await readFile(new URL("../backend/app/schema.py", import.meta.url), "utf8");
const stagingRunbook = await readFile(new URL("../operations/STAGING_RUNBOOK.md", import.meta.url), "utf8");
const validator = html.match(/function hasInvalidMarks\(list\)\s*\{[^\n]*\}/);
assert.ok(validator, "Question mark validation helper is missing.");

const sandbox = {};
vm.runInNewContext(validator[0] + "\nglobalThis.hasInvalidMarks = hasInvalidMarks;", sandbox);
const hasInvalidMarks = sandbox.hasInvalidMarks;

test("unanswered questions remain valid while drafting", () => {
  assert.equal(hasInvalidMarks([{ mark: "", max: 10 }]), false);
});

test("zero, fractional, and maximum-boundary marks are accepted", () => {
  assert.equal(hasInvalidMarks([
    { mark: "0", max: 10 },
    { mark: "5.5", max: 10 },
    { mark: "10", max: 10 }
  ]), false);
});

test("negative and above-maximum marks are rejected", () => {
  assert.equal(hasInvalidMarks([
    { mark: "-0.5", max: 10 },
    { mark: "10.5", max: 10 }
  ]), true);
});

test("non-numeric and non-finite marks are rejected", () => {
  assert.equal(hasInvalidMarks([
    { mark: "abc", max: 10 },
    { mark: "Infinity", max: 10 },
    { mark: "NaN", max: 10 }
  ]), true);
});

test("entered marks require a finite positive question maximum", () => {
  assert.equal(hasInvalidMarks([
    { mark: "0", max: 0 },
    { mark: "2", max: "not-a-number" }
  ]), true);
});

test("demo sample remains wired to IndexedDB storage and retrieval", () => {
  assert.match(html, /id="loadDemoSample"/);
  assert.match(html, /\$\(["']loadDemoSample["']\)\.onclick=loadDemoSample;/);
  assert.match(html, /const raw=atob\(DEMO_PDF_B64\)/);
  assert.match(html, /await putPDF\(id,blob\)/);
  assert.match(html, /indexedDB\.open\('sdvs_files_v2',1\)/);
  assert.match(html, /objectStore\('pdfs'\)\.put\(blob,id\)/);
  assert.match(html, /objectStore\('pdfs'\)\.get\(id\)/);
  assert.match(html, /r\.pdfKey\?await getPDF\(r\.pdfKey\):null/);
});

test("draft and evaluation actions remain connected to persisted state", () => {
  assert.match(html, /\$\('saveDraft'\)\.onclick=\(\)=>saveEvaluation\('Pending'\)/);
  assert.match(html, /\$\('completeEval'\)\.onclick=\(\)=>\{if\(hasInvalidMarks\(questions\)\)/);
  assert.match(html, /function confirmComplete\(\)\{closeModal\(\);saveEvaluation\('Evaluated'\)/);
});

test("JSON export and mobile responsive layout remain available", () => {
  assert.match(html, /sdvs-valuation-export\.json/);
  assert.match(html, /@media\(max-width:650px\)/);
});


const indexedDbFunctions = {
  open: html.match(/function openDB\(\)\{[^\n]*\}/)?.[0],
  put: html.match(/async function putPDF\([^\n]*\}/)?.[0],
  get: html.match(/async function getPDF\([^\n]*\}/)?.[0]
};
for (const [name, source] of Object.entries(indexedDbFunctions)) {
  assert.ok(source, `IndexedDB ${name} implementation is missing.`);
}

function createIndexedDbSandbox({ writeError = false, writeAbort = false, readError = false, readAbort = false, openErrorOnce = false } = {}) {
  const stored = new Map();
  const database = {
    createObjectStore(name) {
      assert.equal(name, "pdfs");
    },
    transaction(name, mode) {
      assert.equal(name, "pdfs");
      const writing = mode === "readwrite";
      const shouldError = writing && writeError;
      const shouldAbort = writing ? writeAbort : readAbort;
      const failure = shouldError
        ? new Error("IndexedDB write failed")
        : shouldAbort
          ? new Error(writing ? "IndexedDB write aborted" : "IndexedDB read aborted")
          : null;
      const transaction = {
        error: failure,
        objectStore(storeName) {
          assert.equal(storeName, "pdfs");
          return {
            put(value, key) {
              if (!shouldError && !shouldAbort) stored.set(key, value);
            },
            get(key) {
              const request = {};
              queueMicrotask(() => {
                if (readError) {
                  request.error = new Error("IndexedDB read failed");
                  request.onerror?.();
                  return;
                }
                if (!readAbort) {
                  request.result = stored.get(key);
                  request.onsuccess?.();
                }
              });
              return request;
            }
          };
        }
      };
      Object.defineProperty(transaction, "oncomplete", {
        set(callback) {
          queueMicrotask(() => {
            if (!shouldError && !shouldAbort) callback?.();
          });
        }
      });
      Object.defineProperty(transaction, "onerror", {
        set(callback) {
          if (shouldError) queueMicrotask(() => callback?.());
        }
      });
      Object.defineProperty(transaction, "onabort", {
        set(callback) {
          if (shouldAbort) queueMicrotask(() => callback?.());
        }
      });
      return transaction;
    }
  };
  let openAttempts = 0;
  const indexedDB = {
    open(name, version) {
      assert.equal(name, "sdvs_files_v2");
      assert.equal(version, 1);
      openAttempts += 1;
      const request = {
        result: database,
        error: openErrorOnce && openAttempts === 1 ? new Error("IndexedDB open failed") : null
      };
      queueMicrotask(() => {
        if (request.error) {
          request.onerror?.();
          return;
        }
        request.onupgradeneeded?.();
        request.onsuccess?.();
      });
      return request;
    }
  };
  const sandbox = { indexedDB, queueMicrotask };
  vm.runInNewContext(
    `let dbPromise;\n${indexedDbFunctions.open}\n${indexedDbFunctions.put}\n${indexedDbFunctions.get}\nglobalThis.api = { putPDF, getPDF };`,
    sandbox
  );
  return { ...sandbox.api, openAttempts: () => openAttempts };
}
test("IndexedDB adapter stores and retrieves PDF bytes", async () => {
  const api = createIndexedDbSandbox();
  const payload = new Uint8Array([37, 80, 68, 70, 45, 49, 46, 55]);
  await api.putPDF("sdvs-demo-script-001", payload);
  const restored = await api.getPDF("sdvs-demo-script-001");
  assert.deepEqual(Array.from(restored), Array.from(payload));
});

test("IndexedDB adapter returns null for a missing PDF key", async () => {
  const api = createIndexedDbSandbox();
  assert.equal(await api.getPDF("missing-script"), null);
});


test("IndexedDB open failures clear the cached promise so later operations can retry", async () => {
  const api = createIndexedDbSandbox({ openErrorOnce: true });
  const payload = new Uint8Array([37, 80, 68, 70, 45, 49, 46, 55]);

  await assert.rejects(api.putPDF("retry-after-open-error", payload), /IndexedDB open failed/);
  await api.putPDF("retry-after-open-error", payload);
  const restored = await api.getPDF("retry-after-open-error");

  assert.deepEqual(Array.from(restored), Array.from(payload));
  assert.equal(api.openAttempts(), 2, "A failed open must not poison the cached database promise.");
});

test("IndexedDB write transaction errors reject the save", async () => {
  const api = createIndexedDbSandbox({ writeError: true });
  await assert.rejects(api.putPDF("write-error", new Uint8Array([1])), /IndexedDB write failed/);
});

test("IndexedDB aborted write transactions reject instead of hanging", async () => {
  const api = createIndexedDbSandbox({ writeAbort: true });
  await assert.rejects(api.putPDF("write-abort", new Uint8Array([1])), /IndexedDB write aborted/);
});

test("IndexedDB read request errors reject the retrieval", async () => {
  const api = createIndexedDbSandbox({ readError: true });
  await assert.rejects(api.getPDF("read-error"), /IndexedDB read failed/);
});

test("IndexedDB aborted read transactions reject instead of hanging", async () => {
  const api = createIndexedDbSandbox({ readAbort: true });
  await assert.rejects(api.getPDF("read-abort"), /IndexedDB read aborted/);
});


test("Pages deployment waits for the fresh artifact to become API-visible", () => {
  const cleanupIndex = pagesWorkflow.indexOf("id: cleanup-artifacts");
  const uploadIndex = pagesWorkflow.indexOf("name: Upload site artifact");
  const waitIndex = pagesWorkflow.indexOf("name: Wait for fresh Pages artifact to become visible");
  const deployIndex = pagesWorkflow.indexOf("name: Deploy to GitHub Pages");
  assert.ok(cleanupIndex >= 0 && cleanupIndex < uploadIndex, "Artifact cleanup must precede upload.");
  assert.ok(uploadIndex >= 0 && uploadIndex < waitIndex, "Artifact visibility polling must follow upload.");
  assert.ok(waitIndex >= 0 && waitIndex < deployIndex, "Artifact visibility polling must precede deployment.");
  assert.ok(pagesWorkflow.includes('core.setOutput("artifact_cutoff", new Date().toISOString())'));
  assert.ok(pagesWorkflow.includes("steps.cleanup-artifacts.outputs.artifact_cutoff"));
  assert.match(pagesWorkflow, /listWorkflowRunArtifacts/);
  assert.ok(pagesWorkflow.includes("Date.parse(artifact.created_at) >= cutoff"));
  assert.ok(pagesWorkflow.includes("attempt <= 20"));
  assert.ok(pagesWorkflow.includes("setTimeout(resolve, 3000)"));
});


test("admin API URL normalization removes a trailing slash", () => {
  const helper = adminHtml.match(/function url\(path\)\{[^}]*\}/)?.[0];
  assert.ok(helper, "Admin API URL helper is missing.");
  const normalization = String.raw`replace(/\/$/,'')`;
  assert.ok(helper.includes(normalization), "API URL helper must remove a trailing slash.");
  assert.equal(adminHtml.split(normalization).length - 1, 3, "All API URL inputs must use the same normalization.");

  const sandbox = {};
  vm.runInNewContext(`let api = "https://api.example.test/"; ${helper}; globalThis.buildUrl = url;`, sandbox);
  assert.equal(sandbox.buildUrl("/health"), "https://api.example.test/health");

  const unconfigured = {};
  vm.runInNewContext(`let api = ""; ${helper}; globalThis.buildUrl = url;`, unconfigured);
  assert.throws(() => unconfigured.buildUrl("/health"), /Set the SDVS API URL first/);
});

test("admin portal preserves master-admin gating, server authorization, and safe session handling", () => {
  assert.ok(adminHtml.includes("if(d.user?.role!=='SUPER_ADMIN')"), "OTP sign-in must reject non-master-admin roles.");
  assert.ok(adminHtml.includes("async function resumeSession(){try{await call('/admin/users?limit=1&offset=0');"), "A saved session must be re-authorized by the backend before showing admin controls.");
  assert.ok(adminHtml.includes("if(token)resumeSession();"), "Saved tokens must pass through the authorization check.");
  assert.ok(adminHtml.includes("function esc(s)"));
  assert.ok(adminHtml.includes("esc(u.name)"));
  assert.ok(adminHtml.includes("esc(u.role)"));
  assert.ok(adminHtml.includes("esc(u.email||'—')"));
  assert.ok(adminHtml.includes("esc(u.phone||'—')"));
  assert.ok(adminHtml.includes("sessionStorage.setItem('sdvs_token',token)"));
  assert.ok(!adminHtml.includes("localStorage.setItem('sdvs_token'"));
  const adminUsersStart = backendMain.indexOf('@app.get("/admin/users")');
  const adminUsersEnd = backendMain.indexOf('@app.post("/admin/users")', adminUsersStart);
  assert.ok(adminUsersStart >= 0 && adminUsersEnd > adminUsersStart);
  assert.match(backendMain.slice(adminUsersStart, adminUsersEnd), /require_roles\("SUPER_ADMIN"\)/);
  assert.ok(backendMain.includes('def admin_create_user(body:AdminUserCreateIn,db:Session=Depends(get_db),user:User=Depends(require_roles("SUPER_ADMIN"))):'));
  assert.ok(backendMain.includes('def admin_set_user_active(user_id:str,active:bool,db:Session=Depends(get_db),user:User=Depends(require_roles("SUPER_ADMIN"))):'));
});

test("Master Admin assignment console uses bounded server pagination and privacy-safe search", () => {
  assert.match(backendMain, /limit: int = Query\(25, ge=1, le=100\)/);
  assert.match(backendMain, /offset: int = Query\(0, ge=0, le=100000\)/);
  assert.match(backendMain, /search: str \| None = Query\(None, max_length=80\)/);
  assert.match(backendMain, /UserProfile\.full_name\.ilike\(pattern\)/);
  assert.match(backendMain, /"has_more": offset \+ len\(items\) < total/);
  assert.ok(adminHtml.includes("assignmentSearch"));
  assert.ok(adminHtml.includes("assignmentPageSize"));
  assert.ok(adminHtml.includes("assignmentPrev"));
  assert.ok(adminHtml.includes("assignmentNext"));
  assert.ok(adminHtml.includes("new URLSearchParams"));
  assert.ok(adminHtml.includes("params.set('search',term)"));
  assert.ok(adminHtml.includes("call('/admin/scripts?'+params.toString())"));
  assert.ok(adminHtml.includes("Array.isArray(page.items)"));
  assert.ok(adminHtml.includes("page.total"));
});

test("Master Admin user management uses bounded institution-scoped pagination and evaluator filtering", () => {
  const start = backendMain.indexOf('@app.get("/admin/users")');
  assert.ok(start >= 0, "Admin user listing route is missing.");
  const end = backendMain.indexOf('@app.post("/admin/users")', start);
  const route = backendMain.slice(start, end);
  assert.match(route, /limit: int = Query\(25, ge=1, le=100\)/);
  assert.match(route, /offset: int = Query\(0, ge=0, le=100000\)/);
  assert.match(route, /search: str \| None = Query\(None, max_length=80\)/);
  assert.match(route, /role: str \| None = Query\(None\)/);
  assert.match(route, /active: bool \| None = Query\(None\)/);
  assert.match(route, /User\.institution_id == user\.institution_id/);
  assert.match(route, /UserProfile\.email\.ilike\(pattern\)/);
  assert.match(route, /"has_more": offset \+ len\(items\) < total/);
  assert.ok(adminHtml.includes("userSearch"));
  assert.ok(adminHtml.includes("userPageSize"));
  assert.ok(adminHtml.includes("userPrev"));
  assert.ok(adminHtml.includes("userNext"));
  assert.ok(adminHtml.includes("call('/admin/users?'+params.toString())"));
  assert.ok(adminHtml.includes("assignmentEvaluatorSearch"));
  assert.ok(adminHtml.includes("role:'EVALUATOR',active:'true'"));
  assert.ok(adminHtml.includes("limit:'100',offset:'0'"));
});

test("embedded fictional sample PDF decodes to the expected anonymous one-page script", () => {
  const match = html.match(/const DEMO_PDF_B64="([A-Za-z0-9+/=]+)"/);
  assert.ok(match, "Embedded demo PDF payload is missing.");
  const bytes = Buffer.from(match[1], "base64");
  assert.equal(bytes.subarray(0, 5).toString("ascii"), "%PDF-", "Sample payload must decode as a PDF.");
  const pdfSource = bytes.toString("latin1");
  assert.match(pdfSource, /\/Type\s*\/Page\b/, "Sample PDF must contain a page object.");
  for (const marker of [
    "SDVS DEMONSTRATION ANSWER SCRIPT",
    "Anonymous Script Code: SDVS-DEMO-001",
    "Subject: Mathematics",
    "Synthetic sample only. Not a real candidate script."
  ]) {
    assert.ok(pdfSource.includes(marker), `Sample PDF is missing expected fictional content: ${marker}`);
  }
});


test("JSON export excludes raw PDF payload while preserving anonymous valuation data", async () => {
  const binding = html.match(/\$\('exportAll'\)\.onclick=\(\)=>\{[\s\S]*?\};/);
  assert.ok(binding, "JSON export handler is missing.");

  const button = {};
  let exportedBlob;
  let downloaded;
  let clicked = false;
  const anchor = {
    set href(value) { this._href = value; },
    get href() { return this._href; },
    set download(value) { downloaded = value; },
    click() { clicked = true; }
  };
  const sandbox = {
    records: [{
      id: "sdvs-demo-script-001",
      code: "SDVS-DEMO-001",
      fileData: "data:application/pdf;base64,SHOULD_NOT_EXPORT",
      pdfKey: "sdvs-demo-script-001",
      subject: "Mathematics (Demo)",
      status: "Evaluated",
      total: 8,
      questions: [{ name: "Question 1", mark: "8", max: 10 }]
    }],
    Blob,
    URL: {
      createObjectURL(blob) { exportedBlob = blob; return "blob:sdvs-test"; },
      revokeObjectURL() {}
    },
    document: { createElement(tag) { assert.equal(tag, "a"); return anchor; } },
    toast() {},
    $: id => id === "exportAll" ? button : {}
  };

  vm.runInNewContext(binding[0], sandbox);
  button.onclick();

  assert.equal(downloaded, "sdvs-valuation-export.json");
  assert.equal(clicked, true);
  assert.ok(exportedBlob, "Export must create a JSON blob.");
  const exported = JSON.parse(await exportedBlob.text());
  assert.equal(exported.system, "SDVS local prototype");
  assert.equal(exported.records[0].code, "SDVS-DEMO-001");
  assert.equal(exported.records[0].status, "Evaluated");
  assert.equal(exported.records[0].total, 8);
  assert.equal(Object.hasOwn(exported.records[0], "fileData"), false);
  assert.ok(!JSON.stringify(exported).includes("SHOULD_NOT_EXPORT"));
});


test("demo sample loader stores one anonymous PDF and ignores duplicate loads", async () => {
  const loader = html.match(/async function loadDemoSample\(\)\{[\s\S]*?\n\}/)?.[0];
  assert.ok(loader, "Demo sample loader implementation is missing.");
  const payload = html.match(/const DEMO_PDF_B64="([A-Za-z0-9+/=]+)"/)?.[1];
  assert.ok(payload, "Embedded demo PDF payload is missing.");

  const records = [];
  const stored = [];
  const state = { persistCalls: 0, opened: [], messages: [] };
  const sandbox = {
    records,
    DEMO_PDF_B64: payload,
    atob: value => Buffer.from(value, "base64").toString("binary"),
    Uint8Array,
    Blob,
    putPDF: async (id, blob) => stored.push({ id, blob }),
    persist: () => { state.persistCalls += 1; },
    toast: message => state.messages.push(message),
    openRecord: id => state.opened.push(id),
    console
  };

  vm.runInNewContext(`${loader}\nglobalThis.runDemoSample = loadDemoSample;`, sandbox);
  await sandbox.runDemoSample();

  assert.equal(stored.length, 1);
  assert.equal(stored[0].id, "sdvs-demo-script-001");
  assert.equal(stored[0].blob.type, "application/pdf");
  const pdf = Buffer.from(await stored[0].blob.arrayBuffer());
  assert.equal(pdf.subarray(0, 5).toString("ascii"), "%PDF-");
  assert.equal(records.length, 1);
  assert.equal(records[0].id, "sdvs-demo-script-001");
  assert.equal(records[0].pdfKey, records[0].id);
  assert.equal(records[0].code, "SDVS-DEMO-001");
  assert.equal(records[0].subject, "Mathematics (Demo)");
  assert.equal(records[0].status, "Pending");
  assert.equal(records[0].demo, true);
  assert.equal(records[0].questions.length, 3);
  assert.equal(Object.hasOwn(records[0], "fileData"), false);
  assert.equal(state.persistCalls, 1);
  assert.deepEqual(state.opened, ["sdvs-demo-script-001"]);

  await sandbox.runDemoSample();
  assert.equal(stored.length, 1, "Duplicate loading must not overwrite the stored PDF.");
  assert.equal(records.length, 1, "Duplicate loading must not create another record.");
  assert.equal(state.persistCalls, 1, "Duplicate loading must not rewrite the record.");
  assert.deepEqual(state.opened, ["sdvs-demo-script-001"]);
  assert.match(state.messages.at(-1), /already loaded/i);
});


const backendWorkflow = await readFile(new URL("../.github/workflows/backend-ci.yml", import.meta.url), "utf8");
const demoWorkflow = await readFile(new URL("../.github/workflows/demo-ci.yml", import.meta.url), "utf8");

test("GitHub Actions use Node 24-compatible action majors", () => {
  const requiredActions = [
    [backendWorkflow, ["actions/checkout@v7", "actions/setup-python@v7"]],
    [demoWorkflow, ["actions/checkout@v7", "actions/setup-python@v7", "actions/setup-node@v7"]],
    [pagesWorkflow, [
      "actions/checkout@v7",
      "actions/configure-pages@v6",
      "actions/github-script@v9",
      "actions/upload-pages-artifact@v5",
      "actions/deploy-pages@v5"
    ]]
  ];

  for (const [workflow, actions] of requiredActions) {
    for (const action of actions) {
      assert.ok(workflow.includes(`uses: ${action}`), `Workflow must use ${action}.`);
    }
  }
});


test("backend and demo workflows retain bounded, superseding CI execution", () => {
  for (const workflow of [backendWorkflow, demoWorkflow]) {
    assert.ok(workflow.includes("group: ${{ github.workflow }}-${{ github.ref }}"));
    assert.ok(workflow.includes("cancel-in-progress: true"));
  }
  assert.match(backendWorkflow, /\n  validate:\n    runs-on: ubuntu-latest\n    timeout-minutes: 15\n/);
  assert.match(demoWorkflow, /\n  validate-demo:\n    runs-on: ubuntu-latest\n    timeout-minutes: 10\n/);
});

const evaluatorApp = await readFile(new URL("../frontend/src/App.tsx", import.meta.url), "utf8");
const evaluatorAuthContract = await readFile(new URL("../frontend/src/auth-contract.mjs", import.meta.url), "utf8");

test("React evaluator uses the backend's two-channel OTP authentication contract", () => {
  assert.match(evaluatorApp, /request\(['"]\/auth\/request-otp['"]/);
  assert.match(evaluatorApp, /request\(['"]\/auth\/verify-otp['"]/);
  assert.match(evaluatorApp, /channel, code: otp/);
  assert.match(evaluatorApp, /parseOtpVerification/);
  assert.match(evaluatorApp, /parseOtpRequest\(await response\.json\(\)\)/);
  assert.match(evaluatorAuthContract, /result\.both_channels_verified/);
  assert.match(evaluatorAuthContract, /result\.next_channel/);
  assert.doesNotMatch(evaluatorApp, /request\(['"]\/auth\/login['"]/);
  assert.doesNotMatch(evaluatorApp, /setPassword|setUsername/);
});

test("evaluator displays masked OTP delivery destinations and expiry", () => {
  assert.match(evaluatorApp, /setOtpDelivery\(\{\s*email: result\.emailMasked,\s*phone: result\.phoneMasked,\s*expiresInMinutes: result\.expiresInMinutes\s*\}\)/);
  assert.match(evaluatorApp, /otpDelivery\.email/);
  assert.match(evaluatorApp, /otpDelivery\.phone/);
  assert.match(evaluatorApp, /otpDelivery\.expiresInMinutes/);
  assert.match(evaluatorApp, /role="status"/);
});

test("evaluator dashboard only reads evaluator-authorized script routes", () => {
  assert.match(evaluatorApp, /request\(['"]\/evaluator\/scripts['"]/);
  assert.doesNotMatch(evaluatorApp, /request\(['"]\/admin\/dashboard['"]/);
  assert.match(evaluatorApp, /script\.status !== 'SUBMITTED'/);
});

test("evaluator checks PDF HTTP status and content type before displaying it", () => {
  assert.match(evaluatorApp, /request\('\/evaluator\/scripts\/'.*'\/pdf'\)/);
  assert.match(evaluatorApp, /if \(!pdfResponse\.headers\.get\('content-type'\)\?\.includes\('application\/pdf'\)\)/);
  assert.match(evaluatorApp, /URL\.revokeObjectURL/);
});

test("OTP request parser accepts the backend's complete delivery response", () => {
  assert.deepEqual(
    parseOtpRequest({
      message: "Verification codes sent.",
      email_masked: "ev***@example.test",
      phone_masked: "******1234",
      expires_in_minutes: 5
    }),
    {
      message: "Verification codes sent.",
      emailMasked: "ev***@example.test",
      phoneMasked: "******1234",
      expiresInMinutes: 5
    }
  );
});

test("OTP request parser rejects malformed or incomplete delivery responses", () => {
  assert.throws(() => parseOtpRequest(null), /invalid OTP request response/);
  assert.throws(
    () => parseOtpRequest({
      message: "Sent",
      email_masked: "ev***@example.test",
      phone_masked: "******1234"
    }),
    /incomplete OTP request response/
  );
  assert.throws(
    () => parseOtpRequest({
      message: "Sent",
      email_masked: "",
      phone_masked: "******1234",
      expires_in_minutes: 5
    }),
    /incomplete OTP request response/
  );
  assert.throws(
    () => parseOtpRequest({
      message: "Sent",
      email_masked: "ev***@example.test",
      phone_masked: "******1234",
      expires_in_minutes: 0
    }),
    /incomplete OTP request response/
  );
});

test("OTP response parser accepts the backend's first-channel response", () => {
  assert.deepEqual(
    parseOtpVerification({ verified: true, both_channels_verified: false, next_channel: "phone" }),
    { kind: "challenge", nextChannel: "phone" }
  );
});

test("OTP response parser accepts a bearer token only after both channels verify", () => {
  const result = parseOtpVerification({
    verified: true,
    both_channels_verified: true,
    access_token: "synthetic-test-token",
    token_type: "bearer",
    user: { role: "EVALUATOR" }
  });
  assert.equal(result.kind, "authenticated");
  assert.equal(result.accessToken, "synthetic-test-token");
  assert.equal(result.tokenType, "bearer");
  assert.equal(result.user.role, "EVALUATOR");
});

test("OTP response parser rejects malformed or premature session responses", () => {
  assert.throws(
    () => parseOtpVerification({ verified: true, both_channels_verified: false }),
    /invalid next verification channel/
  );
  assert.throws(
    () => parseOtpVerification({
      verified: true, both_channels_verified: false, next_channel: "phone", access_token: "premature"
    }),
    /before both channels/
  );
  assert.throws(
    () => parseOtpVerification({
      verified: true, both_channels_verified: true, access_token: "token", token_type: "bearer"
    }),
    /incomplete authenticated session/
  );
  assert.throws(
    () => parseOtpVerification({ verified: false, both_channels_verified: false, next_channel: "phone" }),
    /invalid OTP verification response/
  );
});

test("evaluator workspace rejects other roles before storing the bearer token", () => {
  const roleGuard = evaluatorApp.indexOf("if (result.user.role !== 'EVALUATOR')");
  const tokenStore = evaluatorApp.indexOf("setToken(result.accessToken)");
  assert.ok(roleGuard >= 0 && tokenStore > roleGuard, "Role authorization must precede token storage.");
  assert.match(evaluatorApp, /This account is not authorized for evaluator access/);
});

test("script-list failures are not overwritten by a successful-login message", () => {
  assert.match(evaluatorApp, /async function load\(auth = token\): Promise<boolean>/);
  assert.match(evaluatorApp, /const scriptsLoaded = await load\(result\.accessToken\);/);
  assert.match(evaluatorApp, /if \(scriptsLoaded && canResume && active\)/);
  assert.match(evaluatorApp, /else if \(scriptsLoaded\)/);
});

test("evaluator sign-out revokes the PDF and clears all account-scoped in-memory state", () => {
  const clearEvaluationState = evaluatorApp.match(/function clearEvaluationState\(\) \{[\s\S]*?\n  \}/)?.[0];
  const signOut = evaluatorApp.match(/function signOut\(\) \{[\s\S]*?\n  \}/)?.[0];
  assert.ok(clearEvaluationState, "Evaluator workspace cleanup helper is missing.");
  assert.ok(signOut, "Evaluator sign-out handler is missing.");

  const calls = [];
  const sandbox = {
    pdf: "blob:synthetic-pdf",
    URL: { revokeObjectURL: value => calls.push(["revoke", value]) },
    setPdf: value => calls.push(["pdf", value]),
    setToken: value => calls.push(["token", value]),
    setEmail: value => calls.push(["email", value]),
    setSessionEmail: value => calls.push(["sessionEmail", value]),
    setSessionExpired: value => calls.push(["sessionExpired", value]),
    setActive: value => calls.push(["active", value]),
    setScripts: value => calls.push(["scripts", JSON.stringify(value)]),
    setQuestions: value => calls.push(["questions", JSON.stringify(value)]),
    setMarks: value => calls.push(["marks", JSON.stringify(value)]),
    setRemarks: value => calls.push(["remarks", JSON.stringify(value)]),
    setNotes: value => calls.push(["notes", JSON.stringify(value)]),
    setOtpStage: value => calls.push(["otpStage", value]),
    setOtpRequested: value => calls.push(["otpRequested", value]),
    setOtpDelivery: value => calls.push(["otpDelivery", value]),
    setOtp: value => calls.push(["otp", value]),
    setMsg: value => calls.push(["msg", value])
  };

  vm.runInNewContext(clearEvaluationState + "\n" + signOut + "\nglobalThis.runSignOut = signOut;", sandbox);
  sandbox.runSignOut();

  assert.deepEqual(calls, [
    ["revoke", "blob:synthetic-pdf"],
    ["pdf", ""],
    ["active", null],
    ["scripts", "[]"],
    ["questions", "[]"],
    ["marks", "{}"],
    ["remarks", "{}"],
    ["notes", "{}"],
    ["token", ""],
    ["email", ""],
    ["sessionEmail", ""],
    ["sessionExpired", false],
    ["otpStage", "email"],
    ["otpRequested", false],
    ["otpDelivery", null],
    ["otp", ""],
    ["msg", ""]
  ]);
});

test("backend keeps password login disabled and evaluator routes role-protected", () => {
  assert.match(backendMain, /@app\.post\("\/auth\/login", response_model=TokenOut\)[\s\S]*?HTTPException\(410/);
  assert.match(backendMain, /@app\.post\("\/auth\/request-otp"\)/);
  assert.match(backendMain, /@app\.post\("\/auth\/verify-otp"\)/);
  for (const route of [
    '@app.get("/evaluator/scripts")',
    '@app.get("/evaluator/scripts/{script_id}/questions")',
    '@app.get("/evaluator/scripts/{script_id}/evaluation")',
    '@app.get("/evaluator/scripts/{script_id}/pdf")'
  ]) {
    const start = backendMain.indexOf(route);
    assert.ok(start >= 0, `Missing evaluator route: ${route}`);
    assert.match(backendMain.slice(start, start + 350), /require_roles\("EVALUATOR"\)/);
  }
});


test("Master Admin assignment console uses the paginated script, allocation, and revocation APIs", () => {
  assert.match(adminHtml, /data-tab="assignments"/);
  assert.match(adminHtml, /async function loadAssignments\(resetPage=false\)/);
  assert.ok(adminHtml.includes("call('/admin/scripts?'+params.toString())"));
  assert.ok(adminHtml.includes("loadAssignmentEvaluators"));
  assert.ok(adminHtml.includes("call('/admin/users?'+params.toString())"));
  assert.ok(adminHtml.includes("call('/allocations'"));
  assert.ok(adminHtml.includes("call('/allocations/'+encodeURIComponent(allocationId)+'/revoke'"));
  assert.match(adminHtml, /data-assign-script/);
  assert.match(adminHtml, /data-revoke-allocation/);
  assert.match(adminHtml, /esc\(script\.anonymous_code\)/);
  assert.match(adminHtml, /esc\(allocation\.evaluator_name/);
  assert.ok(adminHtml.includes("assignmentPrev"));
  assert.ok(adminHtml.includes("assignmentNext"));
});

test("admin script listing is super-admin-only, institution-scoped, and excludes candidate identity", () => {
  const start = backendMain.indexOf('@app.get("/admin/scripts")');
  assert.ok(start >= 0, "Admin script listing route is missing.");
  const end = backendMain.indexOf('@app.post("/examinations")', start);
  const route = backendMain.slice(start, end);
  assert.match(route, /require_roles\("SUPER_ADMIN"\)/);
  assert.match(route, /EvaluationScript\.institution_id == user\.institution_id/);
  assert.match(route, /Allocation\.active\.is_\(True\)/);
  assert.doesNotMatch(route, /IdentityMapping|register_number|Candidate\(/);
});

test("Master Admin static element bindings resolve to declared DOM IDs", () => {
  const referenced = [...adminHtml.matchAll(/\$\(['"]([^'"]+)['"]\)/g)].map(([, id]) => id);
  const declared = new Set([...adminHtml.matchAll(/\bid=["']([^"']+)["']/g)].map(([, id]) => id));
  const missing = [...new Set(referenced)].filter(id => !declared.has(id));
  assert.deepEqual(missing, [], "Master Admin references missing DOM IDs: " + missing.join(", "));
  assert.match(adminHtml, /id="searchAssignmentEvaluators"/);
});

test("admin API status messages render untrusted response text without HTML interpretation", () => {
  const helper = adminHtml.match(/function message\(el,text,error=false\)\{[^}]*\}/)?.[0];
  assert.ok(helper, "Admin status message helper is missing.");
  const target = { children: [], replaceChildren(node) { this.children = [node]; } };
  const sandbox = {
    document: { createElement(tag) { assert.equal(tag, "div"); return {}; } },
    $(id) { assert.equal(id, "loginStatus"); return target; }
  };
  vm.runInNewContext(helper + "\nglobalThis.renderMessage = message;", sandbox);
  const payload = "<img src=x onerror=alert(1)>";
  sandbox.renderMessage("loginStatus", payload, true);
  assert.equal(target.children.length, 1);
  assert.equal(target.children[0].textContent, payload);
  assert.equal(target.children[0].className, "status err");
  assert.equal(target.children[0].innerHTML, undefined);
});


const deploymentGuide = await readFile(new URL("../docs/DEPLOYMENT.md", import.meta.url), "utf8");
const renderBlueprint = await readFile(new URL("../render.yaml", import.meta.url), "utf8");

test("deployment guide reflects the implemented PostgreSQL migration and role model", () => {
  assert.match(deploymentGuide, /does \*\*not\*\* currently have a verified hosted FastAPI deployment/i);
  for (const revision of ["0001_initial", "0002_immutability", "0003_runtime_identity_guards", "0004_active_alloc_unique", "0005_tenant_integrity"]) {
    assert.ok(deploymentGuide.includes(revision), `Deployment guide must document migration ${revision}.`);
  }
  assert.match(deploymentGuide, /sdvs_migrator/);
  assert.match(deploymentGuide, /sdvs_app/);
  assert.match(deploymentGuide, /check_schema_parity\.py/);
  assert.match(deploymentGuide, /verify_runtime_privileges\.py/);
  assert.match(deploymentGuide, /connected browser workflow is also exercised against FastAPI, PostgreSQL, and private S3-compatible storage/i);
  assert.match(deploymentGuide, /examination\/subject\/question setup, PDF intake, evaluator creation\/search, assignment, and revocation/i);
  assert.match(deploymentGuide, /connected React evaluator workflow.*exercised in CI against synthetic FastAPI\/PostgreSQL\/S3 services/s);
  assert.match(deploymentGuide, /separate connected Master Admin workflow covers examination setup, PDF intake, evaluator management, assignment, and revocation/i);
  assert.doesNotMatch(deploymentGuide, /evaluation workspace is not yet a complete end-to-end institutional workflow/i);
  assert.doesNotMatch(deploymentGuide, /console manages existing uploaded scripts; examination creation, subject\/question setup, and script upload remain separate API\/operator workflows/i);
  assert.match(deploymentGuide, /Do not create paid or external cloud resources.*without explicit project-owner approval/s);
  assert.doesNotMatch(deploymentGuide, /Base\.metadata\.create_all.*still used at startup/i);
  assert.doesNotMatch(deploymentGuide, /versioned database migrations must be added/i);
});

test("Render blueprint requires manual deployment and disables bootstrap by default", () => {
  assert.match(renderBlueprint, /^\s*autoDeploy: false$/m);
  assert.match(renderBlueprint, /key: DEV_BOOTSTRAP\s+value: "false"/);
  assert.match(renderBlueprint, /key: DATABASE_URL\s+sync: false/);
  assert.match(renderBlueprint, /restricted sdvs_app connection string/i);
  assert.doesNotMatch(renderBlueprint, /shivugitec@gmail\.com|Shivanand/);
});


test("Master Admin examination setup uses institution-scoped examination and subject APIs", () => {
  assert.match(adminHtml, /data-tab="examinations"/);
  assert.match(adminHtml, /id="examSelect"/);
  assert.match(adminHtml, /id="subjectSelect"/);
  assert.match(adminHtml, /id="questionNumber"/);
  assert.match(adminHtml, /loadExaminations\(preselectId=''/);
  assert.match(adminHtml, /call\('\/examinations\?'/);
  assert.match(adminHtml, /call\('\/examinations\/'\+encodeURIComponent\(examId\)\+'\/subjects/);
  assert.match(adminHtml, /call\('\/subjects\/'\+encodeURIComponent\(subjectId\)\+'\/questions'/);
  assert.match(backendMain, /@app\.get\("\/examinations"\)/);
  assert.match(backendMain, /@app\.get\("\/examinations\/\{exam_id\}\/subjects"\)/);
  assert.match(backendMain, /require_roles\("SUPER_ADMIN", "EXAM_CONTROLLER"\)/);
});

test("question creation serializes updates and enforces the subject maximum marks", () => {
  const start = backendMain.indexOf('@app.post("/subjects/{subject_id}/questions")');
  assert.ok(start >= 0, "Question creation route is missing.");
  const end = backendMain.indexOf('@app.get("/subjects/{subject_id}/questions")', start);
  const route = backendMain.slice(start, end);
  assert.match(route, /with_for_update\(\)/);
  assert.match(route, /func\.sum\(Question\.max_marks\)/);
  assert.match(route, /Question\.question_number == question_number/);
  assert.match(route, /Question number already exists for this subject/);
  assert.match(route, /Total question maximum marks cannot exceed the subject maximum marks/);
  assert.match(route, /require_roles\("SUPER_ADMIN", "EXAM_CONTROLLER", "CHIEF_EXAMINER"\)/);
});

test("Master Admin PDF intake uses multipart FormData and requires a redaction acknowledgement", () => {
  assert.match(adminHtml, /opts\.body instanceof FormData/);
  assert.match(adminHtml, /form\.append\('candidate_name'/);
  assert.match(adminHtml, /form\.append\('register_number'/);
  assert.match(adminHtml, /form\.append\('file',file\)/);
  assert.match(adminHtml, /call\('\/scripts\/upload'/);
  assert.match(adminHtml, /uploadRedacted/);
  assert.match(adminHtml, /does not automatically redact names, register numbers or handwriting/i);
  assert.match(backendMain, /candidate_name: str = Form\(\.\.\.\)/);
  assert.match(backendMain, /register_number: str = Form\(\.\.\.\)/);
});


test("connected PostgreSQL evaluator workflow covers concurrent sessions, draft/submit races, and revocation locking", () => {
  assert.match(browserApiE2e, /SECOND_EMAIL/);
  assert.match(browserApiE2e, /ThreadPoolExecutor/);
  assert.match(browserApiE2e, /update_barrier = threading\.Barrier\(2\)/);
  assert.match(browserApiE2e, /submit_barrier = threading\.Barrier\(2\)/);
  assert.match(browserApiE2e, /pg_stat_activity/);
  assert.match(browserApiE2e, /wait_event_type = 'Lock'/);
  assert.match(browserApiE2e, /persisted_evaluation\.content_hash == persisted_digest/);
  assert.match(browserApiE2e, /assert not browser_errors/);
});

test("script access validates the full institution hierarchy and filters foreign evaluator joins", () => {
  assert.match(backendMain, /def get_script_for_institution\(/);
  assert.match(backendMain, /EvaluationScript\.institution_id == institution_id/);
  assert.match(backendMain, /Examination\.institution_id == institution_id/);
  assert.match(backendMain, /get_script_for_institution\(db, allocation\.script_id, user\.institution_id\)/);
  assert.match(backendMain, /get_script_for_institution\(db, script_id, user\.institution_id\)/);
  assert.match(backendMain, /User\.institution_id == user\.institution_id/);
});

test("PostgreSQL tenant-isolation regression is executed in connected CI", () => {
  assert.match(browserWorkflow, /tests\/postgres_tenant_isolation_e2e\.py/);
  assert.match(tenantIsolationE2e, /sdvs_app/);
  assert.match(tenantIsolationE2e, /FIXTURE_DATABASE_URL/);
  assert.match(tenantIsolationE2e, /foreign_evaluator_name not in scripts\.text/);
  assert.match(tenantIsolationE2e, /storage_reads == \[\]/);
  assert.match(tenantIsolationE2e, /Database-level/);
});

test("tenant integrity migration refuses legacy violations and installs startup-verified triggers", () => {
  assert.match(tenantIntegrityMigration, /Tenant integrity migration refused/);
  assert.match(tenantIntegrityMigration, /IS DISTINCT FROM/);
  assert.match(tenantIntegrityMigration, /sdvs_validate_script_tenant/);
  assert.match(tenantIntegrityMigration, /sdvs_validate_allocation_tenant/);
  assert.match(tenantIntegrityMigration, /sdvs_validate_evaluation_tenant/);
  assert.match(tenantIntegrityMigration, /sdvs_validate_identity_mapping_tenant/);
  assert.match(tenantIntegrityMigration, /sdvs_validate_question_mark_tenant/);
  assert.match(tenantIntegrityMigration, /sdvs_validate_audit_event_tenant/);
  assert.match(schemaGuard, /trg_sdvs_tenant_script/);
  assert.match(schemaGuard, /trg_sdvs_tenant_audit_event/);
  assert.match(backendWorkflow, /verify_tenant_integrity_migration\.py/);
  assert.match(backendWorkflow, /report_tenant_integrity\.py/);
});

test("tenant migration preflight is read-only and tests no-rewrite failure behavior", () => {
  assert.match(tenantIntegrityReport, /SET TRANSACTION READ ONLY/);
  assert.match(tenantIntegrityReport, /question_marks/);
  assert.match(tenantIntegrityReport, /audit_events/);
  assert.match(tenantMigrationVerification, /Tenant integrity migration refused/);
  assert.match(tenantMigrationVerification, /_assert_violations_unchanged/);
  assert.match(tenantMigrationVerification, /_cleanup/);
});

test("PostgreSQL prevents insertion of new marks after submission", () => {
  assert.match(tenantIntegrityMigration, /BEFORE INSERT OR UPDATE OR DELETE ON question_marks/);
  assert.match(tenantIntegrityMigration, /FOR UPDATE/);
  assert.match(migrationVerification, /INSERT INTO question_marks/);
  assert.match(migrationVerification, /immutable submitted marks/);
});


test("PostgreSQL tenant-trigger benchmark uses isolated fixture and restricted runtime roles", async () => {
  const benchmark = await readFile(
    new URL("../backend/scripts/benchmark_tenant_integrity.py", import.meta.url),
    "utf8"
  );
  assert.match(backendWorkflow, /Benchmark PostgreSQL tenant-integrity triggers with restricted runtime role/);
  assert.match(backendWorkflow, /FIXTURE_DATABASE_URL:/);
  assert.ok(backendWorkflow.includes("python scripts/benchmark_tenant_integrity.py"));
  assert.ok(benchmark.includes('runtime_url.username != "sdvs_app"'));
  assert.ok(benchmark.includes('fixture_url.username != "sdvs_migrator"'));
  assert.match(benchmark, /ThreadPoolExecutor/);
  assert.match(benchmark, /Barrier/);
  assert.match(benchmark, /CI-only microbenchmark; not a production capacity or SLO result/);
});

test("PostgreSQL backup/restore rehearsal preserves migrations, triggers, data, and restricted-role access", async () => {
  const backupRestore = await readFile(
    new URL("../backend/scripts/verify_backup_restore.py", import.meta.url),
    "utf8"
  );
  const stepName = "name: Verify PostgreSQL backup and restore with migrator and runtime roles";
  const stepStart = backendWorkflow.indexOf(stepName);
  const stepEnd = backendWorkflow.indexOf("name: Run backend authorization integration tests", stepStart);
  assert.ok(stepStart >= 0 && stepEnd > stepStart, "Backup/restore rehearsal must run before backend integration tests.");
  const step = backendWorkflow.slice(stepStart, stepEnd);

  assert.match(backupRestore, /pg_dump/);
  assert.match(backupRestore, /pg_restore/);
  assert.match(backupRestore, /--single-transaction/);
  assert.match(backupRestore, /verify_migrations\.py/);
  assert.match(backupRestore, /verify_runtime_privileges\.py/);
  assert.ok(backupRestore.includes('"rm", "--force"'));
  assert.match(backupRestore, /render_as_string\(hide_password=False\)/);
  assert.match(backupRestore, /EXPECTED_REVISION = "0005_tenant_integrity"/);
  assert.match(backupRestore, /EXPECTED_TRIGGERS/);
  assert.match(backupRestore, /production_data_used/);
  assert.ok(backupRestore.includes('runtime_url.username != "sdvs_app"'));
  assert.ok(backupRestore.includes('fixture_url.username != "sdvs_migrator"'));
  assert.ok(step.includes("POSTGRES_CONTAINER_ID: ${{ job.services.postgres.id }}"));
  assert.ok(step.includes("POSTGRES_PASSWORD: sdvs-ci-only"));
  assert.ok(step.includes("FIXTURE_DATABASE_URL:"));
  assert.ok(step.includes("DATABASE_URL:"));
  assert.ok(step.includes("python scripts/verify_backup_restore.py"));
});


test("recovery rehearsal restores PostgreSQL and private PDF objects across independent disposable services", async () => {
  const recoveryScript = await readFile(
    new URL("../backend/scripts/verify_backup_restore.py", import.meta.url),
    "utf8"
  );
  const recoveryWorkflow = await readFile(
    new URL("../.github/workflows/backend-ci.yml", import.meta.url),
    "utf8"
  );

  assert.ok(recoveryScript.includes('"127.0.0.1::5432"'));
  assert.ok(recoveryScript.includes('"pg_isready", "-h", "127.0.0.1", "-p", "5432"'));
  assert.match(recoveryScript, /pg_control_system\(\)/);
  assert.match(recoveryScript, /independent_postgresql_cluster/);
  assert.match(recoveryScript, /R2_RESTORE_ENDPOINT_URL/);
  assert.match(recoveryScript, /independent_s3_service/);
  assert.match(recoveryScript, /object_storage_restore/);
  assert.match(recoveryScript, /database_pdf_sha256/);
  assert.match(recoveryWorkflow, /Start isolated rclone S3-compatible restore service/);
  assert.match(recoveryWorkflow, /R2_RESTORE_ENDPOINT_URL: http:\/\/127\.0\.0\.1:9001/);
  assert.match(recoveryWorkflow, /docker rm --force sdvs-rclone-s3 sdvs-rclone-s3-restore/);
});


test("GitHub Pages dashboard exposes current PR #49 status and staging release gates", () => {
  assert.match(html, /data-view="project"/);
  assert.match(html, /id="projectView"/);
  assert.match(html, /\['dashboard','scripts','valuation','reports','project'\]/);
  assert.match(html, /PR #49 checks/);
  assert.match(html, /Backend, demo and browser PR workflows passed/);
  assert.match(html, /PR #49 adds regression coverage for clearing the previous evaluator workspace when a different account signs in/);
  assert.match(html, /PR checks and post-merge main checks: backend, demo and browser/);
  assert.match(html, /Pages is redeployed separately when docs or the Pages workflow changes/);
  assert.match(html, /Three PR checks and three post-merge main workflows passed for PR #49/);
  assert.doesNotMatch(html, /Four workflows passed for PR #45/);
  assert.match(html, /Application validation baseline: main SHA 9b1b9fe539e72930d591586c763fd1ded4ffa35e/);
  assert.match(html, /PR #48 expired-session recovery remains latest evaluator behavior change/);
  assert.match(html, /Main before this dashboard update/);
  assert.match(html, /Controlled staging and recovery runbook/);
  assert.match(html, /masked email\/mobile destinations and OTP expiry/i);
  assert.match(html, /76873661d8fc · Expired-session recovery and draft preservation/);
  assert.match(html, /9b1b9fe539e72930d591586c763fd1ded4ffa35e/);
  assert.match(html, /9b1b9fe539e72930d591586c763fd1ded4ffa35e ↗/);
  assert.match(html, /Evaluator sign-out session cleanup/);
  assert.match(html, /Expired-session recovery and draft preservation/);
  assert.match(html, /Account-switch regression coverage/);
  assert.match(html, /Latest regression coverage/);
  assert.match(html, /Local browser storage only/);
  assert.match(html, /https:\/\/github\.com\/shivugitec-source\/SDVS\/pull\/44/);
  assert.match(html, /https:\/\/github\.com\/shivugitec-source\/SDVS\/pull\/49/);
  assert.match(html, /https:\/\/github\.com\/shivugitec-source\/SDVS\/pull\/42/);
  assert.match(html, /https:\/\/github\.com\/shivugitec-source\/SDVS\/pull\/48/);
  assert.match(html, /https:\/\/github\.com\/shivugitec-source\/SDVS\/issues\/40/);
  assert.match(html, /No hosted API or institutional DB verified/);
  assert.match(html, /Live email \+ SMS OTP delivery/);
  assert.match(html, /Independent database \+ object recovery/);
  assert.match(html, /static browser prototype/);
  assert.match(html, /must not be used for real candidate data/);
  assert.doesNotMatch(html, /PR #45|4d3168fa|b86552e43613|31edfaa47f5f8490dcea8840881e658d18f2c1ee/);
});


test("evaluator preserves same-account drafts but clears them before a different account signs in", () => {
  assert.match(evaluatorApp, /response\.status === 401 && auth/);
  assert.match(evaluatorApp, /expireSession\(\);/);
  assert.match(evaluatorApp, /Your secure session has expired\. Sign in again to resume your evaluation\./);
  const expireSession = evaluatorApp.match(/function expireSession\(\) \{[\s\S]*?\n  \}/)?.[0];
  assert.ok(expireSession, "Expired-session handler is missing.");
  assert.doesNotMatch(expireSession, /setActive|setScripts|setQuestions|setMarks|setRemarks|setNotes/);
  assert.match(evaluatorApp, /const canResume = sessionExpired && sessionEmail === normalizedEmail/);
  const clearBeforeSwitch = evaluatorApp.indexOf("if (sessionExpired && !canResume) clearEvaluationState();");
  const updateIdentity = evaluatorApp.indexOf("setSessionEmail(normalizedEmail);", clearBeforeSwitch);
  const storeToken = evaluatorApp.indexOf("setToken(result.accessToken);", updateIdentity);
  assert.ok(clearBeforeSwitch >= 0 && updateIdentity > clearBeforeSwitch && storeToken > updateIdentity,
    "A different account must clear the previous workspace before its identity or token is stored.");
  assert.match(evaluatorApp, /Your unsaved marks and notes are still available/);
});

test("staging runbook defines repository-root and backend-relative command paths", () => {
  assert.match(stagingRunbook, /commands in this section are written relative to the repository's `backend\/` directory/i);
  assert.match(stagingRunbook, /cd backend/);
  assert.match(stagingRunbook, /alembic -c backend\/alembic\.ini/);
  assert.match(stagingRunbook, /python backend\/scripts\//);
  assert.match(stagingRunbook, /backend\/sql\/provision_roles\.sql/);
  assert.match(stagingRunbook, /from `backend\/`, use `sql\/provision_roles\.sql`/);
});

test("staging runbook command targets exist in the repository", async () => {
  const targets = [
    ["backend/sql/provision_roles.sql", "../backend/sql/provision_roles.sql"],
    ["python scripts/verify_runtime_privileges.py", "../backend/scripts/verify_runtime_privileges.py"],
    ["python scripts/check_schema_parity.py", "../backend/scripts/check_schema_parity.py"],
    ["python scripts/report_tenant_integrity.py", "../backend/scripts/report_tenant_integrity.py"],
  ];

  for (const [command, path] of targets) {
    assert.ok(stagingRunbook.includes(command), `Runbook command is missing: ${command}`);
    await access(new URL(path, import.meta.url));
  }

  await access(new URL("../backend/alembic.ini", import.meta.url));
  await access(new URL("../README.md", import.meta.url));
});
