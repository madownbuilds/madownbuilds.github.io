"use strict";

function fmtSize(bytes) {
  if (!bytes) return "";
  const mb = bytes / (1024 * 1024);
  return mb >= 100 ? mb.toFixed(0) + " MB" : mb.toFixed(1) + " MB";
}

function fmtDate(iso) {
  if (!iso) return "";
  return new Date(iso).toLocaleString("en-IN", {
    day: "numeric", month: "short", year: "numeric",
    hour: "numeric", minute: "2-digit", hour12: true,
    timeZone: "Asia/Kolkata",
  }) + " IST";
}

function esc(s) {
  return String(s ?? "").replace(/[&<>"']/g, (c) => ({
    "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
  }[c]));
}

function packageLabel(variant, ch) {
  if (!ch || !ch.package) return "";
  const isClone = ch.is_clone ??
    (variant.original_package && ch.package !== variant.original_package);
  const kind = isClone ? "Clone" : "Standard";
  const name = variant.disguise ? "" : ` <code>${esc(ch.package)}</code>`;
  return `<span class="label ${isClone ? "clone" : "standard"}">${kind}</span>${name}`;
}

function channelRow(name, ch, variant) {
  const label = name === "beta" ? "Beta" : "Stable";
  if (!ch || ch.status === "pending" || ch.status === "unavailable") {
    const note = ch && ch.status === "unavailable"
      ? "no beta bundle from this project right now"
      : "first build is on its way";
    return `<li class="asset"><span class="asset-name">${label}</span>
      <span class="asset-meta">${note}</span></li>`;
  }
  if (ch.status === "failed" && !ch.download_url) {
    return `<li class="asset"><span class="asset-name">${label}</span>
      <span class="asset-meta">the last build failed; it retries on its own</span></li>`;
  }
  const applied = ch.applied_count ?? (ch.patches || []).length;
  const patches = ch.patches || [];
  const failed = ch.failed_patches || [];
  const note = ch.patches_mode === "generic"
    ? `<li>Patches this project offers for the app; ${applied} of them ` +
      `applied cleanly in this build.</li>` : "";
  const failedHtml = failed.length
    ? `<li>Did not apply: ${failed.map(esc).join(", ")}</li>` : "";
  const summary = ch.failed_count
    ? `${applied} patches applied, ${ch.failed_count} failed`
    : `${applied} patches applied`;
  const stale = ch.status === "failed"
    ? ` A newer build failed, so this is the last good one.` : "";
  return `<li class="asset">
    <div class="asset-main">
      <span class="asset-name">${label}</span>
      ${packageLabel(variant, ch)}
    </div>
    <div class="asset-meta">
      app <code>${esc(ch.stock_version || "")}</code> ·
      patches <code>${esc(ch.bundle_version || "")}</code> ·
      ${fmtSize(ch.size)} · built ${fmtDate(ch.built_at)}${stale}
    </div>
    <details>
      <summary>${summary}</summary>
      <ul>${note}${patches.map((p) => `<li>${esc(p)}</li>`).join("")}${failedHtml}</ul>
    </details>
    <a class="btn ${name}" href="${esc(ch.download_url)}">${label === "Beta" ? "Beta" : "Download"}</a>
  </li>`;
}

async function main() {
  const root = document.getElementById("apps");
  let data;
  try {
    const res = await fetch("data.json", { cache: "no-cache" });
    data = await res.json();
  } catch (e) {
    root.innerHTML = "<p>Build data could not be loaded. " +
      "Give it a minute and refresh.</p>";
    return;
  }
  const variants = Object.values(data.variants || {});
  const ready = variants.reduce((n, v) => n + ["stable", "beta"].filter(
    (c) => v.channels && v.channels[c] && v.channels[c].download_url).length, 0);
  document.getElementById("generated").innerHTML =
    (data.generated_at
      ? `Last updated <strong>${fmtDate(data.generated_at)}</strong>. ` : "") +
    (ready ? `<strong>${ready} builds</strong> ready. ` : "") +
    "New patches are checked for every 30 minutes and rebuilt automatically.";
  const byApp = new Map();
  for (const variant of variants) {
    if (!byApp.has(variant.app)) byApp.set(variant.app, []);
    byApp.get(variant.app).push(variant);
  }
  const colors = {
    "GBoard": "#4285f4", "Google Photos": "#f9ab00", "Instagram": "#c13584",
    "Pinterest": "#e60023", "Proton VPN": "#6d4aff", "Reddit": "#ff4500",
    "Twitter": "#1d9bf0", "YouTube": "#ff0000", "YouTube Music": "#ff0000",
    "Sangeet": "#1db954",
  };
  root.innerHTML = [...byApp.entries()].map(([app, vs]) => `
    <section class="app" data-name="${esc(app.toLowerCase())} ${esc(vs.map((v) => v.provider.toLowerCase()).join(" "))}">
      <div class="app-head">
        <span class="avatar" style="background:${colors[app] || "#5f6368"}">${esc(app[0])}</span>
        <h2>${esc(app)}</h2>
      </div>
      ${vs.map((v) => `
        <h3>${esc(v.provider)}</h3>
        <ul class="assets">
          ${channelRow("stable", v.channels && v.channels.stable, v)}
          ${channelRow("beta", v.channels && v.channels.beta, v)}
        </ul>`).join("")}
    </section>`).join("");
}

main();

document.getElementById("search").addEventListener("input", (e) => {
  const q = e.target.value.trim().toLowerCase();
  for (const section of document.querySelectorAll(".app")) {
    section.style.display =
      !q || section.dataset.name.includes(q) ? "" : "none";
  }
});
