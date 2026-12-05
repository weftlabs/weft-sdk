import assert from "node:assert/strict";
import { readFileSync, readdirSync } from "node:fs";
import { test } from "node:test";
import { parse } from "yaml";

const root = new URL("../", import.meta.url);
const workflows = new URL(".github/workflows/", root);
const yml = readdirSync(workflows).filter((name) => name.endsWith(".yml"));

// Registry trusted publishers are bound to the protected `release` environment,
// so every job that can mint an OIDC token must run inside it.
test("jobs with id-token: write run in the release environment", () => {
  const missing = [];
  for (const file of yml) {
    const jobs =
      parse(readFileSync(new URL(file, workflows), "utf8")).jobs ?? {};
    for (const [name, job] of Object.entries(jobs)) {
      const env = job.environment?.name ?? job.environment;
      if (job.permissions?.["id-token"] === "write" && env !== "release")
        missing.push(`${file}: ${name}`);
    }
  }
  assert.deepEqual(missing, []);
});

// Remote install scripts piped to a shell run unpinned code next to CI tokens.
test("no curl | sh in scripts or workflows", () => {
  const files = [
    ...yml.map((name) => new URL(name, workflows)),
    ...readdirSync(new URL("scripts/", root))
      .filter((name) => name.endsWith(".sh"))
      .map((name) => new URL(`scripts/${name}`, root)),
  ];
  const hits = files.filter((file) =>
    /curl[^\n]*(\\\n[^\n]*)*\|\s*(\w+=\S+\s+)*(ba|z)?sh\b/.test(
      readFileSync(file, "utf8"),
    ),
  );
  assert.deepEqual(
    hits.map((file) => file.pathname),
    [],
  );
});
