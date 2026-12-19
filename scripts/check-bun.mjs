import mise from "../.mise.toml";

const expected = mise.tools.bun;
if (process.versions.bun !== expected) {
  throw new Error(`Expected Bun ${expected}. Run mise install from the repository root.`);
}
console.log(`Bun ${expected} running ${process.argv[1]}`);
