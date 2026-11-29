import assert from "node:assert/strict";
import { randomUUID } from "node:crypto";
import { constants } from "node:fs";
import { chmod, copyFile, lstat, readdir, readFile, stat, writeFile } from "node:fs/promises";
import { basename, dirname } from "node:path";
import { setTimeout as sleep } from "node:timers/promises";
import { createIsolatedMediaExecutor } from "../../apps/api/src/isolated-media";
import { JobRunner } from "../../apps/api/src/jobs";
import { checksum, mediaMetadataSchema } from "../../apps/api/src/media";
import { LocalObjectStore } from "../../apps/api/src/storage";
import { Database } from "../../packages/db/src/index";
import { type EditPlan, editPlanSchema } from "../../packages/domain/src/index";

const EDIT_REVISION = 7;
const RIGHTS_REVISION = 4;
const SIBLING_BYTES = "unrelated synthetic output";

async function within<T>(work: Promise<T>, milliseconds: number, stage: string): Promise<T> {
  let timer: ReturnType<typeof setTimeout> | undefined;
  try {
    return await Promise.race([
      work,
      new Promise<never>((_, reject) => {
        timer = setTimeout(() => reject(new Error(`Timed out: ${stage}`)), milliseconds);
      }),
    ]);
  } finally {
    clearTimeout(timer);
  }
}

async function waitForIntake(marker: string, first: Promise<boolean>): Promise<void> {
  const watcher = new AbortController();
  async function waitForMarker() {
    while (!watcher.signal.aborted) {
      try {
        assert((await lstat(marker)).isFile(), "Intake marker must be a regular file");
        return;
      } catch (error) {
        if (!(error instanceof Error && "code" in error && error.code === "ENOENT")) throw error;
      }
      await sleep(25, undefined, { signal: watcher.signal });
    }
  }

  try {
    await within(
      Promise.race([
        waitForMarker(),
        first.then(() => {
          throw new Error("Job settled before the decoder intake witness");
        }),
      ]),
      20_000,
      "decoder intake",
    );
  } finally {
    watcher.abort();
  }
}

async function renderFixture(db: Database, store: LocalObjectStore, original: string, plan: EditPlan) {
  const workspace = randomUUID();
  const creator = randomUUID();
  const source = randomUUID();
  const candidate = randomUUID();
  const job = randomUUID();
  const prefix = `${workspace}/${source}`;
  const key = `${prefix}/master.mp4`;
  const master = await store.prepare(key);
  const sibling = await store.prepare(`${prefix}/renders/other-owner.mp4`);
  await copyFile(original, master, constants.COPYFILE_EXCL);
  await chmod(master, 0o600);
  await writeFile(sibling, SIBLING_BYTES, { flag: "wx", mode: 0o600 });
  const digest = await checksum(original);
  assert.equal(await checksum(master), digest, "Fixture master copy changed");

  await db.query("INSERT INTO workspaces(id,name) VALUES($1,'Isolated lease smoke')", [workspace]);
  await db.query("INSERT INTO creator_identities(id,workspace_id,name) VALUES($1,$2,'Synthetic creator')", [
    creator,
    workspace,
  ]);
  await db.query(
    `INSERT INTO source_assets(id,workspace_id,creator_id,title,game,source_platform,capture_time,authorization_basis,attestation_version,storage_key,checksum,byte_size,metadata,rights,rights_revision,retention_deadline,status)
     VALUES($1,$2,$3,'Synthetic source','Synthetic','local',now(),'Original synthetic fixture','test',$4,$5,$6,'{}','{}',$7,now()+interval '1 day','ready')`,
    [source, workspace, creator, key, digest, (await stat(master)).size, RIGHTS_REVISION],
  );
  await db.query(
    `INSERT INTO candidate_moments(id,workspace_id,source_id,title,start_ms,end_ms,score,component_scores,reason,thumbnail_key,edit_plan,status,edit_revision,approved_revision,approved_rights_revision)
     VALUES($1,$2,$3,'Synthetic moment',$4,$5,80,'{}','Synthetic fixture',$6,$7,'rendering',$8,$8,$9)`,
    [
      candidate,
      workspace,
      source,
      plan.startMs,
      plan.endMs,
      `${prefix}/thumb.jpg`,
      plan,
      EDIT_REVISION,
      RIGHTS_REVISION,
    ],
  );
  await db.query(
    "INSERT INTO processing_jobs(id,workspace_id,source_id,candidate_id,kind,status,idempotency_key,payload) VALUES($1,$2,$3,$4,'render','pending',$5,$6)",
    [job, workspace, source, candidate, job, { revision: EDIT_REVISION }],
  );
  return { workspace, source, candidate, job, master, digest, sibling, prefix };
}

