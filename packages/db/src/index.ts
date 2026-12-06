import { readFile } from "node:fs/promises";
import pg from "pg";
import { applyMigrations } from "./migrations";

// List order defines versions starting at 1. Append new files here.
const migrationFiles = ["001_initial.sql"] as const;

export type Queryable = Pick<pg.Pool, "query">;

export class Database {
  readonly pool: pg.Pool;
  constructor(url: string, schema?: string) {
    if (schema && !/^[a-z0-9_]+$/.test(schema)) throw new Error("Invalid schema");
    this.pool = new pg.Pool({
      connectionString: url,
      max: 8,
      ...(schema ? { options: `-c search_path=${schema}` } : {}),
    });
  }
  async query<T extends pg.QueryResultRow = any>(sql: string, params: any[] = []): Promise<T[]> {
    return (await this.pool.query<T>(sql, params)).rows;
  }
  async transaction<T>(fn: (client: pg.PoolClient) => Promise<T>, signal?: AbortSignal): Promise<T> {
    signal?.throwIfAborted();
    const client = await this.pool.connect();
    try {
      await client.query("BEGIN");
      signal?.throwIfAborted();
      const result = await fn(client);
      // Cancellation gates COMMIT dispatch; a dispatched commit keeps its database outcome.
      signal?.throwIfAborted();
      await client.query("COMMIT");
      return result;
    } catch (error) {
      await client.query("ROLLBACK");
      throw error;
    } finally {
      client.release();
    }
  }
  async migrate(): Promise<void> {
    const migrations = await Promise.all(
      migrationFiles.map((file) => readFile(new URL(`../migrations/${file}`, import.meta.url))),
    );
    await this.transaction((client) => applyMigrations(client, migrations));
  }
  async close(): Promise<void> {
    await this.pool.end();
  }
}
