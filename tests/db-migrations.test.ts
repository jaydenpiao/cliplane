import { createHash, randomUUID } from "node:crypto";
import { readFile } from "node:fs/promises";
import { afterAll, describe, expect, it } from "vitest";
import { Database } from "../packages/db/src/index";
import { applyMigrations } from "../packages/db/src/migrations";

const url = process.env.TEST_DATABASE_URL || "postgres://cliplane:cliplane_local@127.0.0.1:54329/cliplane";
const admin = new Database(url);
const initial = await readFile(new URL("../packages/db/migrations/001_initial.sql", import.meta.url));
const initialChecksum = "30c31eb7fa85c3e17f32974b3e9ef5c8ea31281b041e008efb5422c6d60613af";
const createFixture = Buffer.from(
  "CREATE TABLE migration_fixture(workspace_id uuid PRIMARY KEY REFERENCES workspaces(id))",
);
const populateFixture = Buffer.from("INSERT INTO migration_fixture SELECT id FROM workspaces");
const brokenSql = Buffer.from("SELECT 1 / 0");

function checksum(sql: Buffer) {
  return createHash("sha256").update(sql).digest("hex");
}

function history(db: Database) {
  return db.query<{ version: number; checksum: string; applied_at: string }>(
    "SELECT version, checksum, applied_at::text FROM schema_migrations ORDER BY version",
  );
}

function runMigrations(db: Database, files: readonly Buffer[]) {
  return db.transaction((client) => applyMigrations(client, files));
}

async function withSchema(run: (db: Database, schema: string) => Promise<void>) {
  const schema = `test_migrations_${randomUUID().replaceAll("-", "")}`;
  await admin.query(`CREATE SCHEMA ${schema}`);
  const db = new Database(url, schema);
  try {
    await run(db, schema);
  } finally {
    try {
      await db.close();
    } finally {
      await admin.query(`DROP SCHEMA ${schema} CASCADE`);
    }
  }
}

afterAll(() => admin.close());

describe("checksummed PostgreSQL migrations", () => {
  it("keeps the exact legacy migration and appends new migrations in order without replay", () =>
    withSchema(async (db) => {
      expect(checksum(initial)).toBe(initialChecksum);
      const workspaceId = randomUUID();
      await db.transaction(async (client) => {
        await client.query(initial.toString("utf8"));
        await client.query(
          "CREATE TABLE schema_migrations(version integer PRIMARY KEY, checksum text NOT NULL, applied_at timestamptz DEFAULT now())",
        );
        await client.query("INSERT INTO schema_migrations VALUES(1, $1, '2026-01-01Z')", [initialChecksum]);
        await client.query("INSERT INTO workspaces(id, name) VALUES($1, 'Legacy workspace')", [workspaceId]);
      });
      const legacy = await history(db);
      await db.migrate();
      expect(await history(db)).toEqual(legacy);

      const files = [initial, createFixture, populateFixture];
      await runMigrations(db, files);
      const applied = await history(db);
      expect(applied).toEqual([
        ...legacy,
        { version: 2, checksum: checksum(createFixture), applied_at: expect.any(String) },
        { version: 3, checksum: checksum(populateFixture), applied_at: expect.any(String) },
      ]);
      expect(await db.query("SELECT name FROM workspaces WHERE id=$1", [workspaceId])).toEqual([
        { name: "Legacy workspace" },
      ]);
      expect(await db.query("SELECT workspace_id FROM migration_fixture")).toEqual([
        { workspace_id: workspaceId },
      ]);
      await runMigrations(db, files);
      expect(await history(db)).toEqual(applied);
      await expect(db.migrate()).rejects.toThrow("Applied migration history does not match the registry");
    }));

  it("serializes concurrent runners even when their transactions start at repeatable read", () =>
    withSchema(async (db, schema) => {
      const holder = await db.pool.connect();
      let outcomes: Promise<PromiseSettledResult<void>[]> | undefined;
      try {
        await holder.query("BEGIN");
        await holder.query("SELECT pg_advisory_xact_lock(139314823)");
        const run = () =>
          db.transaction(async (client) => {
            await client.query("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ");
            await client.query(`SET LOCAL application_name = '${schema}'`);
            await applyMigrations(client, [initial, createFixture]);
          });
        outcomes = Promise.allSettled([run(), run()]);
        await expect
          .poll(
            async () => {
              const [row] = await admin.query<{ pending: number }>(
                `SELECT count(*)::int AS pending FROM pg_locks locks
               JOIN pg_stat_activity activity USING (pid)
               WHERE activity.application_name=$1 AND locks.locktype='advisory' AND NOT locks.granted`,
                [schema],
              );
              return row.pending;
            },
            { timeout: 5000 },
          )
          .toBe(2);
      } finally {
        try {
          await holder.query("ROLLBACK");
        } finally {
          holder.release();
        }
        if (outcomes) {
          expect(await outcomes).toEqual([
            { status: "fulfilled", value: undefined },
            { status: "fulfilled", value: undefined },
          ]);
        }
      }
      expect((await history(db)).map(({ version }) => version)).toEqual([1, 2]);
    }));

  it.each([
    { kind: "a changed checksum", version: 1, expected: "Applied migration checksum mismatch" },
    {
      kind: "a skipped version",
      version: 3,
      expected: "Applied migration history does not match the registry",
    },
    {
      kind: "an unknown version",
      version: 4,
      expected: "Applied migration history does not match the registry",
    },
  ])("rejects $kind before running pending SQL", ({ version, expected }) =>
    withSchema(async (db) => {
      await db.migrate();
      if (version === 1) {
        await db.query("UPDATE schema_migrations SET checksum=$1 WHERE version=1", [checksum(brokenSql)]);
      } else {
        await db.query("INSERT INTO schema_migrations(version, checksum) VALUES($1, $2)", [
          version,
          checksum(createFixture),
        ]);
      }
      const invalid = await history(db);
      // Postgres would raise a division error if the runner reached migration 002.
      await expect(runMigrations(db, [initial, brokenSql, createFixture])).rejects.toThrow(expected);
      expect(await history(db)).toEqual(invalid);
    }),
  );

  it("rolls back all pending SQL and ledger rows when a later migration fails", () =>
    withSchema(async (db) => {
      await db.migrate();
      const legacy = await history(db);
      await expect(runMigrations(db, [initial, createFixture, brokenSql])).rejects.toMatchObject({
        code: "22012",
      });
      expect(await history(db)).toEqual(legacy);
      expect(await db.query("SELECT to_regclass('migration_fixture') AS fixture")).toEqual([
        { fixture: null },
      ]);
      await runMigrations(db, [initial, createFixture, populateFixture]);
      expect((await history(db)).map(({ version }) => version)).toEqual([1, 2, 3]);
    }));
});
