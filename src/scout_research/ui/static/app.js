// TA-7: nur Bequemlichkeit; ohne JavaScript funktioniert alles über Links und Formulare.
"use strict";

// Zahlen und Panel-Links: nur Panel und Markierung tauschen.
let latest = 0; // bei schnellen Klicks zählt der letzte, ältere Antworten werden verworfen
document.addEventListener("click", async (event) => {
  const link = event.target.closest("a.n, #panel a");
  const panel = document.getElementById("panel");
  if (!link || !panel || event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
  event.preventDefault();
  const inPanel = panel.contains(link);
  const run = ++latest;
  try {
    const response = await fetch(link.href);
    if (!response.ok) throw new Error();
    const page = new DOMParser().parseFromString(await response.text(), "text/html");
    if (run !== latest) return;
    const next = page.getElementById("panel");
    // andere Tabelle (neue Analyse in einem anderen Tab): ganze Seite laden
    if (!next || next.dataset.table !== panel.dataset.table) throw new Error();
    panel.innerHTML = next.innerHTML;
    const marked = page.querySelector("a.n[aria-current]");
    const href = marked && marked.getAttribute("href");
    for (const number of document.querySelectorAll("a.n")) {
      if (number.getAttribute("href") === href) number.setAttribute("aria-current", "true");
      else number.removeAttribute("aria-current");
    }
    history.replaceState(null, "", link.href);
    if (inPanel) panel.focus(); // der angeklickte Link ist ersetzt
  } catch {
    if (run === latest) location.assign(link.href);
  }
});

// Der Bestätigen-Knopf zählt mit und ist bei 0 gesperrt.
const form = document.getElementById("peers");
if (form) {
  const button = document.getElementById("confirm");
  const count = () => {
    const n = form.querySelectorAll('input[name="keep"]:checked').length;
    const add = form.elements.add.value.trim();
    button.disabled = n === 0 && !add;
    if (add) button.textContent = "Peer-Gruppe bestätigen";
    else if (n === 0) button.textContent = "Keine Firma gewählt";
    else button.textContent = `${n} ${n === 1 ? "Peer" : "Peers"} bestätigen`;
  };
  form.addEventListener("input", count);
  count();
}

// Beim Absenden: gleiche Breite, gesperrt, „Scout rechnet …“.
document.addEventListener("submit", (event) => {
  const button = event.submitter;
  if (!button) return;
  button.style.width = `${button.offsetWidth}px`;
  // erst nach dem Absenden sperren, sonst ginge `formaction` verloren
  setTimeout(() => {
    button.textContent = "Scout rechnet …";
    for (const b of event.target.querySelectorAll("button")) b.disabled = true;
  });
});

// Zurück aus dem Verlauf-Cache: neu laden, sonst bliebe der Knopf gesperrt.
window.addEventListener("pageshow", (event) => {
  if (event.persisted) location.reload();
});
