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


// Lightweight inline SVG marks (drawn, not image files) so the page
// stays a few KB and loads instantly even on slow connections.
const LOGOS = {
  "GBoard": '<rect x="3" y="7" width="26" height="18" rx="3" fill="none" stroke="#fff" stroke-width="2.4"/><path d="M7 12h2m3 0h2m3 0h2m3 0h2M7 17h2m3 0h2m3 0h2m3 0h2M11 22h10" stroke="#fff" stroke-width="2.4" stroke-linecap="round"/>',
  "Google Photos": '<circle cx="16" cy="10" r="4.5" fill="#fff" opacity=".95"/><path d="M16 16v9M9 20l7-4 7 4" stroke="#fff" stroke-width="2.6" stroke-linecap="round" fill="none"/>',
  "Instagram": '<rect x="5" y="5" width="22" height="22" rx="6" fill="none" stroke="#fff" stroke-width="2.6"/><circle cx="16" cy="16" r="5" fill="none" stroke="#fff" stroke-width="2.6"/><circle cx="23" cy="9" r="1.8" fill="#fff"/>',
  "Pinterest": '<circle cx="16" cy="16" r="11" fill="none" stroke="#fff" stroke-width="2.6"/><path d="M16 9v14M12 13c0-2 1.8-3.5 4-3.5S20 11 20 13c0 2.4-1.8 4-4 4" fill="none" stroke="#fff" stroke-width="2.6" stroke-linecap="round"/>',
  "Proton VPN": '<path d="M16 4l9 3v8c0 6-4 10-9 13C11 25 7 21 7 15V7z" fill="none" stroke="#fff" stroke-width="2.6" stroke-linejoin="round"/><path d="M12 16l3 3 5-6" fill="none" stroke="#fff" stroke-width="2.6" stroke-linecap="round" stroke-linejoin="round"/>',
  "Reddit": '<circle cx="16" cy="18" r="8" fill="none" stroke="#fff" stroke-width="2.6"/><circle cx="13" cy="17" r="1.6" fill="#fff"/><circle cx="19" cy="17" r="1.6" fill="#fff"/><path d="M13 21c1.8 1.2 4.2 1.2 6 0M19 11l4-4" stroke="#fff" stroke-width="2.4" stroke-linecap="round" fill="none"/><circle cx="24" cy="6" r="2" fill="#fff"/>',
  "Twitter": '<path d="M7 7l18 18M25 7L7 25" stroke="#fff" stroke-width="3.2" stroke-linecap="round"/>',
  "YouTube": '<rect x="3" y="8" width="26" height="16" rx="4" fill="#fff"/><path d="M14 12.5v7l6-3.5z" fill="#ff0000"/>',
  "YouTube Music": '<circle cx="16" cy="16" r="11" fill="none" stroke="#fff" stroke-width="2.6"/><path d="M13.5 12v8l7-4z" fill="#fff"/>',
  "Sangeet": '<path d="M13 24V9l11-2v13" fill="none" stroke="#fff" stroke-width="2.6" stroke-linejoin="round"/><circle cx="10" cy="24" r="3.4" fill="#fff"/><circle cx="21" cy="20" r="3.4" fill="#fff"/>',
};

function logo(app, color) {
  const mark = LOGOS[app];
  const inner = mark
    ? `<svg viewBox="0 0 32 32" width="30" height="30" aria-hidden="true">${mark}</svg>`
    : esc(app[0]);
  return `<span class="avatar" style="background:${color}">${inner}</span>`;
}

