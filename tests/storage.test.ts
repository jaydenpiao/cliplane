import { mkdtemp, readdir, readFile, rm, stat, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import path from "node:path";
import { afterEach, beforeEach, describe, expect, it } from "vitest";
import { LocalObjectStore } from "../apps/api/src/storage";

describe("LocalObjectStore master promotion", () => {
  let root: string;
  let store: LocalObjectStore;

  beforeEach(async () => {
    root = await mkdtemp(path.join(tmpdir(), "cliplane-master-"));
    store = new LocalObjectStore(root);
  });

  afterEach(async () => {
    await rm(root, { recursive: true, force: true });
  });

  it("allows only one concurrent promotion and preserves the winner and sibling", async () => {
    const sibling = await store.prepare("workspace/sibling/original/master.bin");
    await writeFile(sibling, "sibling master", { flag: "wx", mode: 0o600 });
    const attempts = await Promise.all([
      store.stageMaster("workspace", "source"),
      store.stageMaster("workspace", "source"),
    ]);
    const contents = [Buffer.from("first upload"), Buffer.from("second upload")];
    expect(attempts[0].path).not.toBe(attempts[1].path);
    for (const [index, attempt] of attempts.entries()) {
      const directory = path.dirname(attempt.path);
      expect(path.dirname(directory)).toBe(store.resolve("workspace"));
      expect(path.basename(directory)).toMatch(/^\.upload-/);
      expect((await stat(directory)).mode & 0o777).toBe(0o700);
      expect(attempt.key).toBe("workspace/source/original/master.bin");
      await writeFile(attempt.path, contents[index], { flag: "wx", mode: 0o600 });
    }

    const canonical = store.resolve("workspace/source/original/master.bin");
    await expect(stat(canonical)).rejects.toMatchObject({ code: "ENOENT" });
    const results = await Promise.allSettled(attempts.map((attempt) => attempt.promote()));
    expect(results.filter(({ status }) => status === "fulfilled")).toHaveLength(1);
    const winner = results[0].status === "fulfilled" ? 0 : 1;
    const loser = winner === 0 ? 1 : 0;
    expect(results[loser]).toMatchObject({ status: "rejected", reason: { code: "EEXIST" } });

    await attempts[loser].discard();
    expect(await readFile(canonical)).toEqual(contents[winner]);
    await attempts[winner].discard();
    expect(await readFile(canonical)).toEqual(contents[winner]);
    expect((await stat(canonical)).mode & 0o777).toBe(0o600);
    expect(await readFile(sibling, "utf8")).toBe("sibling master");
    expect((await readdir(store.resolve("workspace"))).sort()).toEqual(["sibling", "source"]);

    const promotion = results[winner];
    if (promotion.status !== "fulfilled") throw new Error("Expected one promotion");
    await promotion.value();
    expect(await readdir(store.resolve("workspace"))).toEqual(["sibling"]);
    expect(await readFile(sibling, "utf8")).toBe("sibling master");
  });

  it("removes a failed reservation and permits retry from the same stage", async () => {
    const attempt = await store.stageMaster("workspace", "source");
    await expect(attempt.promote()).rejects.toMatchObject({ code: "ENOENT" });
    await expect(stat(store.resolve("workspace/source"))).rejects.toMatchObject({ code: "ENOENT" });
    expect((await stat(path.dirname(attempt.path))).isDirectory()).toBe(true);

    await writeFile(attempt.path, "retry master", { flag: "wx", mode: 0o600 });
    await attempt.promote();
    await attempt.discard();
    await attempt.discard();
    expect(await readFile(store.resolve(attempt.key), "utf8")).toBe("retry master");
    expect(await readdir(store.resolve("workspace"))).toEqual(["source"]);
  });
});
