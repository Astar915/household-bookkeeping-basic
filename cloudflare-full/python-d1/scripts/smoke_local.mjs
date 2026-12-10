import { createHash, randomUUID } from "node:crypto";
import { execSync } from "node:child_process";
import { fileURLToPath } from "node:url";
import path from "node:path";

const origin = process.env.HOUSEHOLD_LOCAL_WORKER_URL || "http://127.0.0.1:8789";
const parsedOrigin = new URL(origin);
if (!new Set(["127.0.0.1", "localhost", "[::1]"]).has(parsedOrigin.hostname)) {
  throw new Error("This smoke script only permits a loopback Worker URL.");
}

const scriptDir = path.dirname(fileURLToPath(import.meta.url));
const cloudflareDir = path.resolve(scriptDir, "../..");
const uid = randomUUID().replaceAll("-", "");
const isolatedUid = randomUUID().replaceAll("-", "");
const suffix = uid.slice(0, 8);
const sessionToken = `${randomUUID().replaceAll("-", "")}${randomUUID().replaceAll("-", "")}`;
const csrfToken = randomUUID().replaceAll("-", "");
const secondDeviceToken = `${randomUUID().replaceAll("-", "")}${randomUUID().replaceAll("-", "")}`;
const secondDeviceCsrf = randomUUID().replaceAll("-", "");
const isolatedSessionToken = `${randomUUID().replaceAll("-", "")}${randomUUID().replaceAll("-", "")}`;
const isolatedCsrf = randomUUID().replaceAll("-", "");
const hash = (value) => createHash("sha256").update(value).digest("hex");
const timestamp = () => new Date().toISOString();
const futureDueDate = new Date(Date.now() + 2 * 24 * 60 * 60 * 1000).toISOString().slice(0, 10);
  const hasConfigRevision = (value) => {
    const revision = String(value?.revision ?? "");
    const configRevision = String(value?.configRevision ?? "");
    return Boolean(revision && (configRevision === revision || configRevision.startsWith(`${revision}:`)));
  };

function d1(sql) {
  if (/"/.test(sql)) throw new Error("Smoke SQL must not contain double quotes.");
  // On Windows, Wrangler's --command value must be quoted as one cmd.exe arg.
  // Every interpolated SQL value here is generated locally from hex characters.
  execSync(
    `pnpm exec wrangler d1 execute DB --local --config python-d1/wrangler.local.jsonc --command="${sql}"`,
    { cwd: cloudflareDir, stdio: "ignore", timeout: 30_000 },
  );
}

const cookie = `hh_session=${sessionToken}; hh_csrf=${csrfToken}`;
const baseHeaders = { Origin: origin, Cookie: cookie, "X-CSRF-Token": csrfToken };

async function request(route, init = {}) {
  const response = await fetch(new URL(route, origin), {
    ...init,
    headers: { ...baseHeaders, ...(init.headers || {}) },
  });
  const type = response.headers.get("content-type") || "";
  const payload = type.includes("json") ? await response.json() : new Uint8Array(await response.arrayBuffer());
  if (!response.ok) {
    const reason = payload && typeof payload === "object" ? payload.error || payload.message : "";
    throw new Error(`${route} returned HTTP ${response.status}${reason ? `: ${reason}` : ""}`);
  }
  return { response, payload };
}

async function runAction(action, data = {}, opId = randomUUID()) {
  let job = await request("/api/action", {
    method: "POST", headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ action, data, opId }),
  });
  for (let attempt = 0; attempt < 60 && ["queued", "running"].includes(job.payload.state); attempt++) {
    await new Promise((resolve) => setTimeout(resolve, 250));
    job = await request(`/api/job?id=${encodeURIComponent(opId)}`);
  }
  if (job.payload.state !== "done") {
    throw new Error(`${action} ended in state ${job.payload.state}: ${job.payload.message || job.payload.result?.error || "no details"}`);
  }
  return job.payload.result;
}

