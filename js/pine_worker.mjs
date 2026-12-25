import { Session } from "openpinescript";
import crypto from "node:crypto";
import readline from "node:readline";
import { runPineJob } from "./pine_core.mjs";

// stdout is the JSON protocol; keep any library logging on stderr.
const toStderr = (...args) => process.stderr.write(args.map(String).join(" ") + "\n");
console.log = toStderr;
console.info = toStderr;
console.warn = toStderr;

let cache = null;

function compile(script, chart) {
  const hash = crypto.createHash("sha256").update(script).digest("hex");
  if (cache && cache.hash === hash) {
    return cache;
  }
  const session = new Session();
  session.setChart(chart);
  const compiled = session.compile(script);
  if (compiled.errors && compiled.errors.length) {
    cache = null;
    return {
      error: {
        ok: false,
        phase: "compile",
        errors: compiled.errors,
        meta: compiled.meta || null,
      },
    };
  }
  cache = {
    hash,
    session,
    compiled,
    defs: compiled.inputs || [],
  };
  return cache;
}

function handle(input) {
  const entry = compile(input.script, input.chart);
  if (entry.error) return entry.error;
  return runPineJob(entry.session, input, entry.compiled, entry.defs);
}

const lines = readline.createInterface({
  input: process.stdin,
  crlfDelay: Infinity,
});

lines.on("line", (line) => {
  if (!line.trim()) return;
  let out;
  try {
    out = handle(JSON.parse(line));
  } catch (err) {
    out = {
      ok: false,
      phase: "crash",
      errors: [{ message: String(err && err.stack ? err.stack : err) }],
    };
  }
  process.stdout.write(JSON.stringify(out) + "\n");
});
