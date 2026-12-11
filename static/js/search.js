// nok-jo — client-side search.
//
// The build writes /search-index.json (one entry per note). The first time the
// search opens, the index is fetched once and every query runs in the browser.
//
// normalize() MUST stay identical to normalize_search_text() in build.py: the
// index is normalized at build time and the query here, so both sides have to
// agree on how "ي" and "ی", "۱" and "1", or "می‌خوانیم" and "میخوانیم" compare.

(function () {
  "use strict";

  // Fields of an index entry, with how much a match in each one is worth.
  const WEIGHTS = { title: 8, tags: 5, summary: 3, body: 1 };
  const MAX_RESULTS = 12;
  const LATEST_COUNT = 5;

  function normalize(text) {
    return String(text)
      .normalize("NFKC")
      .replace(/[\u0622\u0623\u0625\u0671]/g, "\u0627") // آ أ إ ٱ -> ا
      .replace(/[\u064A\u0649]/g, "\u06CC") // ي ى -> ی
      .replace(/\u0643/g, "\u06A9") // ك -> ک
      .replace(/[\u0629\u06C1\u06BE\u06D5]/g, "\u0647") // ة ہ ھ ە -> ه
      .replace(/[\u064B-\u065F\u0670\u0640]/g, "") // diacritics and tatweel
      .replace(/[\u06F0-\u06F9]/g, (d) => String(d.charCodeAt(0) - 0x06f0)) // ۰-۹
      .replace(/[\u0660-\u0669]/g, (d) => String(d.charCodeAt(0) - 0x0660)) // ٠-٩
      .toLowerCase()
      .replace(/[\u200c\u200d\u200e\u200f]/g, "") // ZWNJ, ZWJ, direction marks
      .replace(/[^\p{L}\p{N}_]+/gu, " ")
      .trim();
  }

  // Every word of the query must appear somewhere in the note (AND).
  // A match at the start of a word counts double; title > tags > summary > body.
  function search(index, query) {
    const tokens = normalize(query).split(" ").filter(Boolean);
    if (!tokens.length) return [];

    const results = [];
    for (const entry of index) {
      let total = 0;
      for (const token of tokens) {
        let best = 0;
        for (const field of Object.keys(WEIGHTS)) {
          const text = entry.n[field];
          const at = text.indexOf(token);
          if (at < 0) continue;
          const atWordStart = at === 0 || text[at - 1] === " ";
          best += WEIGHTS[field] * (atWordStart ? 2 : 1);
        }
        if (best === 0) {
          total = 0;
          break;
        }
        total += best;
      }
      if (total > 0) results.push({ entry, score: total });
    }

    results.sort(
      (a, b) =>
        b.score - a.score ||
        b.entry.r.localeCompare(a.entry.r) ||
        a.entry.t.localeCompare(b.entry.t, "fa")
    );
    return results.slice(0, MAX_RESULTS).map((r) => r.entry);
  }

  if (typeof module !== "undefined") module.exports = { normalize, search };
  if (typeof document === "undefined") return;

  // ---------------------------------------------------------------- Dialog

  const dialog = document.getElementById("search-dialog");
  if (!dialog || typeof dialog.showModal !== "function") return;

  const input = dialog.querySelector(".search__input");
  const list = dialog.querySelector(".search__results");
  const status = dialog.querySelector(".search__status");

  let index = null;
  let loading = null;
  let active = -1;

  function loadIndex() {
    if (!loading) {
      loading = fetch(dialog.dataset.indexUrl || "/search-index.json")
        .then((response) => {
          if (!response.ok) throw new Error(response.status);
          return response.json();
        })
        .then((data) => {
          index = data;
        })
        .catch(() => {
          loading = null; // allow a retry the next time it opens
          status.textContent = "جستجو در دسترس نیست. صفحه را دوباره باز کنید.";
        });
    }
    return loading;
  }

  function resultItem(entry, id) {
    const item = document.createElement("li");
    const link = document.createElement("a");
    link.className = "search__item";
    link.href = entry.u;
    link.id = id;
    link.setAttribute("role", "option");

    const category = document.createElement("span");
    category.className = "search__category";
    category.textContent = entry.c;

    const title = document.createElement("span");
    title.className = "search__title";
    title.textContent = entry.t;

    const summary = document.createElement("span");
    summary.className = "search__summary";
    summary.innerHTML = entry.h; // built by build.py: escaped text plus <code> only

    link.append(category, title, summary);
    item.append(link);
    return item;
  }

  function render(entries, message) {
    list.replaceChildren(...entries.map((entry, i) => resultItem(entry, `search-item-${i}`)));
    status.textContent = message;
    setActive(entries.length ? 0 : -1);
  }

  function setActive(i) {
    const items = list.querySelectorAll(".search__item");
    active = i;
    items.forEach((el, n) => {
      el.classList.toggle("is-active", n === i);
      el.setAttribute("aria-selected", String(n === i));
    });
    if (i >= 0 && items[i]) {
      input.setAttribute("aria-activedescendant", items[i].id);
      items[i].scrollIntoView({ block: "nearest" });
    } else {
      input.removeAttribute("aria-activedescendant");
    }
  }

  function update() {
    if (!index) return;
    const query = input.value;
    if (!normalize(query)) {
      const latest = [...index].sort((a, b) => b.r.localeCompare(a.r)).slice(0, LATEST_COUNT);
      render(latest, latest.length ? "تازه‌ترین یادداشت‌ها" : "");
      return;
    }
    const found = search(index, query);
    render(found, found.length ? `${found.length} نتیجه` : "نتیجه‌ای پیدا نشد.");
  }

  function open() {
    if (dialog.open) return;
    dialog.showModal();
    input.focus();
    input.select();
    status.textContent = "";
    loadIndex().then(update);
  }

  document.querySelectorAll("[data-search-open]").forEach((button) => {
    button.addEventListener("click", open);
  });
  dialog.querySelectorAll("[data-search-close]").forEach((button) => {
    button.addEventListener("click", () => dialog.close());
  });
  // A click on the dark backdrop lands on the dialog element itself.
  dialog.addEventListener("click", (event) => {
    if (event.target === dialog) dialog.close();
  });

  input.addEventListener("input", update);
  input.addEventListener("keydown", (event) => {
    const count = list.children.length;
    if (event.key === "ArrowDown" && count) {
      event.preventDefault();
      setActive((active + 1) % count);
    } else if (event.key === "ArrowUp" && count) {
      event.preventDefault();
      setActive((active - 1 + count) % count);
    } else if (event.key === "Enter" && active >= 0) {
      event.preventDefault();
      list.querySelectorAll(".search__item")[active].click();
    }
  });

  // "/" or Ctrl/Cmd+K opens the search, unless the person is typing somewhere.
  document.addEventListener("keydown", (event) => {
    const typing = event.target.closest && event.target.closest("input, textarea, select, [contenteditable]");
    const slash = event.key === "/" && !typing && !event.ctrlKey && !event.metaKey && !event.altKey;
    const shortcut = (event.ctrlKey || event.metaKey) && event.key.toLowerCase() === "k";
    if (slash || shortcut) {
      event.preventDefault();
      open();
    }
  });
})();
