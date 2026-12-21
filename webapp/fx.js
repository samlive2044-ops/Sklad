"use strict";
// Motion and icons. Everything here is decoration: without the libraries the site works as before.
// GSAP (gsap.com, standard no-charge license) moves things, Lenis (MIT) smooths the wheel.
const FX = (() => {
  const calm = matchMedia("(prefers-reduced-motion: reduce)").matches; // the person asked the system for less motion
  const mouse = matchMedia("(hover: hover) and (pointer: fine)").matches;
  const gsap = calm ? null : window.gsap;
  let lenis = null;
  // only with a mouse: on phones the system scroll is better, and inside Telegram it must stay untouched
  if (!calm && mouse && window.Lenis && !window.Telegram?.WebApp?.initData) {
    lenis = new window.Lenis({ autoRaf: true, allowNestedScroll: true, prevent: (node) => node.nodeName === "DIALOG" });
  }

  const PATHS = {
    stock: "M3 8l9-5 9 5v8l-9 5-9-5z M3 8l9 5 9-5 M12 13v8",
    lost: "M11 4a7 7 0 1 0 0 14a7 7 0 1 0 0-14 M16 16l5 5 M11 8v4 M11 14.5v.5",
    transit: "M3 6h11v10H3z M14 10h4l3 3v3h-7 M7 18.5a1.5 1.5 0 1 0 0 .01 M17 18.5a1.5 1.5 0 1 0 0 .01",
    tasks: "M8 5H5v16h14V5h-3 M9 3h6v4H9z M8.5 14l2.5 2.5 4.5-5",
    invoices: "M6 3h9l4 4v14H6z M14 3v5h5 M9 12h7 M9 16h7",
    returns: "M9 4L4 9l5 5 M4 9h10a6 6 0 0 1 0 12h-3",
    labels: "M3 12V3h9l9 9-9 9z M8 8h.01",
    cost: "M12 3a9 9 0 1 0 0 18 9 9 0 0 0 0-18z M15 9h-4.5a1.5 1.5 0 0 0 0 3h3a1.5 1.5 0 0 1 0 3H9 M12 7v10",
    boxes: "M3 7l9-4 9 4v10l-9 4-9-4z M3 7l9 4 9-4 M12 11v10",
    history: "M12 7v5l3 2 M4 12a8 8 0 1 0 2.4-5.7 M4 3v4h4",
    money: "M3 6h18v12H3z M12 9.5a2.5 2.5 0 1 0 0 5a2.5 2.5 0 1 0 0-5",
    reports: "M5 20V11 M12 20V4 M19 20v-6 M3 21h18",
    more: "M5 12h.01 M12 12h.01 M19 12h.01",
  };
  function icon(name) {
    const make = (tag) => document.createElementNS("http://www.w3.org/2000/svg", tag);
    const svg = make("svg"), path = make("path");
    svg.setAttribute("viewBox", "0 0 24 24");
    svg.setAttribute("class", "icon");
    svg.setAttribute("aria-hidden", "true");
    path.setAttribute("d", PATHS[name] || PATHS.more);
    svg.append(path);
    return svg;
  }

  // a whole number grows to its value; anything else (money with a currency, a dash) stays as it is
  function count(el) {
    const text = el.textContent, digits = text.replace(/\s/g, "");
    if (!/^\d+$/.test(digits) || Number(digits) < 2) return;
    const step = { value: 0 };
    gsap.to(step, { value: Number(digits), duration: 0.7, ease: "power1.out",
      onUpdate: () => { el.textContent = Math.round(step.value).toLocaleString("ru-RU"); },
      onComplete: () => { el.textContent = text; } });
  }

  // a page appears piece by piece; only what is likely on the screen, so long lists stay instant
  function enter(root) {
    if (!gsap) return;
    const items = [...root.querySelectorAll(":scope > .head, .kpi, .quick .btn, .card, .item, .table tbody tr")].slice(0, 24);
    if (items.length) {
      gsap.from(items, { opacity: 0, y: 14, duration: 0.38, ease: "power2.out", stagger: 0.03, clearProps: "opacity,transform" });
    }
    root.querySelectorAll(".kpi strong").forEach(count);
  }

  function opened(box) {
    if (gsap) gsap.from(box, { opacity: 0, y: 32, duration: 0.3, ease: "power3.out", clearProps: "opacity,transform" });
  }

  const top = () => (lenis ? lenis.scrollTo(0, { immediate: true }) : window.scrollTo(0, 0));

  const skeleton = () => {
    const box = document.createElement("div");
    box.className = "skeleton";
    box.setAttribute("aria-hidden", "true");
    for (let i = 0; i < 4; i++) box.append(document.createElement("i"));
    return box;
  };

  // a soft light follows the pointer over a card (the idea of «Spotlight Card» from React Bits)
  if (mouse && !calm) {
    document.addEventListener("pointermove", (e) => {
      const card = e.target.closest?.(".kpi, .card, .item");
      if (!card) return;
      const r = card.getBoundingClientRect();
      card.style.setProperty("--mx", `${e.clientX - r.left}px`);
      card.style.setProperty("--my", `${e.clientY - r.top}px`);
    }, { passive: true });
  }

  return { icon, enter, opened, top, skeleton };
})();
