// migrate_d1_to_local.mjs — 迁移工具：把旧版 Worker 的 D1 数据迁到本地状态
// TG Guardian D1 -> local state migration tool (STEP 2 cutover).
//
// Copies every key from the tg-guardian D1 database's kv_store table
// into the panel's local state file (sessions/guardian_state.json, the
// flat {key: value} file LocalState reads), then verifies the copy
// hash-by-hash. Idempotent: safe to re-run at cutover (the local file
// is rewritten wholesale from the current D1 contents; the verify pass
// compares the CURRENT state of both sides, so run it while writers
// are paused for an exact result).
//
// Values never leave the Cloudflare API except into the local file:
// the copy reads each value and writes it to disk, and the verify pass
// hashes both sides and compares digests. This script prints PER-KEY
// HASHES ONLY — never values and never key names (several keys hold
// session strings and other secrets). A key is identified in output by
// the first 12 hex chars of sha256(key); a mismatching key is reported
// by that same digest so the operator can locate it without the name
// ever appearing in logs.
//
// Keys ending in ":session_string" are SKIPPED by default (copy and
// verify alike): the panel guardian uses its own session files, nothing
// in the step-2 build reads the state's session_string copy, and
// skipping keeps live login keys out of the migration file and out of
// the transfer to the panel volume entirely.
//
// Usage:
//   node tools/migrate_d1_to_local.mjs copy   [--account ID] [--database UUID] [--out PATH]
//   node tools/migrate_d1_to_local.mjs verify [--account ID] [--database UUID] [--out PATH]
//   node tools/migrate_d1_to_local.mjs --selftest
//
// Defaults: account YOUR_CLOUDFLARE_ACCOUNT_ID (you@example.com),
// database YOUR_D1_DATABASE_ID (tg-guardian),
// out <repo>/sessions/guardian_state.json.
//
// The real run talks to the API through the cloudflare connector CLI
// (/opt/hatch/bin/cloudflare execute), which injects auth; this script
// holds no credentials.
import { execFileSync } from "node:child_process";
import { createHash } from "node:crypto";
import { mkdtempSync, readFileSync, renameSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";

const REPO_ROOT = join(dirname(fileURLToPath(import.meta.url)), "..");
const DEFAULTS = {
  account: "YOUR_CLOUDFLARE_ACCOUNT_ID",
  database: "YOUR_D1_DATABASE_ID",
  out: join(REPO_ROOT, "sessions", "guardian_state.json"),
};
const CLI = "/opt/hatch/bin/cloudflare";
const sha256 = (s) => createHash("sha256").update(s, "utf8").digest("hex");
const keyTag = (k) => sha256(k).slice(0, 12);

// ----------------------------------------------------------------
// Connector adapter (real Cloudflare API, via the CLI).
// ----------------------------------------------------------------
function cfExec(code) {
  const out = execFileSync(CLI, ["execute", "--arguments-json", JSON.stringify({ code })], {
    encoding: "utf8",
    maxBuffer: 64 * 1024 * 1024,
  });
  const parsed = JSON.parse(out);
  const text = (parsed.content || []).map((c) => c.text || "").join("");
  return JSON.parse(text);
}

function connectorAdapter({ account, database }) {
  const A = JSON.stringify(account), D = JSON.stringify(database);
  const d1Query = (sql, params) => `async () => {
    const r = await fetch("https://api.cloudflare.com/client/v4/accounts/" + ${A} + "/d1/database/" + ${D} + "/query",
      { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ sql: ${JSON.stringify(sql)}, params: ${JSON.stringify(params || [])} }) });
    const j = await r.json();
    if (!j.success) throw new Error("d1 query failed: " + JSON.stringify(j.errors));
    return JSON.stringify((j.result && j.result[0] && j.result[0].results) || []);
  }`;
  return {
    // Every {key, value} row in kv_store, paged. Values come back to
    // this machine only so they can be written to the local file.
    async listEntries() {
      const entries = [];
      for (let off = 0; ; off += 500) {
        const rows = cfExec(d1Query(
          "SELECT key, value FROM kv_store ORDER BY key LIMIT 500 OFFSET " + off));
        for (const row of rows) entries.push({ key: row.key, value: row.value });
        if (rows.length < 500) break;
      }
      return entries;
    },
    // name -> sha256(value), hashed server-side; values never cross.
    async hashSide() {
      const code = `async () => {
        const enc = new TextEncoder();
        const digest = async (s) => {
          const b = await crypto.subtle.digest("SHA-256", enc.encode(s));
          return [...new Uint8Array(b)].map((x) => x.toString(16).padStart(2, "0")).join("");
        };
        const out = {};
        for (let off = 0; ; off += 500) {
          const r = await fetch("https://api.cloudflare.com/client/v4/accounts/" + ${A} + "/d1/database/" + ${D} + "/query",
            { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ sql: "SELECT key, value FROM kv_store LIMIT 500 OFFSET " + off }) });
          const j = await r.json();
          if (!j.success) throw new Error("d1 select failed: " + JSON.stringify(j.errors));
          const rows = (j.result && j.result[0] && j.result[0].results) || [];
          for (const row of rows) out[row.key] = await digest(row.value);
          if (rows.length < 500) break;
        }
        return JSON.stringify(out);
      }`;
      return new Map(Object.entries(cfExec(code)));
    },
  };
}

// ----------------------------------------------------------------
// Local file helpers (same shape LocalState writes: flat {key: value},
// sorted keys, 2-space indent, trailing newline; atomic rename).
// ----------------------------------------------------------------
function writeLocalFile(outPath, entries) {
  const obj = {};
  for (const { key, value } of entries) obj[key] = value;
  const sorted = {};
  for (const k of Object.keys(obj).sort()) sorted[k] = obj[k];
  const blob = JSON.stringify(sorted, null, 2) + "\n";
  const tmp = outPath + ".tmp." + process.pid;
  writeFileSync(tmp, blob, "utf8");
  renameSync(tmp, outPath);
  return new Map(entries.map(({ key, value }) => [key, sha256(value)]));
}

function readLocalHashes(outPath) {
  const obj = JSON.parse(readFileSync(outPath, "utf8"));
  if (!obj || typeof obj !== "object" || Array.isArray(obj)) {
    throw new Error("local state file is not a flat {key: value} object");
  }
  for (const [k, v] of Object.entries(obj)) {
    if (typeof v !== "string") throw new Error("local state value is not a string");
  }
  return new Map(Object.entries(obj).map(([k, v]) => [k, sha256(v)]));
}

// ----------------------------------------------------------------
// In-memory adapter (selftest only): fake D1 as a Map, same interface.
// ----------------------------------------------------------------
function memoryAdapter(seed) {
  const d1 = new Map(seed);
  return {
    d1,
    async listEntries() {
      return [...d1.entries()].map(([key, value]) => ({ key, value }));
    },
    async hashSide() {
      return new Map([...d1.entries()].map(([k, v]) => [k, sha256(v)]));
    },
  };
}

// ----------------------------------------------------------------
// Shared core.
// ----------------------------------------------------------------
// Live login keys: never copied, never verified against (see header).
const isSkippedKey = (k) => k.endsWith(":session_string");

async function copyAll(adapter, outPath) {
  const all = await adapter.listEntries();
  const entries = all.filter((e) => !isSkippedKey(e.key));
  const hashes = writeLocalFile(outPath, entries);
  return { listed: all.length, copied: entries.length,
           skipped: all.length - entries.length, hashes };
}

async function verifyAll(adapter, outPath) {
  const d1Hashes = new Map(
    [...(await adapter.hashSide()).entries()].filter(([k]) => !isSkippedKey(k)));
  const localHashes = readLocalHashes(outPath);
  const mismatched = [];
  let matched = 0;
  for (const [k, h] of d1Hashes) {
    if (localHashes.get(k) === h) matched++;
    else mismatched.push(keyTag(k));
  }
  const extraInLocal = [...localHashes.keys()].filter((k) => !d1Hashes.has(k));
  const missingInLocal = [...d1Hashes.keys()].filter((k) => !localHashes.has(k));
  return {
    d1_count: d1Hashes.size,
    local_count: localHashes.size,
    matched,
    mismatched,
    extra_in_local: extraInLocal.map(keyTag),
    missing_in_local: missingInLocal.map(keyTag),
  };
}

function printPerKeyHashes(hashes) {
  for (const [k, h] of [...hashes.entries()].sort((a, b) => a[0].localeCompare(b[0]))) {
    console.log(`  key=${keyTag(k)} value_sha256=${h}`);
  }
}

// ----------------------------------------------------------------
// Selftest on synthetic data (no network, no credentials).
// ----------------------------------------------------------------
async function selftest() {
  const dir = mkdtempSync(join(tmpdir(), "migrate-d1-selftest-"));
  const outPath = join(dir, "guardian_state.json");
  try {
    const seed = [];
    seed.push(["plain", "hello"]);
    seed.push(["unicode", "中文值 with emoji 🎉 and brackets"]);
    seed.push(["empty", ""]);
    seed.push(["accounts", JSON.stringify([{ phone: "447700900123", name: "main" }])]);
    seed.push(["acct:447700900123:session_string", "FAKE-SESSION-STRING-not-a-real-one"]);
    seed.push(["acct:447700900123:settings", JSON.stringify({ auto_code_after: 300, auto_revoke_after: 600, alerts_enabled: true, pause_until: 0 })]);
    seed.push(["onboard_result:447700900123", JSON.stringify({ state: "done", detail: "", at: 1790000000000 })]);
    seed.push(["large", "x".repeat(200000) + "🎉".repeat(1000)]);
    for (let i = 0; i < 40; i++) seed.push([`acct:1000000${i}:alerts`, `line ${i}\nline ${i}b`]);
    const adapter = memoryAdapter(seed);
    const kept = seed.filter(([k]) => !isSkippedKey(k)).length;
    const c1 = await copyAll(adapter, outPath);
    const v1 = await verifyAll(adapter, outPath);
    // Exact byte-level comparison straight from the maps (skipped keys
    // are expected to be absent from disk).
    let exact = 0;
    const onDisk = JSON.parse(readFileSync(outPath, "utf8"));
    for (const [k, v] of adapter.d1) if (!isSkippedKey(k) && onDisk[k] === v) exact++;
    const c2 = await copyAll(adapter, outPath); // idempotent re-run
    const v2 = await verifyAll(adapter, outPath);
    // A drifted local file must be caught: corrupt one value, verify fails.
    const tampered = { ...onDisk, plain: "tampered" };
    writeFileSync(outPath, JSON.stringify(tampered, null, 2) + "\n", "utf8");
    const v3 = await verifyAll(adapter, outPath);
    const ok =
      c1.listed === seed.length && c1.copied === kept && c1.skipped === seed.length - kept &&
      v1.d1_count === kept && v1.local_count === kept &&
      v1.matched === kept && v1.mismatched.length === 0 &&
      v1.extra_in_local.length === 0 && v1.missing_in_local.length === 0 &&
      exact === kept &&
      c2.copied === kept && v2.matched === kept &&
      v2.mismatched.length === 0 &&
      v3.mismatched.length === 1 && v3.matched === kept - 1;
    console.log(`selftest copy:   listed=${c1.listed} copied=${c1.copied} skipped=${c1.skipped}`);
    console.log(`selftest verify: d1=${v1.d1_count} local=${v1.local_count} matched=${v1.matched} mismatched=${v1.mismatched.length} extra_in_local=${v1.extra_in_local.length} missing_in_local=${v1.missing_in_local.length}`);
    console.log(`selftest exact-bytes: ${exact}/${kept}; idempotent re-copy: copied=${c2.copied}, verify matched=${v2.matched}`);
    console.log(`selftest tamper-detection: mismatched=${v3.mismatched.length} (expect 1)`);
    console.log(ok ? "SELFTEST PASS" : "SELFTEST FAIL");
    process.exit(ok ? 0 : 1);
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
}

// ----------------------------------------------------------------
async function main() {
  const args = process.argv.slice(2);
  if (args.includes("--selftest")) return selftest();
  const mode = args[0];
  if (mode !== "copy" && mode !== "verify") {
    console.log("usage: migrate_d1_to_local.mjs copy|verify [--account ID] [--database UUID] [--out PATH] | --selftest");
    process.exit(2);
  }
  const opt = { ...DEFAULTS };
  for (let i = 1; i < args.length - 1; i++) {
    if (args[i] === "--account") opt.account = args[++i];
    else if (args[i] === "--database") opt.database = args[++i];
    else if (args[i] === "--out") opt.out = args[++i];
  }
  const adapter = connectorAdapter(opt);
  if (mode === "copy") {
    const c = await copyAll(adapter, opt.out);
    console.log(`copy: listed=${c.listed} copied=${c.copied} skipped=${c.skipped} (session_string) -> ${opt.out}`);
    console.log("per-key hashes (key shown as sha256(key)[:12]; values never printed):");
    printPerKeyHashes(c.hashes);
    const v = await verifyAll(adapter, opt.out);
    console.log(`verify after copy: d1=${v.d1_count} local=${v.local_count} matched=${v.matched} mismatched=${v.mismatched.length} extra_in_local=${v.extra_in_local.length} missing_in_local=${v.missing_in_local.length}`);
    if (v.mismatched.length) console.log(`mismatched key tags: ${v.mismatched.join(", ")}`);
    if (v.extra_in_local.length) console.log(`extra in local: ${v.extra_in_local.join(", ")}`);
    if (v.missing_in_local.length) console.log(`missing in local: ${v.missing_in_local.join(", ")}`);
    process.exit(v.mismatched.length === 0 && v.extra_in_local.length === 0 && v.missing_in_local.length === 0 ? 0 : 1);
  } else {
    const v = await verifyAll(adapter, opt.out);
    console.log(`verify: d1=${v.d1_count} local=${v.local_count} matched=${v.matched} mismatched=${v.mismatched.length} extra_in_local=${v.extra_in_local.length} missing_in_local=${v.missing_in_local.length}`);
    if (v.mismatched.length) console.log(`mismatched key tags: ${v.mismatched.join(", ")}`);
    if (v.extra_in_local.length) console.log(`extra in local: ${v.extra_in_local.join(", ")}`);
    if (v.missing_in_local.length) console.log(`missing in local: ${v.missing_in_local.join(", ")}`);
    process.exit(v.mismatched.length === 0 && v.extra_in_local.length === 0 && v.missing_in_local.length === 0 ? 0 : 1);
  }
}

main().catch((e) => { console.log("migration tool error:", String((e && e.message) || e)); process.exit(1); });
