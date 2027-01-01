const model = document.querySelector("#model");
if (model) {
  fetch("/api/status").then(response => {
    if (!response.ok) throw new Error(`Diagnostics failed (${response.status})`);
    return response.json();
  }).then(({diagnostics}) => {
    const lines = diagnostics.split("\n");
    const status = lines.find(line => line.startsWith("Inference:")) || lines[0];
    model.textContent = status;
    if (!status.startsWith("Inference: OK")) {
      model.parentElement.open = true;
      model.parentElement.classList.add("notice");
    }
    document.querySelector("#diagnostics").textContent = diagnostics;
  }).catch(error => {model.textContent = String(error);});
}
const copy = document.querySelector("#copy");
copy?.addEventListener("click", async () => {
  try {
    await navigator.clipboard.writeText(document.querySelector("#answers").textContent);
    copy.textContent = "Copied";
  } catch {
    copy.textContent = "Clipboard unavailable — select the text above";
  }
});
