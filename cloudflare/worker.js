// CompetitionOps Agent - Cloudflare Worker edition.
//
// Same Planner / Executor / Auditor logic as competitionops/app.py:
//   GET  /              dashboard (seeded demo data)
//   GET  /api/plan      Planner daily plan (quota + sealed aware)
//   GET  /api/audit     Auditor ledger
//   POST /api/preflight Auditor preflight scan over candidate files
//   POST /api/probe     Executor probe recording (single variable)
//
// State is kept in a KV namespace bound as COMPOPS_KV (or STATE) when
// available, and falls back to in-memory state otherwise. Honest
// scope: no LLM is connected, there is no authentication, and the
// demo data is seeded.

const ALLOWED_EXTENSIONS = new Set([
  ".py", ".md", ".txt", ".json", ".js", ".html", ".css",
  ".srt", ".toml", ".yml", ".yaml", ".gitignore",
]);
const ALLOWED_BASENAMES = new Set(["Dockerfile", "LICENSE", ".gitignore"]);

const SECRET_PATTERNS = [
  ["aws-access-key", /AKIA[0-9A-Z]{16}/],
  ["github-token", /gh[pousr]_[A-Za-z0-9_]{20,}/],
  ["openai-key", /sk-[A-Za-z0-9_-]{20,}/],
  ["private-key", /-----BEGIN [A-Z ]*PRIVATE KEY-----/],
  ["generic-secret", /(api[_-]?key|secret|password|passwd|token)\s*[:=]\s*['"][^'"]{8,}['"]/i],
];

const PLACEHOLDER_PATTERNS = [
  ["todo", /\bTODO\b/],
  ["fixme", /\bFIXME\b/],
  ["placeholder", /\bplaceholder\b/i],
  ["lorem", /lorem\s+ipsum/i],
  ["tbd", /\bTBD\b/],
  ["xxx", /\bXXX\b/],
  ["changeme", /change[_-]?me/i],
];

function seedState() {
  return {
    competitions: [
      { id: "demo-hackathon", name: "Demo Hackathon", platform: "Devpost",
        deadline: "2026-12-31", quota: 3, status: "active" },
      { id: "demo-challenge", name: "Demo Challenge", platform: "Devpost",
        deadline: "2027-01-15", quota: 2, status: "active" },
      { id: "sealed-contest", name: "Sealed Contest", platform: "Devpost",
        deadline: "2026-12-20", quota: 1, status: "sealed" },
    ],
    probes: [],
    submissions: [
      { id: 1, competition_id: "demo-hackathon",
        title: "CompetitionOps Agent", status: "draft" },
    ],
    audit: [{ id: 1, actor: "system", action: "seed_demo",
              details: { competitions: 3 }, created_at: new Date().toISOString() }],
    nextProbeId: 1,
    nextAuditId: 2,
  };
}

let memoryState = null;

async function loadState(env) {
  const kv = env && (env.COMPOPS_KV || env.STATE);
  if (kv) {
    const raw = await kv.get("competitionops-state");
    if (raw) return { state: JSON.parse(raw), kv };
    const state = seedState();
    await kv.put("competitionops-state", JSON.stringify(state));
    return { state, kv };
  }
  if (!memoryState) memoryState = seedState();
  return { state: memoryState, kv: null };
}

async function saveState(state, kv) {
  if (kv) await kv.put("competitionops-state", JSON.stringify(state));
  else memoryState = state;
}

function log(state, actor, action, details) {
  state.audit.push({
    id: state.nextAuditId++, actor, action,
    details: details || {}, created_at: new Date().toISOString(),
  });
}

function dailyPlan(state) {
  const items = state.competitions.map((comp) => {
    const used = state.probes.filter((p) => p.competition_id === comp.id).length;
    const sealed = comp.status === "sealed";
    const quota = sealed ? 0 : comp.quota;
    const remaining = Math.max(quota - used, 0);
    const action = sealed
      ? "sealed: no probes scheduled"
      : remaining
        ? "run " + remaining + " single-variable probe(s)"
        : "quota exhausted: review kept probes";
    return {
      competition_id: comp.id, name: comp.name, platform: comp.platform,
      deadline: comp.deadline, status: comp.status, sealed,
      quota, used, remaining, action,
    };
  });
  const plan = {
    date: new Date().toISOString().slice(0, 10),
    items,
    total_quota: items.reduce((sum, i) => sum + i.quota, 0),
    total_remaining: items.reduce((sum, i) => sum + i.remaining, 0),
  };
  log(state, "planner", "daily_plan",
      { date: plan.date, total_remaining: plan.total_remaining });
  return plan;
}

