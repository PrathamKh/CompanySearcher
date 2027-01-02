const panels = [...document.querySelectorAll(".panel")];
function showPanel() {
  if (!panels.length) return;
  const requested = document.getElementById(location.hash.slice(1));
  const panel = requested?.closest(".panel") || panels[0];
  panels.forEach(item => { item.hidden = item !== panel; });
  for (const link of document.querySelectorAll("[data-tab]")) {
    if (link.dataset.tab === panel.id) link.setAttribute("aria-current", "page");
    else link.removeAttribute("aria-current");
  }
  if (requested && requested !== panel) requested.scrollIntoView();
  else window.scrollTo(0, 0);
  document.title = `${panel.querySelector("h1").textContent} · CompanySearcher`;
}
showPanel();
window.addEventListener("hashchange", showPanel);

const model = document.querySelector("#model");
model?.parentElement.addEventListener("toggle", async () => {
  if (!model.parentElement.open) return;
  model.textContent = "Checking local models…";
  try {
    const response = await fetch("/api/status");
    if (!response.ok) throw new Error(`Diagnostics failed (${response.status})`);
    const { diagnostics } = await response.json();
    model.textContent = diagnostics.includes("Inference: OK") ? "Local model ready" : "Model setup needed";
    document.querySelector("#diagnostics").textContent = diagnostics;
  } catch (error) {
    model.textContent = String(error);
  }
});

function portalLinks() {
  const role = document.querySelector("#portal-role").value.trim();
  const place = document.querySelector("#portal-place").value.trim();
  const slug = value => encodeURIComponent(value.toLowerCase().replace(/\s+/g, "-"));
  const urls = {
    linkedin: "https://www.linkedin.com/jobs/search/?" + new URLSearchParams({keywords: role, location: place}),
    stepstone: `https://www.stepstone.de/jobs/${slug(role)}${place ? (role ? "/" : "") + "in-" + slug(place) : ""}`,
    indeed: "https://de.indeed.com/jobs?" + new URLSearchParams({q: role, l: place}),
    glassdoor: "https://www.glassdoor.com/Job/jobs.htm?" + new URLSearchParams({"sc.keyword": role, locKeyword: place}),
    google: "https://www.google.com/search?" + new URLSearchParams({q: [role, "jobs", place].join(" "), udm: "8"}),
  };
  document.querySelectorAll("[data-portal]").forEach(link => { link.href = urls[link.dataset.portal]; });
}
for (const input of document.querySelectorAll("#portal-role, #portal-place")) {
  input.addEventListener("input", portalLinks);
}

function filterJobs() {
  const query = document.querySelector("#job-filter").value.trim().toLowerCase();
  const source = document.querySelector("#job-source").value;
  const progress = document.querySelector("#job-progress").value;
  let count = 0;
  for (const row of document.querySelectorAll(".position")) {
    row.hidden = !row.querySelector(".grow").textContent.toLowerCase().includes(query)
      || Boolean(source && row.dataset.source !== source)
      || Boolean(progress && row.dataset.progress !== progress);
    if (!row.hidden) count++;
  }
  document.querySelector("#no-results").hidden = count !== 0;
}
document.querySelectorAll(".filters input, .filters select").forEach(
  input => input.addEventListener("input", filterJobs)
);

const progress = document.querySelector("#progress");
document.addEventListener("submit", async event => {
  const form = event.target;
  if (form.method !== "post" || form.getAttribute("action") === "/translate") return;
  event.preventDefault();
  if (!progress.hidden) return;
  const data = new FormData(form, event.submitter);
  const button = event.submitter;
  if (button) button.disabled = true;
  form.querySelector("[role=alert]")?.remove();
  progress.hidden = false;
  progress.textContent = form.getAttribute("action") === "/scan" || data.has("scan_now")
    ? `Scanning ${data.get("name")}… Results will appear when the scan finishes.`
    : "Working…";
  try {
    const response = await fetch(form.action, {method: "POST", body: data, headers: {"X-Dashboard": "1"}});
    if (!response.ok) {
      const reason = await response.text();
      throw new Error(reason || `Request failed (${response.status})`);
    }
    const target = new URL((await response.json()).location, location.href);
    if (target.origin !== location.origin) throw new Error("Unexpected dashboard destination.");
    if (target.pathname === location.pathname && target.search === location.search) {
      history.replaceState(null, "", target);
      location.reload();
    } else {
      location.assign(target);
    }
  } catch (error) {
    const notice = document.createElement("p");
    notice.setAttribute("role", "alert");
    notice.className = "notice";
    notice.textContent = error.message;
    form.append(notice);
    notice.scrollIntoView({block: "nearest"});
    progress.hidden = true;
    if (button) button.disabled = false;
  }
});
window.addEventListener("pageshow", event => {
  if (event.persisted) location.reload();
});
const copy = document.querySelector("#copy");
copy?.addEventListener("click", async () => {
  try {
    await navigator.clipboard.writeText(document.querySelector("#answers").textContent);
    copy.textContent = "Copied";
  } catch {
    copy.textContent = "Clipboard unavailable — select the text above";
  }
});
