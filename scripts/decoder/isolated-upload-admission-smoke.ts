import assert from "node:assert/strict";
import { randomBytes, randomUUID } from "node:crypto";
import { openAsBlob } from "node:fs";
import { lstat, readdir } from "node:fs/promises";
import { join } from "node:path";
import { getConfig } from "../../apps/api/src/config";
import { createIsolatedMediaExecutor } from "../../apps/api/src/isolated-media";
import { checksum, type MediaRequest, mediaMetadataSchema } from "../../apps/api/src/media";
import { MAX_SOURCE_BYTES } from "../../apps/api/src/runner-exchange";
import { buildApp } from "../../apps/api/src/server";
import { Database } from "../../packages/db/src/index";

const origin = "https://upload-smoke.example.test";
const loopback = "127.0.0.1";
const email = "upload-smoke@example.test";
const authorization = "I created the original synthetic recording";
const uploadMetadata = {
  title: "Synthetic upload at the limit",
  creator: "Synthetic creator",
  game: "Synthetic demo",
  platform: "local",
  capturedAt: "2026-11-15T00:00:00Z",
  authorizationBasis: authorization,
  attestation: true,
  voiceAuthorized: true,
  embargoed: false,
};

let phase = "input validation";

async function register(originUrl: string) {
  const response = await fetch(`${originUrl}/api/auth/register`, {
    method: "POST",
    headers: { origin, "content-type": "application/json" },
    body: JSON.stringify({
      email,
      password: randomBytes(24).toString("base64url"),
      name: "Upload smoke creator",
      workspace: "Upload admission smoke",
    }),
    signal: AbortSignal.timeout(5_000),
    redirect: "error",
  });
  assert.equal(response.status, 201);
  const cookie = response.headers.get("set-cookie")?.split(";")[0];
  const { id } = (await response.json()) as { id: string };
  assert(cookie && id);
  return { cookie, id };
}

async function upload(originUrl: string, cookie: string, source: string) {
  const form = new FormData();
  form.set("metadata", JSON.stringify(uploadMetadata));
  form.set("file", await openAsBlob(source, { type: "video/mp4" }), "synthetic.mp4");
  return fetch(`${originUrl}/api/sources`, {
    method: "POST",
    headers: { origin, cookie },
    body: form,
    signal: AbortSignal.timeout(45_000),
    redirect: "error",
  });
}

async function uploadRows(db: Database) {
  const sources = await db.query<{
    id: string;
    workspace_id: string;
    storage_key: string;
    checksum: string;
    byte_size: string;
    metadata: unknown;
    status: string;
  }>("SELECT id,workspace_id,storage_key,checksum,byte_size,metadata,status FROM source_assets");
  const jobs = await db.query("SELECT workspace_id,source_id,kind,status FROM processing_jobs");
  const attestations = await db.query(
    "SELECT workspace_id,source_id,user_id,version,statement FROM rights_attestations",
  );
  const events = await db.query("SELECT workspace_id,entity_id,user_id,kind,data FROM audit_events");
  return { sources, jobs, attestations, events };
}

