// Drop this file into any music bot folder on the same server as kyoka-lavalink.
// It watches kyoka-lavalink/public_url.txt and auto-updates this bot's .env
// whenever Lavalink restarts or gets a new Cloudflare tunnel URL.
const fs = require("fs");
const path = require("path");

const PUBLIC_URL_FILE =
  process.env.LAVALINK_PUBLIC_URL_FILE ||
  path.resolve(__dirname, "..", "kyoka-lavalink", "public_url.txt");
const SYNC_URL = (process.env.LAVALINK_SYNC_URL || "").trim();
const ENV_FILE = path.resolve(process.cwd(), ".env");
const PASSWORD = (process.env.LAVALINK_PASSWORD || "").trim();
const POLL_MS = Number(process.env.AUTOSYNC_INTERVAL_MS || 10000);

function upsertEnv(content, key, value) {
  const line = `${key}=${value}`;
  const re = new RegExp(`^${key}=.*$`, "m");
  if (re.test(content)) return content.replace(re, line);
  return (content.trimEnd() + "\n" + line + "\n").replace(/^\n+/, "");
}

function buildConfig(rawUrl) {
  const clean = String(rawUrl || "").trim();
  if (!clean) {
    return {
      LAVALINK_HOST: "127.0.0.1",
      LAVALINK_PORT: "2333",
      LAVALINK_PASSWORD: PASSWORD,
      LAVALINK_SECURE: "false",
      LAVALINK_URL: "http://127.0.0.1:2333",
    };
  }
  const isHttps = clean.startsWith("https://");
  const host = clean.replace(/^https?:\/\//i, "").replace(/\/.*$/, "");
  return {
    LAVALINK_HOST: host,
    LAVALINK_PORT: isHttps ? "443" : "80",
    LAVALINK_PASSWORD: PASSWORD,
    LAVALINK_SECURE: isHttps ? "true" : "false",
    LAVALINK_URL: clean,
  };
}

let lastHash = "";

async function fetchRemoteConfig() {
  if (!SYNC_URL) return null;
  try {
    const res = await fetch(SYNC_URL, { cache: "no-store" });
    if (!res.ok) return null;
    const text = (await res.text()).trim();
    if (text.startsWith("{")) {
      const json = JSON.parse(text);
      const url = String(json.url || json.LAVALINK_URL || "").trim();
      const base = buildConfig(url);
      return {
        LAVALINK_HOST: String(json.host || json.LAVALINK_HOST || base.LAVALINK_HOST),
        LAVALINK_PORT: String(json.port || json.LAVALINK_PORT || base.LAVALINK_PORT),
        LAVALINK_PASSWORD: PASSWORD,
        LAVALINK_SECURE: String(
          json.secure !== undefined
            ? json.secure
            : json.LAVALINK_SECURE !== undefined
              ? json.LAVALINK_SECURE
              : base.LAVALINK_SECURE
        ),
        LAVALINK_URL: url || base.LAVALINK_URL,
      };
    }
    return buildConfig(text);
  } catch {
    return null;
  }
}

async function syncNow() {
  if (!PASSWORD) {
    console.error("[autosync] LAVALINK_PASSWORD is not set; refusing to write an empty password.");
    return false;
  }

  let cfg = null;
  if (SYNC_URL) {
    cfg = await fetchRemoteConfig();
  }
  if (!cfg && fs.existsSync(PUBLIC_URL_FILE)) {
    const rawUrl = fs.readFileSync(PUBLIC_URL_FILE, "utf8").trim();
    if (rawUrl) cfg = buildConfig(rawUrl);
  }
  if (!cfg) return false;

  const hash = JSON.stringify(cfg);
  if (hash === lastHash) return false;
  lastHash = hash;

  let envContent = fs.existsSync(ENV_FILE) ? fs.readFileSync(ENV_FILE, "utf8") : "";
  for (const [k, v] of Object.entries(cfg)) {
    envContent = upsertEnv(envContent, k, v);
  }
  fs.writeFileSync(ENV_FILE, envContent, "utf8");
  console.log(`[autosync] Updated .env -> ${cfg.LAVALINK_HOST}:${cfg.LAVALINK_PORT} (secure=${cfg.LAVALINK_SECURE})`);
  return cfg;
}

if (require.main === module) {
  console.log(`[autosync] Watching ${PUBLIC_URL_FILE} every ${POLL_MS / 1000}s...`);
  syncNow();
  setInterval(syncNow, POLL_MS);
}

module.exports = { syncNow, buildConfig };