function ago(iso) {
  if (!iso) return "";
  const mins = Math.max(0, Math.round((Date.now() - new Date(iso)) / 60000));
  if (mins < 1) return "just now";
  if (mins < 60) return mins + " min ago";
  const hrs = Math.floor(mins / 60);
  if (hrs < 24) return hrs + (hrs === 1 ? " hr ago" : " hrs ago");
  const days = Math.floor(hrs / 24);
  return days + (days === 1 ? " day ago" : " days ago");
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
  const [channel, mode] = name.split("_");
  const label = (channel === "beta" ? "Beta" : "Stable") +
    (variant.disguise ? ""
      : mode === "clone" ? " · Clone"
      : mode === "experimental" ? " · Experimental" : " · Standard");
  if (!ch || ch.status === "pending" || ch.status === "unavailable") {
    const note = ch && ch.status === "unavailable"
      ? (mode === "experimental"
        ? "no newer app version than the patches support right now"
        : "no beta bundle from this project right now")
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
    ? "A newer build failed, so this is the last good one." : "";
  return `<li class="asset">
    <div class="asset-main">
      <span class="asset-name">${label}</span>
      ${packageLabel(variant, ch)}
    </div>
    <dl class="asset-meta">
      <div><dt>APK version</dt><dd>${esc(ch.stock_version || "—")}</dd></div>
      <div><dt>Patch version</dt><dd>${esc(ch.bundle_version || "—")}</dd></div>
      <div><dt>Size</dt><dd>${fmtSize(ch.size)}</dd></div>
      <div><dt>Built</dt><dd>${ago(ch.built_at)}<span class="meta-sub">${fmtDate(ch.built_at)}</span></dd></div>
    </dl>${stale ? `<p class="stale">${stale.trim()}</p>` : ""}
    <details>
      <summary>${summary}</summary>
      <ul>${note}${patches.map((p) => `<li>${esc(p)}</li>`).join("")}${failedHtml}</ul>
    </details>
    <a class="btn ${channel}" href="${esc(ch.download_url)}">${channel === "beta" ? "Beta" : "Download"}</a>
  </li>`;
}

function variantRows(v) {
  const ch = v.channels || {};
  const modes = v.disguise ? ["standard"] : ["clone", "standard"];
  const rows = modes.map((m) =>
    channelRow(`stable_${m}`, ch[`stable_${m}`], v));
  const betaLive = modes.some((m) => {
    const b = ch[`beta_${m}`];
    return b && b.status !== "unavailable";
  });
  if (betaLive) {
    rows.push(...modes.map((m) =>
      channelRow(`beta_${m}`, ch[`beta_${m}`], v)));
  } else if (!v.disguise || ch.beta_standard) {
    rows.push(`<li class="asset"><span class="asset-name">Beta</span>
      <span class="asset-meta">no beta bundle from this project right now</span></li>`);
  }
  // Experimental (Morphe trio only): newest stock app version with
  // the same patches, clone package. Hidden entirely when the newest
  // stock is not newer than the bundle-supported version.
  const expSlots = ["stable_experimental", "beta_experimental"]
    .filter((s) => !ch[s] || ch[s].status !== "unavailable");
  if ((v.experimental || ch.stable_experimental || ch.beta_experimental) &&
      expSlots.length) {
    rows.push(`<li class="exp-head"><span class="exp-title">Experimental</span>
      <p class="exp-note">Newer app version than the patches officially
      support — it may break. Clone package, installs beside the stock app.</p></li>`);
    rows.push(...expSlots.map((s) => channelRow(s, ch[s], v)));
  }
  return rows.join("");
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
  const ready = variants.reduce((n, v) => n + Object.values(v.channels || {})
    .filter((c) => c && c.download_url && c.status !== "unavailable").length, 0);
  const stats = document.getElementById("generated");
  stats.innerHTML = `
    <div class="stat"><span class="stat-num">${ready}</span>
      <span class="stat-label">builds ready</span></div>
    <div class="stat"><span class="stat-num">${ago(data.generated_at)}</span>
      <span class="stat-label">last build · ${fmtDate(data.generated_at)}</span></div>
    <div class="stat"><span class="stat-num" id="last-check">…</span>
      <span class="stat-label">last patch check · every 30 min</span></div>`;
  // Last patch check comes live from GitHub (public API, no key).
  fetch("https://api.github.com/repos/madownbuilds/" +
        "madownbuilds.github.io/actions/workflows/check.yml/runs?per_page=1")
    .then((r) => r.json())
    .then((j) => {
      const run = j.workflow_runs && j.workflow_runs[0];
      const el = document.getElementById("last-check");
      if (run && el) el.textContent = ago(run.created_at);
    })
    .catch(() => {
      const el = document.getElementById("last-check");
      if (el) el.textContent = "—";
    });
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
        ${logo(app, colors[app] || "#5f6368")}
        <h2>${esc(app)}</h2>
      </div>
      ${vs.map((v) => `
        <h3>${esc(v.provider)}</h3>
        <ul class="assets">
          ${variantRows(v)}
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
