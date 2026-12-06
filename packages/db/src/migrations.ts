import { createHash } from "node:crypto";
import type { PoolClient } from "pg";

/** Run trusted repository migrations inside the caller's transaction. */
export async function applyMigrations(client: PoolClient, migrationFiles: readonly Buffer[]): Promise<void> {
  const migrations = migrationFiles.map((file, index) => ({
    version: index + 1,
    checksum: createHash("sha256").update(file).digest("hex"),
    sql: file.toString("utf8"),
  }));

  // Read the ledger with a fresh snapshot after any concurrent migrator releases the lock.
  await client.query("SET TRANSACTION ISOLATION LEVEL READ COMMITTED");
  await client.query("SELECT pg_advisory_xact_lock(139314823)");
  await client.query(
    "CREATE TABLE IF NOT EXISTS schema_migrations(version integer PRIMARY KEY, checksum text NOT NULL, applied_at timestamptz DEFAULT now())",
  );
  const { rows } = await client.query<{ version: number; checksum: string }>(
    "SELECT version, checksum FROM schema_migrations ORDER BY version",
  );
  for (const [index, applied] of rows.entries()) {
    const migration = migrations[index];
    if (!migration || applied.version !== migration.version) {
      throw new Error("Applied migration history does not match the registry");
    }
    if (applied.checksum !== migration.checksum) throw new Error("Applied migration checksum mismatch");
  }

  for (const { version, checksum, sql } of migrations.slice(rows.length)) {
    await client.query(sql);
    await client.query("INSERT INTO schema_migrations(version,checksum) VALUES($1,$2)", [version, checksum]);
  }
}