async function main() {
  // Refuse to seed D1 unless the isolated local Worker is already serving.
  const health = await request("/__internal/health", { headers: { Cookie: "", Origin: "" } });
  if (!health.payload?.ok) throw new Error("Local D1 health check failed.");

  const now = timestamp();
  const expires = new Date(Date.now() + 24 * 60 * 60 * 1000).toISOString();
  const login = `codex-local-${suffix}`;
  const isolatedLogin = `codex-isolated-${suffix}`;
  const sql = [
    `INSERT INTO cloud_users(id,github_login,github_id,created_at) VALUES('${uid}','${login}','local-${uid}','${now}')`,
    `INSERT INTO cloud_sessions(token_hash,user_id,csrf_hash,expires_at,created_at) VALUES('${hash(sessionToken)}','${uid}','${hash(csrfToken)}','${expires}','${now}')`,
    `INSERT INTO cloud_sessions(token_hash,user_id,csrf_hash,expires_at,created_at) VALUES('${hash(secondDeviceToken)}','${uid}','${hash(secondDeviceCsrf)}','${expires}','${now}')`,
    `INSERT INTO user_state_roots(user_id,revision,manifest_json,updated_at) VALUES('${uid}','0','{}','${now}')`,
    `INSERT INTO cloud_users(id,github_login,github_id,created_at) VALUES('${isolatedUid}','${isolatedLogin}','local-${isolatedUid}','${now}')`,
    `INSERT INTO cloud_sessions(token_hash,user_id,csrf_hash,expires_at,created_at) VALUES('${hash(isolatedSessionToken)}','${isolatedUid}','${hash(isolatedCsrf)}','${expires}','${now}')`,
    `INSERT INTO user_state_roots(user_id,revision,manifest_json,updated_at) VALUES('${isolatedUid}','0','{}','${now}')`,
  ].join("; ");

  let seeded = false;
  try {
    // Even a partially applied local SQL command will be cleaned up.
    seeded = true;
    d1(sql);

    const session = await request("/api/session");
    if (session.payload.user?.id !== uid) throw new Error("Synthetic session was not accepted.");
    const initialRevision = await request("/api/workspace/revision");
    if (initialRevision.payload.revision !== "0"
        || !hasConfigRevision(initialRevision.payload)
        || !initialRevision.payload.serverTime) {
      throw new Error("The lightweight workspace revision endpoint returned invalid metadata.");
    }

    const initialWorkspace = await request("/api/workspace?lang=zh-CN");
    const overviewKeys = [
      "cash", "cards", "creditHistory", "repaymentPlans", "recurring", "assets",
      "balanceSheet", "profit", "reports", "settings", "food", "eaten", "foodGroups",
      "foodReview", "transactions", "validation", "preferences", "backups",
    ];
    if (overviewKeys.some((key) => !Object.hasOwn(initialWorkspace.payload, key))) {
      throw new Error("Workspace overview is missing one or more mobile sections.");
    }
    const japaneseWorkspace = await request("/api/workspace?lang=ja-JP");
    const englishWorkspace = await request("/api/workspace?lang=en-US");
    if (!japaneseWorkspace.payload.balanceSheet || !englishWorkspace.payload.balanceSheet) {
      throw new Error("Localized workspace reports did not load.");
    }
    const accountName = `Smoke Bank ${suffix}`;
    const categoryName = `Smoke Expense ${suffix}`;
    const json = (value) => JSON.stringify(value);
    const account = await request("/api/accounts", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: json({ name: accountName, type: "bank", currency: "JPY", openingBalance: "10000", openingDate: "2026-10-27" }),
    });
    if (!account.payload.accountId) throw new Error("Account creation did not return an ID.");

    const creditName = `Smoke Card ${suffix}`;
    await request("/api/accounts", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: json({ name: creditName, type: "credit", currency: "JPY", openingBalance: "0", openingDate: "2026-10-27", completeness: "partial" }),
    });

    await request("/api/categories", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: json({ name: categoryName, kind: "expense" }),
    });

    const profileId = `smoke-${suffix}`;
    const fakeApiKey = `smoke-never-sent-${suffix}`;
    const skillText = `# Local smoke skill ${suffix}`;
    await runAction("settings", {
      profiles: [{
        id: profileId, name: "Smoke DeepSeek", api_url: "https://api.deepseek.com/v1/chat/completions",
        model: "deepseek-chat", api_key: fakeApiKey,
      }],
      agents: { bookkeeping: profileId, food_health: "" },
      visionAgents: { bookkeeping: profileId, food_health: "" },
      scope: initialWorkspace.payload.preferences.scope,
      autoSync: true,
      saveImages: false,
      timeZone: "America/New_York",
      skills: { bookkeeping: skillText, food_health: "" },
    });
    const regionRevision = await request("/api/workspace/revision");
    if (regionRevision.payload.revision === initialRevision.payload.revision
        || !hasConfigRevision(regionRevision.payload)
        || regionRevision.payload.configRevision === initialRevision.payload.configRevision
        || !regionRevision.payload.serverTime) {
      throw new Error("Saving a region setting did not advance the lightweight workspace revision.");
    }
    const configuredWorkspace = await request("/api/workspace?lang=zh-CN");
    const savedProfile = configuredWorkspace.payload.preferences.profiles.find((item) => item.id === profileId);
    if (!savedProfile?.keyPresent || Object.hasOwn(savedProfile, "api_key")) {
      throw new Error("Model settings were not persisted safely.");
    }
    if (configuredWorkspace.payload.preferences.skills.bookkeeping !== skillText) {
      throw new Error("Bookkeeping Skill was not persisted.");
    }
    if (JSON.stringify(configuredWorkspace.payload.preferences).includes(fakeApiKey)) {
      throw new Error("The API key was returned by the public settings endpoint.");
    }

    // Match the mobile client, which uses crypto.randomUUID() with hyphens.
    const opId = randomUUID();
    const operation = {
      opId,
      type: "transaction",
      data: {
        date: "2026-10-27", kind: "expense", amount: "25", currency: "JPY",
        description: "Local Worker smoke", categoryName, accountName,
      },
    };
    const syncBody = json({ operations: [operation] });
    const firstSync = await request("/api/sync", {
      method: "POST", headers: { "Content-Type": "application/json" }, body: syncBody,
    });
    const retrySync = await request("/api/sync", {
      method: "POST", headers: { "Content-Type": "application/json" }, body: syncBody,
    });
    if (firstSync.payload.state !== "done" || retrySync.payload.state !== "done") {
      throw new Error(`Local sync Workflow did not finish: first=${JSON.stringify(firstSync.payload)} retry=${JSON.stringify(retrySync.payload)}`);
    }
    const firstId = firstSync.payload.result?.results?.[0]?.transactionId;
    const retryId = retrySync.payload.result?.results?.[0]?.transactionId;
    if (!firstId || firstId !== retryId) {
      throw new Error(`Sync retry mismatch: first=${JSON.stringify(firstSync.payload.result?.results?.[0])} retry=${JSON.stringify(retrySync.payload.result?.results?.[0])}`);
    }
    const updatedRevision = await request("/api/workspace/revision");
    if (!updatedRevision.payload.revision || updatedRevision.payload.revision === initialRevision.payload.revision) {
      throw new Error("A committed ledger change did not advance the lightweight revision.");
    }

    const rejectedOperation = {
      opId: randomUUID(), type: "transaction",
      data: {
        date: "2026-10-27", kind: "expense", amount: "1", currency: "JPY",
        description: "Retry safety probe", categoryName, accountName: "missing smoke account",
      },
    };
    const rejectedBody = json({ operations: [rejectedOperation] });
    const rejectedFirst = await request("/api/sync", {
      method: "POST", headers: { "Content-Type": "application/json" }, body: rejectedBody,
    });
    const rejectedRetry = await request("/api/sync", {
      method: "POST", headers: { "Content-Type": "application/json" }, body: rejectedBody,
    });
    if (rejectedFirst.payload.state !== "done" || rejectedRetry.payload.state !== "done"
        || rejectedFirst.payload.result?.results?.[0]?.ok
        || rejectedFirst.payload.id === rejectedRetry.payload.id) {
      throw new Error("A rejected sync entry could not be retried with a new durable job.");
    }

    const bootstrap = await request("/api/bootstrap?lang=zh-CN");
    if (!bootstrap.payload.accounts?.length || !bootstrap.payload.categories?.length || !bootstrap.payload.transactions?.length) {
      throw new Error("Bootstrap did not return accounts, categories, and transactions.");
    }

    const listed = await request("/api/transactions?start=2026-10-27&end=2026-10-27");
    if (!Array.isArray(listed.payload) || listed.payload.length !== 1) {
      throw new Error("Transaction query did not return exactly one test record.");
    }
    const secondDevice = await request("/api/transactions?start=2026-10-27&end=2026-10-27", {
      headers: { Cookie: `hh_session=${secondDeviceToken}; hh_csrf=${secondDeviceCsrf}` },
    });
    if (secondDevice.payload.length !== 1) throw new Error("A separate session for the same user could not read its ledger.");
    const isolatedUser = await request("/api/transactions?start=2026-10-27&end=2026-10-27", {
      headers: { Cookie: `hh_session=${isolatedSessionToken}; hh_csrf=${isolatedCsrf}` },
    });
    if (isolatedUser.payload.length !== 0) throw new Error("A separate user could read another user's transaction.");

    const backupOperationId = randomUUID();
    const backupResult = await runAction("backup", {}, backupOperationId);
    if (!backupResult?.name) throw new Error("Backup action did not return an archive name.");
    const repeatedBackup = await runAction("backup", {}, backupOperationId);
    if (repeatedBackup?.name !== backupResult.name) {
      throw new Error("Retrying a completed action did not return its original result.");
    }
    // A single base64 receipt can be several MiB. Exercise encrypted D1
    // chunking above D1's 2 MB per-value limit without calling any provider.
    const chunkedPayloadResult = await runAction("backup", {
      syntheticAttachment: "A".repeat(4 * 1024 * 1024),
    });
    if (!chunkedPayloadResult?.name) {
      throw new Error("A multi-megabyte encrypted job payload did not complete.");
    }
    const mismatchedRetry = await fetch(new URL("/api/action", origin), {
      method: "POST",
      headers: { ...baseHeaders, "Content-Type": "application/json" },
      body: JSON.stringify({ action: "backup", data: { unexpected: true }, opId: backupOperationId }),
    });
    if (mismatchedRetry.status !== 400) {
      throw new Error(`Reusing an operation ID with different data returned HTTP ${mismatchedRetry.status}.`);
    }

    const bundle = await request(`/api/backup?name=${encodeURIComponent(backupResult.name)}`);
    if (!(bundle.payload instanceof Uint8Array) || bundle.payload[0] !== 0x50 || bundle.payload[1] !== 0x4b) {
      const prefix = bundle.payload instanceof Uint8Array
        ? [...bundle.payload.slice(0, 16)].map((byte) => byte.toString(16).padStart(2, "0")).join("")
        : typeof bundle.payload;
      throw new Error(`Backup download was not a ZIP file (type=${prefix}, content-type=${bundle.response.headers.get("content-type") || "unknown"}).`);
    }

    const exported = await request("/api/export-ledger");
    const sqliteMagic = Buffer.from("SQLite format 3\0", "ascii");
    if (!(exported.payload instanceof Uint8Array) || !Buffer.from(exported.payload).subarray(0, 16).equals(sqliteMagic)) {
      throw new Error("Ledger export was not a SQLite database.");
    }
    await request("/api/import-ledger", {
      method: "POST",
      headers: {
        Cookie: `hh_session=${isolatedSessionToken}; hh_csrf=${isolatedCsrf}`,
        "X-CSRF-Token": isolatedCsrf,
        "Content-Type": "application/vnd.sqlite3",
      },
      body: Buffer.from(exported.payload),
    });
    const importedTransactions = await request("/api/transactions?start=2026-10-27&end=2026-10-27", {
      headers: { Cookie: `hh_session=${isolatedSessionToken}; hh_csrf=${isolatedCsrf}` },
    });
    if (importedTransactions.payload.length !== 1) throw new Error("SQLite import did not restore the exported transaction.");

    await request("/api/restore-bundle", {
      method: "POST",
      headers: { "Content-Type": "application/zip", "X-Confirm-Restore": "confirmed-once" },
      body: Buffer.from(bundle.payload),
    });
    const afterRestore = await request("/api/transactions?start=2026-10-27&end=2026-10-27");
    if (afterRestore.payload.length !== 1) throw new Error("Restored bundle did not retain the test transaction.");

    await runAction("credit_snapshot", {
      account: creditName, date: "2026-10-27", limit: "50000", available: "45000", note: "Local smoke",
    });
    await runAction("credit_plan", {
      card: creditName, source: accountName, date: futureDueDate, amount: "1000",
    });
    await runAction("credit_plan_toggle", { card: creditName, enabled: false });
    await runAction("credit_plan_toggle", { card: creditName, enabled: true });
    await runAction("credit_repay", {
      card: creditName, source: accountName, date: "2026-10-27", amount: "500",
    });
    const afterCredit = await request("/api/workspace?lang=zh-CN");
    const smokeCard = afterCredit.payload.cards.find((row) => row.name === creditName);
    const smokeCardHistory = smokeCard && afterCredit.payload.creditHistory?.[String(smokeCard.account_id)];
    if (!smokeCardHistory?.snapshots?.length) {
      throw new Error("Credit limit history did not include the smoke card.");
    }

    await runAction("reconcile", {
      date: "2026-10-27", postDifferences: true, amounts: { [accountName]: "9475" },
    });
    await runAction("budget", {
      total: "72000", goal: "10000", items: { [categoryName]: "20000" },
    });
    await runAction("payment_rules", {
      profiles: [{ payment_method: accountName, purpose: "smoke", currency: "JPY", account_order: [accountName] }],
      revision: afterCredit.payload.preferences.paymentRevision,
    });

    await runAction("asset", {
      name: `Smoke Asset ${suffix}`, currency: "JPY", cost: "12000", month: "2026-10",
      months: "36", included: true, disposal: "",
    });
    const afterAsset = await request("/api/workspace?lang=zh-CN");
    const asset = afterAsset.payload.assets.find((row) => row.name === `Smoke Asset ${suffix}`);
    if (!asset) throw new Error("Fixed asset was not saved to D1.");
    await runAction("asset_toggle", { id: asset.id, included: false });
    await runAction("asset_toggle", { id: asset.id, included: true });
    await runAction("delete_asset", { id: asset.id, confirmed: true });

    await runAction("recurring", {
      name: `Smoke Recurring ${suffix}`, kind: "expense", amount: "100", account: accountName,
      category: categoryName, currency: "JPY", frequency: "monthly", interval: "1", date: "2026-11-27",
    });
    const afterRecurring = await request("/api/workspace?lang=zh-CN");
    const recurring = afterRecurring.payload.recurring.find((row) => row.name === `Smoke Recurring ${suffix}`);
    if (!recurring) throw new Error("Recurring entry was not saved to D1.");
    await runAction("recurring_toggle", { id: recurring.id, enabled: false });
    await runAction("recurring_toggle", { id: recurring.id, enabled: true });
    await runAction("run_due");
    await runAction("delete_recurring", { id: recurring.id, confirmed: true });

    await runAction("food_purchase", {
      date: "2026-10-27", items: [[`Smoke Apple ${suffix}`, "2 pcs"]],
    });
    await runAction("food_eaten", {
      date: "2026-10-27", meal: "lunch", note: "Local smoke", items: [[`Smoke Apple ${suffix}`, "1 pc"]],
    });
    await runAction("food_preference", { enabled: true });
    const afterFood = await request("/api/workspace?lang=zh-CN");
    const purchase = afterFood.payload.food.find((row) => row.item_name === `Smoke Apple ${suffix}`);
    const eaten = afterFood.payload.eaten.find((row) => row.item_name === `Smoke Apple ${suffix}`);
    if (!purchase || !eaten) throw new Error("Food purchase or consumption was not persisted.");
    const firstFoodGroup = Object.keys(afterFood.payload.foodGroups)[0];
    await runAction("food_group", { id: purchase.id, group: firstFoodGroup });
    await runAction("delete_food", { id: purchase.id, kind: "purchase", confirmed: true });
    await runAction("delete_food", { id: eaten.id, kind: "eaten", confirmed: true });

    await runAction("edit_transaction", {
      id: firstId, date: "2026-10-27", kind: "expense", amount: "26", currency: "JPY",
      description: "Local Worker smoke edited", category_name: categoryName, account_name: accountName,
      needs_review: true,
    });
    const edited = await request("/api/transactions?start=2026-10-27&end=2026-10-27");
    const editedRow = edited.payload.find((row) => String(row.id) === String(firstId));
    if (editedRow?.description !== "Local Worker smoke edited") {
      throw new Error(`Transaction edit was not persisted (id=${firstId}, rows=${JSON.stringify(edited.payload.map((row) => ({ id: row.id, description: row.description, occurred_on: row.occurred_on })))}).`);
    }
    await runAction("review_transaction", { id: firstId, account: accountName });
    const deleteRevision = await request("/api/workspace/revision");
    await runAction("delete_transaction", {
      id: firstId, confirmed: true, baseRevision: deleteRevision.payload.revision,
    });
    const afterDelete = await request("/api/transactions?start=2026-10-27&end=2026-10-27");
    if (afterDelete.payload.some((row) => String(row.id) === String(firstId))) {
      throw new Error("Transaction deletion did not take effect.");
    }

    console.log(JSON.stringify({
      localOnly: true,
      session: "ok",
      workspace: "ok",
      overviewSections: "ok",
      localizedWorkspace: "ok",
      accountCreation: "ok",
      categoryCreation: "ok",
      idempotentSync: "ok",
      syncRetryAfterRejectedEntry: "ok",
      bootstrap: "ok",
      transactionRead: "ok",
      multiSessionRead: "ok",
      userIsolation: "ok",
      actionIdempotency: "ok",
      largeEncryptedJobPayload: "ok",
      modelSettings: "ok",
      skillPersistence: "ok",
      apiKeyRedaction: "ok",
      workflowBackup: "ok",
      zipDownload: bundle.payload.byteLength,
      sqliteExport: exported.payload.byteLength,
      sqliteImport: "ok",
      bundleRestore: "ok",
      creditManagement: "ok",
      reconciliationAndBudget: "ok",
      paymentRules: "ok",
      fixedAssets: "ok",
      recurringEntries: "ok",
      foodTracking: "ok",
      transactionEditReviewDelete: "ok",
    }, null, 2));
  } finally {
    // The synthetic identity and its complete D1 state are removed even if a check fails.
    if (seeded) d1(`DELETE FROM cloud_users WHERE id IN ('${uid}','${isolatedUid}')`);
  }
}

main().catch((error) => {
  console.error(error instanceof Error ? error.message : "Local Worker smoke failed.");
  process.exitCode = 1;
});
