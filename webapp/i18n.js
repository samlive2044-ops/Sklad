"use strict";
// Russian / Uzbek. The program writes Russian; when Uzbek is chosen, every text that appears on the
// page is replaced from the dictionary uz.json. app/i18n.py follows the same rules for the bot.
let LANG = "ru";
try { LANG = localStorage.getItem("sklad-lang") === "uz" ? "uz" : "ru"; } catch { /* storage is forbidden */ }

const tr = (() => {
  const CYR = /[А-Яа-яЁё]/;
  const dict = window.UZ || {};
  const esc = (s) => s.replace(/[.*+?^$()|[\]\\{}]/g, "\\$&");
  const patterns = Object.keys(dict).filter((k) => k.includes("{}"))
    .sort((a, b) => b.replaceAll("{}", "").length - a.replaceAll("{}", "").length)
    .map((k) => [new RegExp("^" + k.split("{}").map(esc).join("(.*?)") + "$"), dict[k]]);
  function one(text) {
    const core = text.trim();
    if (!core || !CYR.test(core)) return text;
    const put = (value) => text.replace(core, () => value);
    if (dict[core] !== undefined) return put(dict[core]);
    for (const sep of ["\n", " · "]) if (core.includes(sep)) return put(core.split(sep).map(one).join(sep));
    for (const [re, to] of patterns) {
      const found = re.exec(core);
      if (!found) continue;
      let i = 1;
      return put(to.replaceAll("{}", () => one(found[i++] ?? "")));
    }
    return text;
  }
  return (text) => LANG === "uz" ? one(String(text)) : String(text);
})();

// Colours come from Uzum in Uzbek; a Russian-speaking employee sees them in Russian.
const COLOURS = { "oq": "белый", "qora": "чёрный", "kulrang": "серый", "kumush": "серебристый", "qizil": "красный",
  "bordo": "бордовый", "pushti": "розовый", "sariq": "жёлтый", "yashil": "зелёный", "moviy": "голубой",
  "ko‘k": "синий", "ko'k": "синий", "to‘q ko‘k": "тёмно-синий", "to'q ko'k": "тёмно-синий", "jigarrang": "коричневый",
  "bej": "бежевый", "binafsha": "фиолетовый", "to‘q sariq": "оранжевый", "to'q sariq": "оранжевый",
  "zangori": "бирюзовый", "feruza": "бирюзовый", "oltin": "золотой", "shaffof": "прозрачный", "rangli": "разноцветный" };
function ruVariant(text) {
  return String(text).split(/\s*([,/])\s*/).map((part) => {
    const ru = COLOURS[part.trim().toLowerCase()];
    return ru ? ru[0].toUpperCase() + ru.slice(1) : part === "," ? ", " : part;
  }).join("");
}

if (LANG === "uz") {
  document.documentElement.lang = "uz";
  const ATTRS = ["placeholder", "aria-label", "title", "data-label", "alt"];
  const element = (el) => {
    for (const a of ATTRS) {
      const value = el.getAttribute(a);
      if (value !== null && tr(value) !== value) el.setAttribute(a, tr(value));
    }
  };
  const walk = (node) => {
    if (node.nodeType === 3) {
      const next = tr(node.nodeValue);
      if (next !== node.nodeValue) node.nodeValue = next;
      return;
    }
    if (node.nodeType !== 1 || ["SCRIPT", "STYLE", "TEXTAREA"].includes(node.tagName)) return;
    element(node);
    node.childNodes.forEach(walk);
  };
  new MutationObserver((changes) => {
    for (const c of changes) {
      if (c.type === "childList") c.addedNodes.forEach(walk);
      else if (c.type === "characterData") walk(c.target);
      else element(c.target);
    }
  }).observe(document.body, { subtree: true, childList: true, characterData: true, attributes: true, attributeFilter: ATTRS });
  walk(document.body);
  const ask = window.confirm.bind(window);
  window.confirm = (text) => ask(tr(text));
  document.title = tr(document.title);
}