function recordProbe(state, payload) {
  let variable = payload.variable;
  let value = payload.value;
  if (payload.changes !== undefined) {
    const keys = payload.changes && typeof payload.changes === "object"
      ? Object.keys(payload.changes) : [];
    if (keys.length !== 1) throw new Error("a probe must change exactly one variable");
    variable = keys[0];
    value = payload.changes[variable];
  }
  if (Array.isArray(variable)) {
    if (variable.length !== 1) throw new Error("a probe must change exactly one variable");
    variable = variable[0];
  }
  if (!variable || typeof variable !== "string") {
    throw new Error("a probe must name exactly one variable");
  }
  if (value === undefined || value === null) {
    throw new Error("a probe must give the new value for its variable");
  }
  const outcome = payload.outcome || "keep";
  if (outcome !== "keep" && outcome !== "sealed") {
    throw new Error("outcome must be 'keep' or 'sealed'");
  }
  const competitionId = payload.competition_id || payload.competition;
  const comp = state.competitions.find((c) => c.id === competitionId);
  if (!comp) throw new Error("unknown competition: " + competitionId);
  if (comp.status === "sealed") throw new Error("competition is sealed: " + competitionId);
  const used = state.probes.filter((p) => p.competition_id === competitionId).length;
  if (used >= comp.quota) throw new Error("probe quota exhausted for " + competitionId);
  const probe = {
    id: state.nextProbeId++, competition_id: competitionId,
    variable, value: String(value), outcome,
    created_at: new Date().toISOString(),
  };
  state.probes.push(probe);
  log(state, "executor", "record_probe", probe);
  return probe;
}

function preflight(state, payload) {
  let files = Array.isArray(payload) ? payload : payload.files || [payload];
  if (!Array.isArray(files) || files.length === 0) {
    throw new Error("preflight needs a non-empty list of files");
  }
  const issues = [];
  for (const raw of files) {
    const item = typeof raw === "string" ? { name: raw, content: "" } : raw;
    const name = String(item.name || item.path || "");
    const content = String(item.content ?? item.text ?? "");
    const base = name.split("/").pop();
    const dot = base.lastIndexOf(".");
    const suffix = dot > 0 ? base.slice(dot).toLowerCase() : "";
    if (!ALLOWED_BASENAMES.has(base) && !ALLOWED_EXTENSIONS.has(suffix)) {
      issues.push({ file: name, rule: "extension",
                    detail: "disallowed extension: " + (suffix || "(none)") });
    }
    if (!content.trim()) {
      issues.push({ file: name, rule: "empty", detail: "file is empty" });
      continue;
    }
    for (const [rule, pattern] of SECRET_PATTERNS) {
      if (pattern.test(content)) {
        issues.push({ file: name, rule: "secret",
                      detail: "possible secret (" + rule + ")" });
      }
    }
    for (const [rule, pattern] of PLACEHOLDER_PATTERNS) {
      if (pattern.test(content)) {
        issues.push({ file: name, rule: "placeholder",
                      detail: "placeholder marker (" + rule + ")" });
      }
    }
  }
  const result = { ok: issues.length === 0, checked: files.length, issues };
  log(state, "auditor", "preflight",
      { checked: files.length, ok: result.ok, issues: issues.length });
  return result;
}

function jsonResponse(status, payload) {
  return new Response(JSON.stringify(payload), {
    status, headers: { "Content-Type": "application/json; charset=utf-8" },
  });
}

function escapeHtml(text) {
  return String(text).replace(/[&<>"']/g, (ch) => ({
    "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
  }[ch]));
}

export default {
  async fetch(request, env) {
    const url = new URL(request.url);
    const { state, kv } = await loadState(env);
    try {
      if (request.method === "GET" && url.pathname === "/api/plan") {
        const plan = dailyPlan(state);
        await saveState(state, kv);
        return jsonResponse(200, plan);
      }
      if (request.method === "GET" && url.pathname === "/api/audit") {
        return jsonResponse(200, { entries: [...state.audit].reverse() });
      }
      if (request.method === "GET" && url.pathname === "/") {
        const plan = dailyPlan(state);
        await saveState(state, kv);
        const rows = plan.items.map((i) =>
          "<li>" + escapeHtml(i.name) + " (" + escapeHtml(i.status) +
          ") - quota " + i.quota + ", remaining " + i.remaining +
          " - " + escapeHtml(i.action) + "</li>").join("");
        const page = "<!doctype html><title>CompetitionOps Agent</title>" +
          "<h1>CompetitionOps Agent</h1>" +
          "<p>Planner / Executor / Auditor. Seeded demo data; " +
          "no LLM connected, no authentication.</p><ul>" + rows + "</ul>";
        return new Response(page, {
          headers: { "Content-Type": "text/html; charset=utf-8" },
        });
      }
      if (request.method === "POST" &&
          (url.pathname === "/api/preflight" || url.pathname === "/api/probe")) {
        const payload = await request.json().catch(() => ({}));
        if (url.pathname === "/api/preflight") {
          const result = preflight(state, payload);
          await saveState(state, kv);
          return jsonResponse(200, result);
        }
        const probe = recordProbe(state, payload);
        await saveState(state, kv);
        return jsonResponse(201, { probe });
      }
      return jsonResponse(404, { error: "not found: " + url.pathname });
    } catch (err) {
      return jsonResponse(400, { error: String(err && err.message || err) });
    }
  },
};