async function checkAdmission(
  db: Database,
  socketRoot: string,
  sourceAtLimit: string,
  sourceOverLimit: string,
  storeRoot: string,
) {
  process.env.MAX_UPLOAD_BYTES = String(MAX_SOURCE_BYTES);
  const config = { ...getConfig(), dataDir: storeRoot, origin, demoEnabled: false };
  assert.equal(config.maxUploadBytes, MAX_SOURCE_BYTES);
  const execute = createIsolatedMediaExecutor(socketRoot);
  let probeCalls = 0;
  const app = await buildApp(config, db, async <T>(request: MediaRequest, signal?: AbortSignal) => {
    assert.equal(request.operation, "probe");
    probeCalls += 1;
    return execute<T>(request, signal);
  });
  try {
    phase = "authenticated upload setup";
    const originUrl = await app.listen({ host: loopback, port: 0 });
    const creator = await register(originUrl);
    const workspace = (
      await db.query<{ workspace_id: string }>("SELECT workspace_id FROM memberships WHERE user_id=$1", [
        creator.id,
      ])
    )[0]?.workspace_id;
    assert(workspace);

    phase = "exact-limit upload";
    const accepted = await upload(originUrl, creator.cookie, sourceAtLimit);
    assert.equal(accepted.status, 201);
    const { id } = (await accepted.json()) as { id: string };
    assert.equal(probeCalls, 1);

    phase = "exact-limit durable state";
    const rows = await uploadRows(db);
    assert.equal(rows.sources.length, 1);
    const [source] = rows.sources;
    const key = `${workspace}/${id}/original/master.bin`;
    const digest = await checksum(sourceAtLimit);
    const metadata = mediaMetadataSchema.parse(source.metadata);
    assert.deepEqual(source, {
      id,
      workspace_id: workspace,
      storage_key: key,
      checksum: digest,
      byte_size: String(MAX_SOURCE_BYTES),
      metadata,
      status: "queued",
    });
    assert.deepEqual(rows.jobs, [
      { workspace_id: workspace, source_id: id, kind: "analyze", status: "pending" },
    ]);
    assert.deepEqual(rows.attestations, [
      {
        workspace_id: workspace,
        source_id: id,
        user_id: creator.id,
        version: "creator-upload-v1",
        statement: authorization,
      },
    ]);
    assert.deepEqual(rows.events, [
      {
        workspace_id: workspace,
        entity_id: id,
        user_id: creator.id,
        kind: "source.uploaded",
        data: { bytes: MAX_SOURCE_BYTES, platform: "local" },
      },
    ]);
    const master = app.store.resolve(key);
    const info = await lstat(master);
    assert(info.isFile() && info.size === MAX_SOURCE_BYTES && (info.mode & 0o777) === 0o600);
    assert.equal(await checksum(master), digest);

    phase = "oversized upload";
    const rejected = await upload(originUrl, creator.cookie, sourceOverLimit);
    assert.equal(rejected.status, 413);
    await rejected.arrayBuffer();
    assert.equal(probeCalls, 1);

    phase = "rejected upload cleanup";
    assert.deepEqual(await uploadRows(db), rows);
    assert.deepEqual(await readdir(storeRoot), [workspace]);
    assert.deepEqual(await readdir(join(storeRoot, workspace)), [id]);
    assert.deepEqual(await readdir(join(storeRoot, workspace, id)), ["original"]);
    assert.deepEqual(await readdir(join(storeRoot, workspace, id, "original")), ["master.bin"]);
    assert.equal(await checksum(master), digest);
    return {
      status: "passed",
      metadata,
      acceptedBytes: MAX_SOURCE_BYTES,
      rejectedBytes: MAX_SOURCE_BYTES + 1,
    };
  } finally {
    await app.close();
  }
}

async function run() {
  const [, , socketRoot, sourceAtLimit, sourceOverLimit, storeRoot] = process.argv;
  assert(socketRoot && sourceAtLimit && sourceOverLimit && storeRoot && process.argv.length === 6);
  const testUrl = process.env.TEST_DATABASE_URL;
  assert(testUrl);
  const url = new URL(testUrl);
  url.searchParams.delete("options");
  url.searchParams.set("statement_timeout", "5000");
  const root = await lstat(storeRoot);
  assert(root.isDirectory() && (root.mode & 0o077) === 0);
  assert.deepEqual(await readdir(storeRoot), []);
  const atLimit = await lstat(sourceAtLimit);
  const overLimit = await lstat(sourceOverLimit);
  assert(atLimit.isFile() && atLimit.size === MAX_SOURCE_BYTES);
  assert(overLimit.isFile() && overLimit.size === MAX_SOURCE_BYTES + 1);

  phase = "disposable database setup";
  const schema = `isolated_upload_${randomUUID().replaceAll("-", "")}`;
  const admin = new Database(url.toString());
  try {
    await admin.query(`CREATE SCHEMA ${schema}`);
    const db = new Database(url.toString(), schema);
    try {
      const [target] = await db.query<{ name: string }>("SELECT current_schema() AS name");
      assert.equal(target.name, schema);
      await db.migrate();
      return await checkAdmission(db, socketRoot, sourceAtLimit, sourceOverLimit, storeRoot);
    } finally {
      try {
        await db.close();
      } finally {
        await admin.query(`DROP SCHEMA ${schema} CASCADE`);
      }
    }
  } finally {
    await admin.close();
  }
}

try {
  console.log(JSON.stringify(await run()));
} catch {
  console.error(`Upload admission smoke failed during ${phase}`);
  process.exitCode = 1;
}