async function checkLeaseLoss(
  db: Database,
  store: LocalObjectStore,
  socketRoot: string,
  original: string,
  marker: string,
  plan: EditPlan,
): Promise<string> {
  const f = await renderFixture(db, store, original, plan);
  const jobState = async () => (await db.query("SELECT * FROM processing_jobs WHERE id=$1", [f.job]))[0];
  const candidateState = async () =>
    (await db.query("SELECT * FROM candidate_moments WHERE id=$1", [f.candidate]))[0];
  const sourceState = async () => (await db.query("SELECT * FROM source_assets WHERE id=$1", [f.source]))[0];
  const renders = () => db.query("SELECT * FROM rendered_clips WHERE workspace_id=$1", [f.workspace]);
  const completions = () =>
    db.query("SELECT kind,entity_id,data FROM audit_events WHERE workspace_id=$1", [f.workspace]);
  const candidateBefore = await candidateState();
  const sourceBefore = await sourceState();
  const runner = new JobRunner(db, store, {
    executeMedia: createIsolatedMediaExecutor(socketRoot),
    lease: { intervalMs: 500, budgetMs: 60_000 },
  });

  try {
    const first = runner.processOne();
    await waitForIntake(marker, first);
    const active = await jobState();
    assert.equal(active.status, "running");
    assert.equal(active.attempts, 1);
    assert(typeof active.lease_owner === "string", "The accepted render must have an owner");
    const [expired] = await db.query(
      `UPDATE processing_jobs SET lease_until=clock_timestamp()-interval '1 second'
       WHERE id=$1 AND workspace_id=$2 AND status='running' AND attempts=1 AND lease_owner=$3
         AND lease_until>clock_timestamp()
       RETURNING *`,
      [f.job, f.workspace, active.lease_owner],
    );
    assert(expired, "The witnessed active lease was not expired");
    assert.equal(await within(first, 8_000, "expired attempt cleanup"), true);
    assert.deepEqual(await jobState(), expired, "The old owner rewrote the expired job");
    assert.deepEqual(await candidateState(), candidateBefore, "The expired attempt changed the candidate");
    assert.deepEqual(await sourceState(), sourceBefore, "The expired attempt changed the source row");
    assert.deepEqual(await renders(), [], "The expired attempt published a render");
    assert.deepEqual(await completions(), [], "The expired attempt published audit metadata");
    assert.deepEqual(
      await readdir(dirname(f.sibling)),
      [basename(f.sibling)],
      "Old output or scratch remains",
    );
    assert.equal(await readFile(f.sibling, "utf8"), SIBLING_BYTES);
    assert.equal(await checksum(f.master), f.digest, "The expired attempt changed the master");

    assert.equal(await within(runner.processOne(), 55_000, "approved render retry"), true);
    const completed = await jobState();
    assert.equal(completed.status, "succeeded");
    assert.equal(completed.attempts, 2);
    assert(typeof completed.lease_owner === "string", "The completed attempt must have an owner");
    assert.notEqual(completed.lease_owner, expired.lease_owner, "The retry reused the expired owner");
    assert.deepEqual(completed.payload, { revision: EDIT_REVISION });
    assert.deepEqual(await candidateState(), { ...candidateBefore, status: "rendered" });
    assert.deepEqual(await sourceState(), sourceBefore, "The retry changed the source row");

    const clips = await renders();
    assert.equal(clips.length, 1, "The retry must publish exactly one render");
    const [clip] = clips;
    assert.equal(clip.candidate_id, f.candidate);
    assert.equal(clip.edit_revision, EDIT_REVISION);
    const key = `${f.prefix}/renders/${f.candidate}-r${EDIT_REVISION}-${f.job}-${completed.lease_owner}.mp4`;
    assert.equal(clip.storage_key, key, "Publication did not point to the retry attempt");
    const output = store.resolve(key);
    const info = await lstat(output);
    assert(
      info.isFile() && info.size > 0 && (info.mode & 0o777) === 0o600,
      "The retry output is not private",
    );
    assert.equal(await checksum(output), clip.checksum, "The retry publication checksum did not match");
    const metadata = mediaMetadataSchema.parse(clip.metadata);
    assert.equal(metadata.durationMs, plan.endMs - plan.startMs);
    assert.equal(metadata.width, 720);
    assert.equal(metadata.height, 1280);
    assert.equal(metadata.hasAudio, !plan.muteAudio);
    assert.deepEqual(await completions(), [
      { kind: "render.completed", entity_id: f.candidate, data: { revision: EDIT_REVISION } },
    ]);
    assert.deepEqual(
      (await readdir(dirname(f.sibling))).sort(),
      [basename(f.sibling), basename(output)].sort(),
      "The retry left scratch or other output",
    );
    assert.equal(await readFile(f.sibling, "utf8"), SIBLING_BYTES);
    assert.equal(await checksum(f.master), f.digest, "The retry changed the master");
    assert.equal(await checksum(original), f.digest, "The smoke changed the original fixture");
    return key;
  } finally {
    await runner.stop();
  }
}

const [, , socketRoot, original, storeRoot, marker, planJson] = process.argv;
assert(
  socketRoot && original && storeRoot && marker && planJson && process.argv.length === 7,
  "Expected socket root, source, store root, intake marker and plan",
);
const testUrl = process.env.TEST_DATABASE_URL;
assert(testUrl, "TEST_DATABASE_URL must point to the disposable smoke database");
const url = new URL(testUrl);
url.searchParams.delete("options");
url.searchParams.set("statement_timeout", "5000");
const plan = editPlanSchema.parse(JSON.parse(planJson));
const root = await lstat(storeRoot);
assert(root.isDirectory() && (root.mode & 0o077) === 0, "Expected an existing private store root");
assert.deepEqual(await readdir(storeRoot), [], "The smoke store must be empty");
await assert.rejects(lstat(marker), { code: "ENOENT" });

const schema = `isolated_lease_${randomUUID().replaceAll("-", "")}`;
const admin = new Database(url.toString());
let key: string;
try {
  await admin.query(`CREATE SCHEMA ${schema}`);
  const db = new Database(url.toString(), schema);
  try {
    const [target] = await db.query<{ name: string }>("SELECT current_schema() AS name");
    assert.equal(target.name, schema, "Smoke migrations require the owned disposable schema");
    await db.migrate();
    key = await checkLeaseLoss(db, new LocalObjectStore(storeRoot), socketRoot, original, marker, plan);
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
console.log(JSON.stringify({ export: key }));
