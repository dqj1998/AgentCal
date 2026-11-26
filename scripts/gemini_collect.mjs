// scripts/gemini_collect.mjs - one BrowserSkill session, one Gemini question.
// Read-only page access; never reads credentials or submits anything.
// Adapted from the local BrowserSkill/Gemini bridge notes (2026-11-10 measurements).
import fs from "node:fs";
import path from "node:path";
import { pathToFileURL } from "node:url";

function args() {
  const out = {};
  const argv = process.argv.slice(2);
  for (let i = 0; i < argv.length; i += 2) out[argv[i].replace(/^--/, "")] = argv[i + 1];
  return out;
}

async function open(skillDir, instanceId) {
  const { loadOmowright } = await import(
    pathToFileURL(path.join(skillDir, "scripts", "omowright.mjs")).href
  );
  const { omowright } = await loadOmowright();
  const session = await omowright.connectBrowserSkill({
    name: "agentcal-forms-collect", focused: false, browser: instanceId,
  });
  const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
  let tabId = null;
  async function sync(max = 15) {
    let lastErr;
    for (let i = 0; i < max; i++) {
      try {
        return await session.tool("cooperate", { action: "sync", tab_id: tabId, policy: "target" });
      } catch (e) {
        lastErr = e;
        try { await session.tool("cooperate", { action: "wait", tab_id: tabId, timeout_ms: 5000 }); } catch {}
        await sleep(900);
      }
    }
    throw lastErr;
  }
  async function act(name, params = {}) {
    const s = await sync();
    return session.tool(name, { tab_id: tabId, context_id: s.context_id, ...params });
  }
  async function actSafe(name, params = {}, tries = 4) {
    // A page frame can change between sync and the action; re-sync, never replay blindly.
    let lastErr;
    for (let i = 0; i < tries; i++) {
      try { return await act(name, params); }
      catch (e) { lastErr = e; await sleep(1200); }
    }
    throw lastErr;
  }
  return {
    sleep, sync, act, actSafe,
    async start(url) {
      tabId = (await session.tabCreate({ url })).tab_id;
      await sleep(2500);
      return tabId;
    },
    stop: () => session.stop(),
  };
}

const opts = args();
const b = await open(opts["skill-dir"], opts.instance);
try {
  await b.start("https://gemini.google.com/app");
  await b.sync();
  const INPUT = "rich-textarea div[contenteditable='true']";
  await b.actSafe("click", { selector: INPUT });
  await b.actSafe("fill", { selector: INPUT, value: opts.prompt, clear_before: true });
  await b.actSafe("press", { key: "Enter", selector: INPUT });

  // Streaming DOM changes invalidate a sync; unverified reads compare nothing (§6 recovery).
  const EXPR = "(() => { const t = document.body.innerText; return { len: t.length," +
    " href: location.href," +
    " stop: !!document.querySelector(\"button[aria-label*='応答を停止'],button[aria-label*='Stop response']\")," +
    " tail: t.slice(-16000) }; })()";
  const deadline = Date.now() + Number(opts["timeout-ms"] || 300000);
  let text = "", sessionUrl = "", stable = 0, lastLen = 0, errors = 0;
  while (Date.now() < deadline) {
    await b.sleep(5000);
    try {
      const r = await b.act("evaluate", { expression: EXPR, unverified: true });
      const v = r.value || {};
      if (v.href && v.href.includes("/app/")) sessionUrl = v.href;
      if (v.len === lastLen) stable++; else stable = 0;
      lastLen = v.len || 0;
      const tail = v.tail || "";
      if (!v.stop && tail.includes("Gemini の回答") && /\[\s*\{/.test(tail) && stable >= 1 && v.len > 1500) {
        text = tail;
        break;
      }
    } catch (e) {
      errors++;
      if (errors > 6) break;
    }
  }
  // Background tabs can freeze streaming; re-read the session in a fresh tab (§6 pitfall 31).
  if (!text && sessionUrl) {
    await b.start(sessionUrl);
    for (let i = 0; i < 6; i++) {
      await b.sleep(4000);
      try {
        const r = await b.act("evaluate", {
          expression: "(() => document.body.innerText.slice(-16000))()", unverified: true,
        });
        if (r.value && r.value.length > 1500) { text = r.value; break; }
      } catch (e) { errors++; }
    }
  }
  fs.writeFileSync(opts.out, text || "");
  console.log("BYTES", (text || "").length, "ERRORS", errors, "SESSION", sessionUrl);
} finally {
  await b.stop();
}
