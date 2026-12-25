// Shared execution for one Pine job.  The one-shot CLI and the warm worker
// compile the script themselves, then call this so both paths behave the same.

export function resolveInputs(defs, inputs) {
  const byId = new Map(defs.map((d) => [d.id, d]));
  const byTitle = new Map(
    defs.map((d) => [String(d.title || "").trim().toLowerCase(), d]),
  );
  const resolved = {};
  for (const [key, value] of Object.entries(inputs || {})) {
    const def = byId.get(key) || byTitle.get(String(key).trim().toLowerCase());
    resolved[def ? def.id : key] = value;
  }
  return resolved;
}

export function runPineJob(session, input, compiled, defs) {
  session.setChart(input.chart);

  // The warm worker reuses one Session for many symbols/timeframes.  Reset
  // values that accumulate across runs so every job starts clean.
  session.inputValues = {};
  const resolvedInputs = resolveInputs(defs, input.inputs || {});
  if (Object.keys(resolvedInputs).length) {
    session.setInputs(resolvedInputs);
  }
  session.securities = [];
  for (const sec of input.securities || []) {
    session.provideData(sec.symbol, sec.resolution, sec.candles);
  }

  // Run the closed bars as history, then replay the newest closed bar as a
  // realtime tick.  TradingView only evaluates alert() on the realtime bar, so
  // this is what makes the script's rich alert() messages available without
  // changing the Pine source.  A load pass + commit is deliberately avoided:
  // this indicator keeps mutable user-defined setups in a var array, and the
  // engine's snapshot restore does not deep-copy those objects, so the commit
  // would advance every setup a second time.
  const total = input.primary.length;
  const history = total > 1 ? input.primary.slice(0, -1) : [];
  const lastBar = total ? input.primary[total - 1] : null;
  const result = session.runHistory(history, {
    realtimeFollows: lastBar ? { time: lastBar.time } : false,
  });
  const stageAlerts = [];
  const snapshotStage = (name) => {
    if (!input.debug) return;
    stageAlerts.push({
      stage: name,
      count: (session.ctx && session.ctx.alerts ? session.ctx.alerts.length : 0),
      last: (session.ctx && session.ctx.alerts ? session.ctx.alerts.slice(-4) : []),
    });
  };
  snapshotStage("history");
  if (lastBar) {
    session.tick(lastBar);
    snapshotStage("tick");
  }
  const effectiveInputs = defs.map((d) => ({
    ...d,
    current: Object.prototype.hasOwnProperty.call(session.inputValues, d.id)
      ? session.inputValues[d.id]
      : d.current,
  }));
  const tailCount = Math.max(1, Number(input.tail || 3));
  const alerts = (session.ctx && session.ctx.alerts) || [];

  // Only the last few bars can produce a new alert.  Sending the whole
  // history would make the Python side scan thousands of old firings.  The
  // history scanner opts in to the full list for TradingView comparisons.
  const recentAlerts = input.allAlerts
    ? alerts
    : alerts.filter((a) => Number(a.bar) >= total - 3);

  const missing = [];
  const requested = (session.ctx && session.ctx.requestedSecurities) || new Set();
  for (const key of requested) {
    const at = String(key).lastIndexOf("@");
    if (at < 0) continue;
    missing.push({
      symbol: String(key).slice(0, at),
      resolution: String(key).slice(at + 1),
    });
  }

  return {
    ok: !(result.errors && result.errors.length),
    phase: "run",
    meta: compiled.meta,
    inputs: effectiveInputs,
    lastBar: lastBar ? lastBar.time : null,
    lastBarIndex: total ? total - 1 : null,
    barCount: total,
    series: (result.series || []).map((plot) => ({
      title: plot.title,
      type: plot.type,
      pane: plot.pane,
      color: plot.color,
      data: (plot.data || []).slice(-tailCount),
    })),
    alerts: recentAlerts,
    missing,
    warnings: result.warnings || [],
    errors: result.errors || [],
    ...(input.debug ? { alertStages: stageAlerts } : {}),
  };
}
