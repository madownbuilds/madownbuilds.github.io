"use strict";

function fmtSize(bytes) {
  if (!bytes) return "";
  const mb = bytes / (1024 * 1024);
  return mb >= 100 ? mb.toFixed(0) + " MB" : mb.toFixed(1) + " MB";
}

function fmtDate(iso) {
  if (!iso) return "";
  const d = new Date(iso);
  return d.toLocaleDateString(undefined, {
    day: "numeric", month: "short", year: "numeric",
  });
}

function esc(s) {
  return String(s ?? "").replace(/[&<>"']/g, (c) => ({
    "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
  }[c]));
}

function channelHtml(name, ch) {
  const label = name === "beta" ? "Beta" : "Stable";
  if (!ch || ch.status === "pending" || ch.status === "unavailable") {
    const note = ch && ch.status === "unavailable"
      ? "no beta bundle right now" : "first build pending";
    return `<div class="channel"><div class="row">
      <span class="btn disabled">${label}</span>
      <span class="info">${note}</span></div></div>`;
  }
  if (ch.status === "failed" && !ch.download_url) {
    return `<div class="channel"><div class="row">
      <span class="btn disabled">${label}</span>
      <span class="status-failed">last build failed — retrying automatically</span>
      </div></div>`;
  }
  const info = [
    ch.stock_version ? "v" + ch.stock_version : "",
    ch.bundle_version ? "patches " + ch.bundle_version : "",
    fmtSize(ch.size),
    fmtDate(ch.built_at),
  ].filter(Boolean).join(" · ");
  const patches = ch.patches || [];
  const failed = ch.failed_patches || [];
  const modeNote = ch.patches_mode === "generic"
    ? `<li><em>Patch list for this app; ${ch.applied_count} applied successfully.</em></li>`
    : "";
  const failedHtml = failed.length
    ? `<li class="failed">Did not apply: ${failed.map(esc).join(", ")}</li>` : "";
  const stale = ch.status === "failed"
    ? ` <span class="status-failed">(newer build failed; showing last good)</span>` : "";
  return `<div class="channel">
    <div class="row">
      <a class="btn ${name}" href="${esc(ch.download_url)}">${label}</a>
      <span class="info">${esc(info)}${stale}</span>
    </div>
    <details>
      <summary>Applied patches (${ch.applied_count ?? patches.length} applied${
        ch.failed_count ? `, ${ch.failed_count} failed` : ""})</summary>
      <ul>${modeNote}${patches.map((p) => `<li>${esc(p)}</li>`).join("")}${failedHtml}</ul>
    </details>
  </div>`;
}

async function main() {
  const root = document.getElementById("apps");
  let data;
  try {
    const res = await fetch("data.json", { cache: "no-cache" });
    data = await res.json();
  } catch (e) {
    root.innerHTML = '<p class="loading">Could not load build data.</p>';
    return;
  }
  if (data.generated_at) {
    document.getElementById("generated").textContent =
      "Last updated " + fmtDate(data.generated_at);
  }
  const byApp = new Map();
  for (const variant of Object.values(data.variants || {})) {
    if (!byApp.has(variant.app)) byApp.set(variant.app, []);
    byApp.get(variant.app).push(variant);
  }
  root.innerHTML = [...byApp.entries()].map(([app, variants]) => `
    <section class="card">
      <h2>${esc(app)}</h2>
      ${variants.map((v) => `
        <div class="variant">
          <div class="provider">${esc(v.provider)} patches</div>
          ${channelHtml("stable", v.channels && v.channels.stable)}
          ${channelHtml("beta", v.channels && v.channels.beta)}
        </div>`).join("")}
    </section>`).join("");
}

main();
