import { Session } from "openpinescript";
import fs from "node:fs";
import { runPineJob } from "./pine_core.mjs";

function main() {
  const raw = fs.readFileSync(0, "utf8");
  const input = JSON.parse(raw);

  const session = new Session();
  session.setChart(input.chart);

  const compiled = session.compile(input.script);
  if (compiled.errors && compiled.errors.length) {
    return {
      ok: false,
      phase: "compile",
      errors: compiled.errors,
      meta: compiled.meta || null,
    };
  }

  return runPineJob(session, input, compiled, compiled.inputs || []);
}

try {
  const out = main();
  process.stdout.write(JSON.stringify(out));
} catch (err) {
  process.stdout.write(JSON.stringify({
    ok: false,
    phase: "crash",
    errors: [{ message: String(err && err.stack ? err.stack : err) }],
  }));
  process.exitCode = 0;
}
